"""用项目配置运行母版规则对照. 请在评分表冻结后执行.

uv run --no-sync --env-file .env python -m scripts.template_reuse_pilot start RUN_ROOT
uv run --no-sync --env-file .env python -m scripts.template_reuse_pilot advance RUN_ROOT

run 把 start 与 advance 接起来, 到门禁 B 或受阻时停止.

每个版本先复制应用源码. 同一次实验可重复运行上述命令, 已有制品保留.
"""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, TypedDict, cast
from urllib.parse import urlsplit

import shader_deep
from shader_deep.infrastructure.llm.client import model_configuration_status
from shader_deep.infrastructure.storage.benchmark_dataset import build_agent_input, read_benchmark_dataset

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import JsonValue

    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState

APP = Path(__file__).resolve().parents[1]
APP_SRC = "apps/shader_deep/src"
BASELINE = "1b7a053d2be524534fa685a212327b2a5d302bc7"
CASES = ("T-C2-15", "T-C4-15")
NEUTRAL = "按参考图复刻整张图"
PILOT_ENV = "SHADER_DEEP_TEMPLATE_REUSE_PILOT"


class WorkflowLimits(TypedDict):
    """固定单元工作流预算."""

    max_rounds: int
    max_scene_attempts: int
    max_model_calls: int
    max_output_tokens: int
    time: float


class InputBinding(TypedDict):
    """已固定的参考、规则与预算."""

    request: str
    reference_sha256: str
    source_sha256: str
    limits: WorkflowLimits
    variant: str


class FixedObservation(TypedDict):
    """独立规划对照的固定观察及预算."""

    directory: str
    observation_sha256: str
    max_model_calls: int
    max_output_tokens: int


LIMITS: WorkflowLimits = {"max_rounds": 1, "max_scene_attempts": 6, "max_model_calls": 100, "max_output_tokens": 256_000, "time": 0.0}


def _write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def _write_json(path: Path, data: object) -> None:
    _write(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def _read_json(path: Path) -> dict[str, JsonValue]:
    return json.loads(path.read_bytes())


def _tree_digest(root: Path) -> str:
    digest = sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(str(path.relative_to(root)).encode() + b"\0" + sha256(path.read_bytes()).digest())
    return digest.hexdigest()


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _snapshot(root: Path, variant: str) -> Path:
    parent = root / "source"
    parent.mkdir(parents=True, exist_ok=True)
    with _lock(parent / ".snapshot.lock"):
        return _locked_snapshot(root, variant)


def _locked_snapshot(root: Path, variant: str) -> Path:
    directory = root / "source" / variant
    manifest = directory / "identity.json"
    if not manifest.is_file():
        if directory.exists():
            msg = f"源码快照未完整写入: {directory}"
            raise RuntimeError(msg)
        with TemporaryDirectory(prefix=f".{variant}-", dir=directory.parent) as staging_name:
            staging = Path(staging_name) / "snapshot"
            staging.mkdir()
            _copy_source(staging, variant)
            _write_json(
                staging / manifest.name,
                {"variant": variant, "baseline_commit": BASELINE, "source_sha256": _tree_digest(staging / APP_SRC)},
            )
            staging.rename(directory)
    if _tree_digest(directory / APP_SRC) != _read_json(manifest)["source_sha256"]:
        msg = f"源码快照已变化: {directory}"
        raise ValueError(msg)
    return directory / APP_SRC


def _copy_source(directory: Path, variant: str) -> None:
    if variant == "pilot":
        shutil.copytree(APP / "src", directory / APP_SRC, ignore=shutil.ignore_patterns("__pycache__"))
        return
    git = shutil.which("git")
    if git is None:
        msg = "找不到用于提取基线快照的 git"
        raise RuntimeError(msg)
    archive = subprocess.check_output([git, "archive", BASELINE, APP_SRC], cwd=APP.parents[1])  # noqa: S603 固定 Git 提交及目录.
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(directory, filter="data")


def _case(args: argparse.Namespace) -> tuple[Path, str]:
    if args.png:
        return args.png, args.request or NEUTRAL

    dataset = read_benchmark_dataset(APP / "benchmarks/shader_effects_v0", verify_files=False)
    task = build_agent_input(dataset, args.case)
    return Path(task.reference_image_path), NEUTRAL if args.prompt == "neutral" else task.generation_prompt


def _run_unit(args: argparse.Namespace, variant: str) -> bool:
    source = _snapshot(args.root, variant)
    unit = args.root / args.case / args.prompt / variant / f"run-{args.repeat:02d}"
    if args.stage == "plan":
        unit = unit / "fixed-observation-planning"
    unit.mkdir(parents=True, exist_ok=True)
    with _lock(unit / ".pilot.lock"):
        return _run_locked_unit(args, source, unit)


def _run_locked_unit(args: argparse.Namespace, source: Path, unit: Path) -> bool:
    if args.stage in {"start", "run"}:
        path, request = _case(args)
        reference = path.read_bytes()
        _bind_pair(unit.parents[1], args.repeat, reference, request)
        _bind_input(unit, source, reference, request)
    if args.stage == "plan":
        _bind_planning_input(args, source, unit)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join((str(source), str(APP))),
        "PYTHONDONTWRITEBYTECODE": "1",
        PILOT_ENV: "1" if _variant(source) == "pilot" else "0",
    }
    completed = subprocess.run(  # noqa: S603 仅执行本脚本的固定 worker 入口.
        [
            sys.executable,
            "-m",
            "scripts.template_reuse_pilot",
            "_worker",
            str(unit),
            "--operation",
            args.stage,
            "--source",
            str(source),
            *args.selection_arguments,
        ],
        cwd=unit,
        env=env,
        check=False,
    )
    _write_json(unit / f"{args.stage}-exit.json", {"returncode": completed.returncode})
    return completed.returncode == 0


def _bind_pair(parent: Path, repeat: int, reference: bytes, request: str) -> None:
    binding = {"request": request, "reference_sha256": sha256(reference).hexdigest(), "limits": LIMITS}
    manifest = parent / f"pair-{repeat:02d}.json"
    with _lock(parent / ".pair.lock"):
        for variant in ("baseline", "pilot"):
            sibling = parent / variant / f"run-{repeat:02d}" / "input.json"
            if sibling.exists():
                existing = _read_json(sibling)
                if {field: existing.get(field) for field in binding} != binding:
                    msg = f"同组对照已绑定另一份图片、提示或预算: {sibling}"
                    raise ValueError(msg)
        if manifest.exists() and _read_json(manifest) != binding:
            msg = f"成对实验输入已变化: {manifest}"
            raise ValueError(msg)
        if not manifest.exists():
            _write_json(manifest, binding)


def _variant(source: Path) -> str:
    return source.parents[2].name


def _bind_input(unit: Path, source: Path, reference: bytes, request: str) -> None:
    manifest = unit / "input.json"
    binding: InputBinding = {
        "request": request,
        "reference_sha256": sha256(reference).hexdigest(),
        "source_sha256": _tree_digest(source),
        "limits": LIMITS,
        "variant": _variant(source.resolve()),
    }
    if manifest.exists():
        previous = _read_json(manifest)
        previous.setdefault("variant", binding["variant"])
        if previous != binding or (unit / "input.png").read_bytes() != reference:
            msg = f"现有实验输入已绑定到另一份材料: {unit}"
            raise ValueError(msg)
        return
    _write(unit / "input.png", reference)
    _write_json(manifest, binding)


def _bind_planning_input(args: argparse.Namespace, source: Path, unit: Path) -> None:
    from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot  # noqa: PLC0415 避免准备快照时加载真实执行工作流.

    observation = read_observation_snapshot(args.observation)
    reference, request = _case(args)
    if reference.read_bytes() != observation.reference_bytes:
        msg = "固定观察绑定的参考图与该题参考图不同"
        raise ValueError(msg)
    pair_binding = {
        "observation_sha256": observation.content_sha256,
        "request": request,
        "time": LIMITS["time"],
    }
    _bind_planning_pair(unit.parents[2], args.repeat, pair_binding)
    _bind_input(unit, source, observation.reference_bytes, request)
    binding: FixedObservation = {
        "directory": str(args.observation),
        "observation_sha256": observation.content_sha256,
        "max_model_calls": 20,
        "max_output_tokens": 32768,
    }
    path = unit / "fixed-observation.json"
    if path.exists() and _read_json(path) != binding:
        msg = "本规划单元已固定另一份观察包"
        raise ValueError(msg)
    _write_json(path, binding)


def _bind_planning_pair(parent: Path, repeat: int, binding: dict[str, str | float]) -> None:
    manifest = parent / f"fixed-observation-pair-{repeat:02d}.json"
    with _lock(parent / ".pair.lock"):
        if manifest.exists() and _read_json(manifest) != binding:
            msg = f"规划对照须使用同一份观察、要求和时刻: {manifest}"
            raise ValueError(msg)
        if not manifest.exists():
            _write_json(manifest, binding)


def _plan(unit: Path, binding: InputBinding) -> int:
    from shader_deep.infrastructure.storage.planning_inputs import PlanningRenderOverrides  # noqa: PLC0415 执行时载入当前进程固定的应用快照.
    from shader_deep.workflows.planning.entry import run_planning  # noqa: PLC0415 执行时载入当前进程固定的应用快照.
    from shader_deep.workflows.planning.options import PlanningOptions  # noqa: PLC0415 执行时载入当前进程固定的应用快照.

    source = cast("FixedObservation", _read_json(unit / "fixed-observation.json"))
    attempts = list((unit / "planning").glob("*/result.json"))
    if len(attempts) == 1:
        return 0 if _read_json(attempts[0])["status"] == "completed" else 1
    if (unit / "plan-attempt.json").exists() or attempts:
        msg = "已有规划记录但无法确定一个结果。请保留该次证据并另用运行号。"
        raise RuntimeError(msg)
    _write_json(unit / "plan-attempt.json", {"operation": "plan"})
    options = PlanningOptions(output_dir=unit / "planning", max_model_calls=source["max_model_calls"], max_output_tokens=source["max_output_tokens"])
    outcome = run_planning(
        Path(source["directory"]),
        binding["request"],
        options=options,
        generation_options=PlanningRenderOverrides(time=binding["limits"]["time"]),
        expected_observation_sha256=source["observation_sha256"],
    )
    return 0 if outcome.status == "completed" else 1


def _begin(unit: Path, binding: InputBinding) -> WorkflowState:
    from shader_deep.workflows.optimization_workflow import read_workflow, start_workflow  # noqa: PLC0415 执行时载入当前进程固定的应用快照.

    runs = list((unit / "workflow").glob("*/workflow.json"))
    if len(runs) == 1:
        return read_workflow(runs[0].parent)
    if (unit / "start-attempt.json").exists() or runs:
        msg = "已有开始记录但无法确定一个运行. 请保留该次证据并另用运行号."
        raise RuntimeError(msg)
    _write_json(unit / "start-attempt.json", {"operation": "start"})
    return start_workflow(unit / "input.png", binding["request"], output_dir=unit / "workflow", **binding["limits"])


def _advance(unit: Path, state: WorkflowState, *, select_default: bool) -> WorkflowState:
    from shader_deep.infrastructure.storage.planning_package import read_planning_package  # noqa: PLC0415 执行时载入当前进程固定的应用快照.
    from shader_deep.workflows.optimization_workflow import (  # noqa: PLC0415 执行时载入当前进程固定的应用快照.
        advance_workflow,
        parse_workflow_decision,
    )

    if state.phase != "gate_a" or state.round:
        return state
    if state.inflight or state.pending_stage or state.reason or state.observation_revision_request or state.observation_retry_available:
        return _hold(unit, state, "上游仍有待处理事项")
    if not state.planning_path or not state.criteria_path:
        return _hold(unit, state, "缺少正式规划或标准草案")
    directory = Path(state.directory)
    package = read_planning_package(directory / state.planning_path, expected_planning_sha256=state.planning_sha256)
    planning = package.report
    if not select_default and (len(planning.sketches) != 1 or planning.sketches[0].alternatives or planning.extra_candidates):
        return _hold(unit, state, "有多个可选方案, 实验脚本只预设选择唯一方案")
    selected = "S1" if select_default else planning.sketches[0].id
    if package.manifest.sketch_status.get(selected) != "completed":
        return _hold(unit, state, f"整图方案 {selected} 尚未完成")
    decision = {"action": "generate_scene", "sketch_id": selected, "criteria": _read_json(directory / state.criteria_path)}
    decision["run_id"] = directory.name
    decision["expected_revision"] = state.revision
    _write_json(unit / "experimental-gate-a.json", decision)
    policy = "experiment_select_s1_default" if select_default else "only_completed_plan_without_alternatives"
    _write_json(unit / "experimental-selection.json", {"policy": policy, "sketch_id": selected})
    return advance_workflow(directory, parse_workflow_decision(state, decision))


def _retry_review(unit: Path, state: WorkflowState) -> WorkflowState:
    from shader_deep.workflows.optimization_workflow import (  # noqa: PLC0415 执行时载入当前进程固定的应用快照.
        advance_workflow,
        parse_workflow_decision,
    )

    candidate = state.current_candidate
    record = unit / "experimental-retry-review.json"
    if state.phase != "gate_b" or state.inflight or state.pending_stage or candidate is None or candidate.review_path or record.exists():
        return state
    decision = {"action": "retry_review", "run_id": Path(state.directory).name, "candidate_id": candidate.id, "expected_revision": state.revision}
    parsed = parse_workflow_decision(state, decision)
    _write_json(record, decision)
    return advance_workflow(Path(state.directory), parsed)


def _hold(unit: Path, state: WorkflowState, reason: str) -> WorkflowState:
    _write_json(unit / "experimental-hold.json", {"phase": state.phase, "reason": reason})
    return state


def _worker(args: argparse.Namespace) -> int:
    unit = args.root
    binding = cast("InputBinding", _read_json(unit / "input.json"))

    if Path(shader_deep.__file__ or "").resolve().parent.parent != args.source or _tree_digest(args.source) != binding["source_sha256"]:
        msg = "导入的应用与绑定的源码快照不一致"
        raise ValueError(msg)
    variant = _variant(args.source)
    if binding.get("variant", variant) != variant or os.environ.get(PILOT_ENV, "0") != ("1" if variant == "pilot" else "0"):
        msg = "当前规则开关与绑定的实验分组不一致"
        raise ValueError(msg)
    _write_json(unit / "variant.json", {"variant": variant, "template_reuse_pilot": variant == "pilot"})
    if sha256((unit / "input.png").read_bytes()).hexdigest() != binding["reference_sha256"]:
        msg = "固定参考图已变化"
        raise ValueError(msg)
    model = model_configuration_status()
    if not model["ready"]:
        msg = "项目的模型配置不完整"
        raise ValueError(msg)
    fingerprint = _model_fingerprint(str(model["group"]))
    _record_model(args.source.parents[4], model, fingerprint)
    _write_json(
        unit / f"invocation-{args.operation}-model.json",
        {"configuration_sha256": fingerprint, "checked_at": datetime.now(UTC).isoformat(), "scope": "current_invocation_only"},
    )
    from scripts.template_reuse_receipts import capture_request_receipts  # noqa: PLC0415 启动工作进程后才安装实验专用请求回执.

    with capture_request_receipts(unit / "request-receipts.jsonl"):
        return _dispatch_worker(unit, args, binding)


def _dispatch_worker(unit: Path, args: argparse.Namespace, binding: InputBinding) -> int:
    if args.operation == "plan":
        return _plan(unit, binding)
    if args.operation == "run":
        started = _workflow_step(unit, binding, "start", select_default=False)
        if started and not _read_json(unit / "result.json").get("current_candidate"):
            return started
        return _workflow_step(unit, binding, "advance", select_default=args.select_default)
    return _workflow_step(unit, binding, args.operation, select_default=args.select_default)


def _workflow_step(unit: Path, binding: InputBinding, operation: str, *, select_default: bool) -> int:
    from shader_deep.workflows.optimization_workflow import read_workflow  # noqa: PLC0415 执行时载入当前进程固定的应用快照.

    if operation == "start":
        state = _begin(unit, binding)
    else:
        runs = list((unit / "workflow").glob("*/workflow.json"))
        if len(runs) != 1:
            msg = "门禁 A 推进需要一个已登记的工作流运行"
            raise RuntimeError(msg)
        previous = read_workflow(runs[0].parent)
        state = _retry_review(unit, previous) if operation == "retry-review" else _advance(unit, previous, select_default=select_default)
    _write(unit / "result.json", state.model_dump_json(indent=2).encode())
    sys.stdout.write(f"{unit}: {state.phase} {state.reason or ''}\n")
    sys.stdout.flush()
    if operation in {"advance", "retry-review"}:
        return 0 if state.current_candidate and state.current_candidate.review_path else 1
    return 0 if state.phase == "gate_a" and state.criteria_path and not state.reason and not state.inflight else 1


def _model_fingerprint(group: str) -> str:
    try:
        endpoint = urlsplit(os.getenv(f"{group}_BASE_URL", "").strip())
        # 用户信息和查询参数可能携带凭据。只比较协议、主机、端口和请求路径。
        transport = (endpoint.scheme, endpoint.hostname, endpoint.port, endpoint.path)
    except ValueError:
        msg = "模型服务地址格式无效"
        raise ValueError(msg) from None
    options = ()
    if group == "OPENROUTER":
        options = tuple(os.getenv(key, "").strip() for key in ("OPENROUTER_REASONING_EFFORT", "OPENROUTER_PROVIDER_SORT"))
    return sha256(json.dumps((transport, options)).encode()).hexdigest()


def _record_model(root: Path, model: dict[str, str | bool], fingerprint: str) -> None:
    path = root / "model.json"
    with _lock(root / ".model.lock"):
        if path.exists() and model != _read_json(path):
            msg = "当前模型与实验已登记的模型不同"
            raise ValueError(msg)
        if not path.exists():
            _write_json(path, model)
        config_path = root / "model-config.json"
        if config_path.exists() and _read_json(config_path)["configuration_sha256"] != fingerprint:
            msg = "当前模型的服务地址或推理配置与实验登记不同"
            raise ValueError(msg)
        if not config_path.exists():
            _write_json(config_path, {"configuration_sha256": fingerprint, "first_checked_at": datetime.now(UTC).isoformat()})


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["snapshot", "start", "advance", "retry-review", "run", "plan", "_worker"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--variant", choices=["baseline", "pilot", "both"], default="both")
    parser.add_argument("--case", action="append")
    parser.add_argument("--prompt", choices=["neutral", "original", "both"], default="both")
    parser.add_argument("--repeat", type=int, default=1, help="指定独立重复序号")
    parser.add_argument("--select-default", action="store_true", help="实验门禁 A 统一选择已完成 S1 的默认机制")
    parser.add_argument("--png", type=Path)
    parser.add_argument("--request", help="自带图片的中性要求")
    parser.add_argument("--observation", type=lambda value: Path(value).resolve(), help="plan 使用的固定正式观察包")
    parser.add_argument("--operation", choices=["start", "advance", "retry-review", "run", "plan"], help=argparse.SUPPRESS)
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.root = args.root.resolve()
    if args.png and (len(args.case or ()) != 1 or args.prompt != "neutral"):
        parser.error("自带图要求明确提供单个题号和 --prompt neutral")
    if args.repeat < 1 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", case) for case in args.case or ()):
        parser.error("重复序号须为正数, 题号只能包含英文字母、数字、下划线和连字符")
    if args.stage == "plan" and (args.observation is None or len(args.case or ()) != 1 or args.prompt == "both"):
        parser.error("plan 需要一份基线可读正式观察包, 以及明确的单条题号和提示模式")
    if args.stage == "retry-review" and (len(args.case or ()) != 1 or args.prompt == "both" or args.variant == "both"):
        parser.error("retry-review 需明确选择一个候选所属的实验单元")
    if args.select_default and args.stage not in {"run", "advance", "_worker"}:
        parser.error("--select-default 只用于 run 或 advance")
    args.selection_arguments = ["--select-default"] if args.select_default else []
    if args.request and not args.png:
        parser.error("--request 只适用于自带图片")
    return args


def main() -> int:
    """执行指定版本和阶段, 已完成运行保留原目录."""
    args = _args()
    if args.stage == "_worker":
        return _worker(args)
    variants = ("baseline", "pilot") if args.variant == "both" else (args.variant,)
    prompts = ("neutral", "original") if args.prompt == "both" else (args.prompt,)
    if args.stage == "snapshot":
        for variant in variants:
            _snapshot(args.root, variant)
        return 0
    outcomes = [
        _run_unit(argparse.Namespace(**{**vars(args), "case": case, "prompt": prompt}), variant)
        for case in args.case or CASES
        for prompt in prompts
        for variant in variants
    ]
    return 0 if all(outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
