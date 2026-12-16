"""在临时解包目录检查本仓库构建的 wheel, 不修改当前安装环境."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from importlib.metadata import PathDistribution
from pathlib import Path

FRAMEWORKS = ("deepagents", "langchain", "langgraph", "openai", "anthropic")
SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
CONSOLE_SCRIPTS = {
    "shader-deep": "shader_deep.cli.generation:main",
    "shader-deep-analyze": "shader_deep.cli.analysis:main",
    "shader-deep-plan": "shader_deep.cli.planning:main",
    "shader-deep-review": "shader_deep.cli.review:main",
    "shader-deep-workflow": "shader_deep.cli.workflow:main",
    "shader-deep-studio": "shader_deep.cli.web:main",
}
IMPORT_CHECK = """
import sys, importlib, pkgutil
from importlib.metadata import distributions
from pathlib import Path
import shader_deep

def check_isolation(layer, *extra):
    prefixes = (*sys.argv[1].split(','), *extra)
    blocked = sorted(name for name in sys.modules if any(
        name == prefix or name.startswith((prefix + '.', prefix + '_')) for prefix in prefixes
    ))
    if blocked:
        raise RuntimeError(f'{layer} import crossed a boundary: {", ".join(blocked)}')

if not Path(shader_deep.__file__).is_relative_to(Path.cwd()):
    raise RuntimeError('Imported the editable checkout instead of the wheel')
from shader_deep.domain.five_libraries import FiveLibraries
check_isolation('Domain', 'shader_deep.infrastructure')
from shader_deep.optimization import optimize_uniforms
check_isolation('Optimization', 'shader_deep.agents', 'shader_deep.workflows', 'shader_deep.cli', 'shader_deep.web')
if not callable(optimize_uniforms):
    raise RuntimeError('Uniform optimizer is unavailable')
from shader_deep import api
from shader_deep.agents.analysis import run_analysis, run_analysis_task
from shader_deep.agents.analysis.native import build_analysis_agent
from shader_deep.workflows.planning import run_planning, PlanningOptions
from shader_deep.workflows.review import republish_review, run_review, ReviewOptions
from shader_deep.infrastructure.storage.review_package import read_review_package
if not all(callable(entry) for entry in (api.start_workflow, api.advance_workflow, api.read_workflow)):
    raise RuntimeError('Workflow public entrypoints are unavailable')
if run_planning is not api.run_planning or PlanningOptions is not api.PlanningOptions:
    raise RuntimeError('Planning public entrypoints differ from the installed API')
if run_review is not api.run_review or ReviewOptions is not api.ReviewOptions or read_review_package is not api.read_review_package:
    raise RuntimeError('Review public entrypoints differ from the installed API')
if republish_review is not api.republish_review:
    raise RuntimeError('Review publication recovery is unavailable')
if run_analysis is not api.run_analysis or run_analysis_task is not api.run_analysis_task:
    raise RuntimeError('Analysis package changed the public entrypoint identity')
if not callable(build_analysis_agent):
    raise RuntimeError('Native analysis factory is unavailable')
from shader_deep.workflows.configuration import DEFAULT_CONFIG, load_analysis_options
if not DEFAULT_CONFIG.is_file() or load_analysis_options().max_tasks not in (2, 3):
    raise RuntimeError('Bundled configuration is unavailable')
for item in pkgutil.walk_packages(shader_deep.__path__, shader_deep.__name__ + '.'):
    if not item.name.endswith('.__main__'):
        importlib.import_module(item.name)
distribution, = distributions(path=[str(Path.cwd())])
console_scripts = distribution.entry_points.select(group='console_scripts')
for command in sys.argv[2:]:
    if not callable(console_scripts[command].load()):
        raise RuntimeError(f'Console script is not callable: {command}')
if Path('runs').exists():
    raise RuntimeError('Import unexpectedly created a run')
"""
WORKFLOW_SMOKE = """
import hashlib
import json
import sys
from contextlib import redirect_stdout
from importlib.metadata import distributions
from io import StringIO
from pathlib import Path

from PIL import Image

distribution, = distributions(path=[str(Path.cwd())])
workflow = distribution.entry_points.select(group='console_scripts')['shader-deep-workflow'].load()
run = Path('workflow-smoke').resolve()
run.mkdir()
reference = run / 'reference.png'
Image.new('RGB', (2, 2), (16, 32, 48)).save(reference)
reference_bytes = reference.read_bytes()
snapshot = run / 'workflow.json'
snapshot.write_text(json.dumps({
    'schema_version': 'shader_workflow_v1', 'revision': 3, 'directory': str(run), 'phase': 'gate_a',
    'reference_sha256': hashlib.sha256(reference_bytes).hexdigest(), 'request': 'Replicate the reference',
    'width': 2, 'height': 2, 'remaining_model_calls': 3,
}), encoding='utf-8')

def command(action, expected_code, *arguments):
    sys.argv = ['shader-deep-workflow', action, str(run), *arguments]
    with redirect_stdout(StringIO()) as stdout:
        code = workflow()
    if code != expected_code:
        raise RuntimeError(f'Unexpected workflow exit code for {action}: {code}; output: {stdout.getvalue()}')
    return json.loads(stdout.getvalue())

original = snapshot.read_bytes()
before = command('status', 0)
if (before['phase'], before['revision']) != ('gate_a', 3) or snapshot.read_bytes() != original:
    raise RuntimeError('The workflow CLI could not read the legacy snapshot without changing it')

migrated = command('migrate', 0, '--expected-revision', '3', '--expected-sha256', hashlib.sha256(original).hexdigest(),
                   '--template-reuse-pilot', 'off')
decision = run / 'decision.json'
reason = 'Offline wheel smoke test'
approval = {'action': 'archive', 'run_id': run.name, 'expected_revision': migrated['revision'], 'reason': reason}
decision.write_text(json.dumps(approval), encoding='utf-8')
archived = command('advance', 1, str(decision))
receipt = archived.pop('decision_receipt')
after = command('status', 1)
if receipt['result']['revision'] != after['revision'] or receipt['result']['phase'] != 'blocked':
    raise RuntimeError('The archive receipt does not identify the committed result')
if after != archived or (after['phase'], after['reason']) != ('blocked', reason) or after['revision'] <= before['revision']:
    raise RuntimeError('The workflow CLI did not persist the Gate A archive decision')
saved = json.loads(snapshot.read_bytes())
if saved['revision'] != after['revision'] or saved['phase'] != 'blocked':
    raise RuntimeError('The archived workflow was not saved to its original directory')
if after['remaining_model_calls'] != before['remaining_model_calls'] or reference.read_bytes() != reference_bytes:
    raise RuntimeError('Archiving changed the remaining model calls or the fixed reference')
"""
CLI_MODULES = (
    "shader_deep.cli",
    "shader_deep.analysis_cli",
    *(entry.partition(":")[0] for entry in CONSOLE_SCRIPTS.values()),
)


def _run(arguments: list[str], root: Path) -> str:
    environment = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(  # noqa: S603  # 只运行当前解释器及固定检查代码, 不经 shell 执行输入.
        [sys.executable, "-W", "error", *arguments], cwd=root, env=environment, check=True, text=True, capture_output=True
    )
    return result.stdout


def _check_console_scripts(archive: zipfile.ZipFile) -> None:
    metadata = [name for name in archive.namelist() if name.endswith(".dist-info/entry_points.txt")]
    if len(metadata) != 1 or metadata[0].count("/") != 1:
        msg = "Wheel must contain one console script registration file in a root .dist-info directory"
        raise ValueError(msg)
    directory, _, _ = metadata[0].rpartition("/")
    distribution = PathDistribution(zipfile.Path(archive, directory + "/"))
    entries = distribution.entry_points.select(group="console_scripts")
    for command, target in CONSOLE_SCRIPTS.items():
        matches = [entry.value for entry in entries if entry.name == command]
        if matches != [target]:
            msg = f"Wheel must register {command} = {target} exactly once"
            raise ValueError(msg)


def _check_source_files(entries: set[str], source_root: Path) -> None:
    packaged = {name for name in entries if name.startswith("shader_deep/") and not name.endswith("/")}
    sources = {path.relative_to(source_root).as_posix() for path in (source_root / "shader_deep").rglob("*") if path.is_file()}
    if extra := packaged - sources:
        msg = f"Wheel contains files absent from source: {', '.join(sorted(extra))}"
        raise ValueError(msg)
    if missing := {name for name in sources if name.endswith(".py")} - packaged:
        msg = f"Wheel is missing application modules: {', '.join(sorted(missing))}"
        raise ValueError(msg)


def check_wheel(wheel: Path, *, source_root: Path = SOURCE_ROOT) -> None:
    """验证本地构建包的资源、导入隔离与真实工作流 CLI 操作.

    Args:
        wheel: 本仓库构建的受信 wheel; 导入检查会执行其中的 Python 代码.
        source_root: 构建该 wheel 的源码根目录.
    """
    with tempfile.TemporaryDirectory(prefix="shader-installed-") as directory:
        root = Path(directory)
        with zipfile.ZipFile(wheel) as archive:
            entries = set(archive.namelist())
            _check_source_files(entries, source_root)
            required = {
                "shader_deep/resources/analysis.yaml",
                "shader_deep/resources/planning.yaml",
                "shader_deep/resources/review.yaml",
                "shader_deep/resources/skills/visual-review/SKILL.md",
                "shader_deep/resources/skills/visual-review/items.md",
                "shader_deep/resources/skills/visual-review/profiles/feature.md",
                "shader_deep/resources/skills/visual-review/profiles/element.md",
                "shader_deep/resources/skills/visual-review/profiles/scene.md",
                "shader_deep/resources/skills/scene-planner/SKILL.md",
                "shader_deep/resources/skills/scene-planner/template-reuse-pilot.md",
                "shader_deep/resources/skills/scene-planner/references/mechanisms.md",
                "shader_deep/resources/skills/scene-planner/references/alternatives.md",
                "shader_deep/resources/skills/scene-planner/references/conditions-and-gaps.md",
                "shader_deep/resources/skills/scene-observer/SKILL.md",
                "shader_deep/resources/skills/scene-observer/pilot.md",
                "shader_deep/resources/skills/scene-observer/references/pilot-grouping.md",
                "shader_deep/resources/skills/scene-observer/references/grouping.md",
                "shader_deep/resources/skills/scene-observer/references/relations.md",
                "shader_deep/resources/skills/scene-observer/references/uncertainty.md",
                "shader_deep/rendering/webgl2.js",
            }
            studio = "shader_deep/web/assets/studio.html"
            required.add(studio)
            if studio in entries:
                html = archive.read(studio).decode()
                required.update("shader_deep/web/assets/" + name for name in re.findall(r'(?:src|href)="/([\w.-]+\.(?:css|js))"', html))
            if missing := required - entries:
                msg = f"Wheel is missing required resources: {', '.join(sorted(missing))}"
                raise ValueError(msg)
            _check_console_scripts(archive)
            archive.extractall(root)
        _run(["-c", IMPORT_CHECK, ",".join(FRAMEWORKS), *CONSOLE_SCRIPTS], root)
        for module in CLI_MODULES:
            if "usage:" not in _run(["-m", module, "--help"], root):
                msg = f"CLI did not display help: {module}"
                raise ValueError(msg)
        _run(["-c", WORKFLOW_SMOKE], root)


def main() -> int:
    """检查一个明确选择的 wheel, 导入失败时保留子进程输出."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    try:
        check_wheel(parser.parse_args().wheel.resolve())
    except subprocess.CalledProcessError as exc:
        sys.stderr.write(exc.stdout + exc.stderr)
        return 1
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    sys.stdout.write(
        "Wheel checks: OK "
        f"(resources, import isolation, public API, {len(CONSOLE_SCRIPTS)} console scripts, {len(CLI_MODULES)} CLI modules, workflow archive)\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
