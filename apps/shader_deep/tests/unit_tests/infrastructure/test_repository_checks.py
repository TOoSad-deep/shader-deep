"""仓库检查实际拒绝越界依赖和失效导航, 不对文案或文件数做快照."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from scripts.check_distribution import check_wheel
from scripts.check_repository import check_imports, check_links, main


class RepositoryChecksTests(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name)
        self.source = self.app / "src" / "shader_deep"
        self.source.mkdir(parents=True)
        (self.app / "README.md").write_text("# 项目\n", encoding="utf-8")
        (self.app / "AGENTS.md").write_text("# 入口\n", encoding="utf-8")

    def source_file(self, name: str, content: str) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_relative_and_type_imports_cannot_bypass_domain_boundary(self) -> None:
        path = self.source_file(
            "domain/rules.py",
            "from .models import Record\nfrom ..infrastructure.storage import save\n"
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from shader_deep import agents\n",
        )
        findings = check_imports(self.app)
        self.assertEqual({finding.line for finding in findings}, {2, 5})
        self.assertTrue(all(finding.path == path for finding in findings))

    def test_domain_dynamic_import_and_renderer_framework_are_rejected(self) -> None:
        self.source_file("domain/loader.py", 'import importlib\nimportlib.import_module("shader_deep.agents.analysis.native")\n')
        self.source_file("rendering/renderer.py", "import langchain_anthropic\n")
        self.source_file("domain/models.py", "from pydantic import BaseModel\n")
        self.assertEqual(len(check_imports(self.app)), 2)

    def test_current_code_cannot_import_retired_execution(self) -> None:
        self.source_file("agents/worker.py", "from shader_deep.analysis.loop import AnalysisLoop\n")
        self.source_file("analysis/loop.py", "from shader_deep.runtime.runner import AnalysisLoop\n")
        findings = check_imports(self.app)
        self.assertEqual(len(findings), 1)
        self.assertIn("shader_deep.analysis.loop", findings[0].message)

    def test_optimization_rejects_frameworks_execution_layers_and_legacy(self) -> None:
        imports = (
            ("import langchain", "langchain"),
            ("import langchain_openai", "langchain_openai"),
            ("import deepagents", "deepagents"),
            ("import langgraph", "langgraph"),
            ("import openai", "openai"),
            ("import anthropic", "anthropic"),
            ("from .. import workflows", "shader_deep.workflows"),
            ("from shader_deep.agents.analysis import run_analysis", "shader_deep.agents.analysis"),
            ("from shader_deep.cli import workflow", "shader_deep.cli"),
            ("from shader_deep import web", "shader_deep.web"),
            ("from ..runtime import runner", "shader_deep.runtime"),
        )
        path = self.source_file("optimization/search.py", "\n".join(statement for statement, _ in imports))
        findings = check_imports(self.app)
        self.assertEqual(len(findings), len(imports))
        for line, (finding, (_, module)) in enumerate(zip(findings, imports, strict=True), start=1):
            self.assertEqual((finding.path, finding.line), (path, line))
            self.assertIn(f"不允许依赖 {module};", finding.message)

    def test_optimization_accepts_numeric_dependencies(self) -> None:
        self.source_file(
            "optimization/search.py",
            "from pathlib import Path\nfrom PIL import Image\nfrom pydantic import BaseModel\n"
            "from . import objective\nfrom ..domain import shader_parameters\n"
            "from shader_deep.imaging import png16\nfrom shader_deep import rendering\n",
        )
        self.assertEqual(check_imports(self.app), [])

    def test_cli_and_web_cannot_import_retired_execution(self) -> None:
        cli = self.source_file("cli/workflow.py", "from shader_deep.runtime import runner\n")
        web = self.source_file("web/jobs.py", "from shader_deep import analysis_cli\n")
        self.assertEqual({finding.path for finding in check_imports(self.app)}, {cli, web})

    def test_retired_execution_imports_are_rejected_without_compatibility_exceptions(self) -> None:
        path = self.source_file("agents/worker.py", "from shader_deep.compatibility.four_library.exploration.agent import run_exploration\n")
        findings = check_imports(self.app)
        self.assertEqual({finding.path for finding in findings}, {path})
        self.assertIn("shader_deep.compatibility", findings[0].message)

    def test_workflow_frontends_use_only_public_workflow_interfaces(self) -> None:
        cli = self.source_file("cli/workflow.py", "from ..workflows.optimization_workflow.storage import _save\n")
        web = self.source_file("web/jobs.py", "from shader_deep.workflows import optimization_workflow as workflow\nworkflow.stages._observe()\n")
        studio = self.source_file(
            "studio.py",
            'from importlib import import_module as load\nload("shader_deep.workflows.optimization_workflow.storage")\n',
        )
        self.source_file("workflows/optimization_workflow/query.py", "from .storage import read_workflow\n")
        self.source_file("workflows/optimization_workflow/storage.py", "def read_workflow(): pass\n")
        self.source_file(
            "web/server.py",
            "from shader_deep.workflows.optimization_workflow import advance_workflow\n"
            "from shader_deep.workflows.optimization_workflow.query import read_workflow\n",
        )
        self.assertEqual({(finding.path, finding.line) for finding in check_imports(self.app)}, {(cli, 1), (web, 2), (studio, 2)})

    def test_workflow_frontend_cannot_route_around_the_boundary_in_type_imports(self) -> None:
        path = self.source_file(
            "cli/workflow.py",
            "from typing import TYPE_CHECKING as CHECK\nif CHECK:\n    from shader_deep.workflows.optimization_workflow import storage\n",
        )
        self.assertEqual([(finding.path, finding.line) for finding in check_imports(self.app)], [(path, 3)])

    def test_workflow_frontend_cannot_reach_private_storage_through_a_local_alias(self) -> None:
        path = self.source_file(
            "web/jobs.py",
            "def archive():\n    from shader_deep.workflows import optimization_workflow as workflow\n    return workflow.storage._save()\n",
        )
        self.assertEqual([(finding.path, finding.line) for finding in check_imports(self.app)], [(path, 3)])

    def test_workflow_frontend_allows_public_local_alias_and_respects_parameter_scope(self) -> None:
        self.source_file(
            "web/jobs.py",
            "from shader_deep.workflows import optimization_workflow as workflow\n"
            "def read():\n"
            "    from shader_deep.workflows import optimization_workflow as service\n"
            "    return service.read_workflow()\n"
            "def save_local_draft(workflow):\n"
            "    return workflow.storage.save_draft()\n",
        )
        self.assertEqual(check_imports(self.app), [])

    def test_storage_can_reference_execution_types_but_cannot_import_running_agents(self) -> None:
        path = self.source_file(
            "infrastructure/storage/planning_inputs.py",
            "import typing as annotations\n"
            "if not annotations.TYPE_CHECKING:\n"
            "    from shader_deep.agents.generation import run_generation\n"
            "else:\n"
            "    from shader_deep.agents.generation import GenerationOutcome\n"
            "def recreate():\n"
            "    from shader_deep.workflows.planning import run_planning\n",
        )
        self.assertEqual([(finding.path, finding.line) for finding in check_imports(self.app)], [(path, 3), (path, 7)])

    def test_benchmark_truth_stays_outside_production_and_http_adapters(self) -> None:
        generation = self.source_file("agents/generation/agent.py", "from shader_deep.domain.benchmark import BenchmarkTask\n")
        production = self.source_file(
            "workflows/generation.py", "from .benchmark.service import BenchmarkService\nfrom shader_deep.web import bench_data\n"
        )
        web = self.source_file(
            "web/bench.py",
            "from shader_deep.infrastructure.storage import benchmark_dataset\n"
            "from shader_deep.domain.benchmark import BenchmarkTask\n"
            "from shader_deep.domain.benchmark_batch import StartBenchmark\n",
        )
        service = self.source_file(
            "workflows/benchmark/service.py",
            "from shader_deep.infrastructure.storage.benchmark_dataset import read_benchmark_dataset\nfrom shader_deep.web import jobs\n",
        )
        self.source_file("web/bench_data.py", "from shader_deep.workflows.benchmark.service import BenchmarkService\n")
        self.assertEqual(
            {(finding.path, finding.line) for finding in check_imports(self.app)},
            {(generation, 1), (production, 1), (production, 2), (web, 1), (web, 2), (service, 2)},
        )

    def test_production_uses_the_captured_plan_and_cascade_uses_observation_values(self) -> None:
        generation = self.source_file(
            "agents/generation/tools/session.py",
            "from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs\n"
            "from shader_deep.infrastructure.storage.planning_package import read_planning_package\n",
        )
        cascade = self.source_file(
            "workflows/planning/cascade.py",
            "from typing import TYPE_CHECKING\n"
            "from shader_deep.domain.scene_observations import SceneObservations\n"
            "if TYPE_CHECKING:\n"
            "    from shader_deep.infrastructure.storage.observation_package import ObservationSnapshot\n"
            "from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot\n",
        )
        self.assertEqual({(finding.path, finding.line) for finding in check_imports(self.app)}, {(generation, 2), (cascade, 5)})

    def test_import_time_cycle_reports_the_modules_and_an_import_site(self) -> None:
        first = self.source_file("domain/first.py", "from . import second\n")
        second = self.source_file("domain/second.py", "from . import first\n")
        findings = check_imports(self.app)
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertIn((finding.path, finding.line), {(first, 1), (second, 1)})
        self.assertIn("循环依赖", finding.message)
        self.assertIn("shader_deep.domain.first", finding.message)
        self.assertIn("shader_deep.domain.second", finding.message)

    def test_type_references_and_deferred_feedback_do_not_create_import_time_cycles(self) -> None:
        self.source_file("domain/__init__.py", "from .first import First\n")
        self.source_file("domain/first.py", "from . import second\nclass First: pass\n")
        self.source_file(
            "domain/second.py",
            "from typing import TYPE_CHECKING as CHECK\n"
            "if CHECK:\n    from .first import First\n"
            "def feedback():\n    from .first import First\n    return First\n",
        )
        self.assertEqual(check_imports(self.app), [])

    def test_links_accept_encoded_paths_and_ignore_fenced_examples(self) -> None:
        (self.app / "设计 说明.md").write_text("# 说明\n", encoding="utf-8")
        (self.app / "README.md").write_text(
            "[说明](%E8%AE%BE%E8%AE%A1%20%E8%AF%B4%E6%98%8E.md#结构)\n"
            "[入口][guide]\n[guide]: AGENTS.md\n```md\n[示例](missing.md)\n```\n"
            "`[占位](missing.md)`\n[网站](https://example.com/missing)\n",
            encoding="utf-8",
        )
        self.assertEqual(check_links(self.app), [])

    def test_links_reject_missing_targets_and_undefined_references(self) -> None:
        (self.app / "README.md").write_text("[失效](missing.md)\n[未定义][unknown]\n", encoding="utf-8")
        findings = check_links(self.app)
        self.assertEqual({finding.line for finding in findings}, {1, 2})

    def test_source_module_readme_links_are_checked_relative_to_the_module(self) -> None:
        module = self.source_file("runtime/execution.py", '"""执行记录."""\n').parent
        readme = module / "README.md"
        readme.write_text("[有效入口](execution.py)\n[失效入口](missing.py)\n", encoding="utf-8")
        findings = check_links(self.app)
        self.assertEqual(len(findings), 1)
        self.assertEqual((findings[0].path, findings[0].line), (readme, 2))

    def test_cli_fails_then_passes_after_boundary_is_repaired(self) -> None:
        path = self.source_file("domain/rules.py", "from shader_deep.workflows.analysis import run_analysis\n")
        with patch("sys.argv", ["check_repository", "--root", str(self.app)]), redirect_stdout(StringIO()):
            self.assertEqual(main(), 1)
            path.write_text("from shader_deep.domain.tasks import TaskRecord\n", encoding="utf-8")
            self.assertEqual(main(), 0)

    def test_wheel_check_rejects_files_absent_from_source_before_importing(self) -> None:
        self.source_file("web/assets/studio.html", "")
        wheel = self.app / "fixture.whl"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("shader_deep/web/assets/", "")
            archive.writestr("shader_deep/web/assets/studio.html", "")
            archive.writestr("shader_deep/web/assets/obsolete.js", "")
            archive.writestr("shader_deep_app-0.1.0.dist-info/RECORD", "")
        with self.assertRaisesRegex(ValueError, r"files absent from source: shader_deep/web/assets/obsolete\.js$"):
            check_wheel(wheel, source_root=self.source.parent)

    def test_wheel_check_reports_omitted_application_modules(self) -> None:
        self.source_file("workflows/optimization_workflow/query.py", "")
        wheel = self.app / "fixture.whl"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("shader_deep_app-0.1.0.dist-info/RECORD", "")
        with self.assertRaisesRegex(ValueError, r"missing application modules: shader_deep/workflows/optimization_workflow/query\.py$"):
            check_wheel(wheel, source_root=self.source.parent)
