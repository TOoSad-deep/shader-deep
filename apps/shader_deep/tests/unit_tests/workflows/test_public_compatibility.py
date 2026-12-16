"""保留 Shader Deep 公开调用形式和历史 CLI 行为."""

from __future__ import annotations

import io
import json
import runpy
import sys
from contextlib import redirect_stderr, redirect_stdout
from inspect import Parameter, Signature, isclass, signature
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from shader_deep import api
from shader_deep.cli.workflow import main as workflow_main
from shader_deep.web.jobs import ArchivedProcess, Job, Submission

_PUBLIC_TYPES = (
    "AnalysisOptions",
    "AnalysisOutcome",
    "BoundReviewCriteria",
    "DimensionCriteria",
    "GateADecision",
    "GateBDecision",
    "GenerationComparison",
    "GenerationIncompleteError",
    "GenerationOptions",
    "GenerationOutcome",
    "GenerationPlan",
    "LocalProbeBinding",
    "ParameterSpec",
    "PixelRegion",
    "PlanningGenerationComparison",
    "PlanningOptions",
    "PlanningOutcome",
    "RequiredRegion",
    "ReviewActionSummary",
    "ReviewCoverage",
    "ReviewOptions",
    "ReviewOutcome",
    "ReviewRequest",
    "ReviewSample",
    "SceneElementSource",
    "VerifiedSnippet",
    "WorkflowState",
)

_PUBLIC_FUNCTIONS = {
    "advance_workflow": (("directory", "decision"), {"model": None}),
    "freeze_workflow_review": (("request",), {}),
    "generate_shader": (("path", "prompt"), {"options": None}),
    "generate_task": (("state", "task_id"), {"asset_root": None, "options": None}),
    "read_generation_comparison": (("directory",), {}),
    "read_observation_package": (("directory",), {}),
    "read_planning_package": (("directory",), {}),
    "read_planning_sketch": (("directory", "sketch_id"), {"alternative_index": None}),
    "read_report_package": (("directory",), {}),
    "read_review_package": (("directory",), {}),
    "read_sketch": (("directory", "sketch_id"), {"alternative": None}),
    "read_workflow": (("directory",), {}),
    "republish_review": (("run_dir",), {}),
    "run_analysis": (("path", "prompt"), {"options": None, "revision": None, "model": None}),
    "run_analysis_task": (("state", "task_id"), {"asset_root": None, "options": None, "revision": None, "model": None}),
    "run_generation": (("state", "task_id"), {"asset_root": None, "options": None}),
    "run_generation_comparison": (
        ("report_dir", "plans", "request"),
        {
            "background": Parameter.empty,
            "state": None,
            "baseline_id": None,
            "asset_root": None,
            "width": None,
            "height": None,
            "time": 0.0,
            "max_attempts": 3,
            "output_dir": None,
        },
    ),
    "run_generation_from_planning": (
        ("planning_dir",),
        {
            "sketch_id": Parameter.empty,
            "alternative_index": None,
            "options": None,
            "verified_snippets": (),
            "local_probe": None,
            "revision_candidate": None,
            "revision_guidance": None,
            "model": None,
        },
    ),
    "run_generation_from_report": (
        ("report_dir", "sketch_id", "request"),
        {
            "background": Parameter.empty,
            "alternative": None,
            "state": None,
            "baseline_id": None,
            "asset_root": None,
            "width": None,
            "height": None,
            "time": 0.0,
            "max_attempts": 3,
            "output_dir": None,
            "visual_memory": False,
            "max_model_calls": None,
            "optimize_parameters": False,
        },
    ),
    "run_planning": (
        ("observation_dir", "request"),
        {"options": None, "generation_options": None, "model": None, "revision_feedback": (), "revision": None},
    ),
    "run_planning_generation_comparison": (
        ("planning_dir", "plans"),
        {"options": None, "criteria": None, "local_probes": (), "review_options": None, "verified_snippets": (), "model": None},
    ),
    "run_review": (("reference_path", "rendered_path", "request"), {"options": None, "model": None}),
    "run_scene_generation": (
        ("elements", "request"),
        {
            "background": Parameter.empty,
            "layout": "保持原图布局与遮挡",
            "width": None,
            "height": None,
            "time": 0.0,
            "max_attempts": 3,
            "output_dir": None,
        },
    ),
    "run_shader": (("path", "prompt"), {"options": None}),
    "run_workflow_review": (
        ("reference_path", "rendered_path", "criteria"),
        {
            "options": None,
            "reference_measurements": (),
            "optimization_regions": (),
            "source": None,
            "expand_views": False,
            "resample_regions": (),
            "rendered_time": None,
            "model": None,
        },
    ),
    "select_generation_comparison": (("directory", "item_index", "candidate_id"), {"reason": None}),
    "start_workflow": (
        ("reference_path", "request"),
        {
            "output_dir": None,
            "max_rounds": 4,
            "max_scene_attempts": 64,
            "max_model_calls": 100,
            "max_output_tokens": 256000,
            "max_total_tokens": None,
            "model_context_tokens": None,
            "time": 0.0,
            "model": None,
            "visual_memory": True,
        },
    ),
}


class PublicCompatibilityTests(TestCase):
    def test_public_exports_are_available(self) -> None:
        self.assertEqual(set(_PUBLIC_TYPES).union(_PUBLIC_FUNCTIONS) - set(api.__all__), set())
        for name in _PUBLIC_TYPES:
            with self.subTest(export=name):
                self.assertTrue(isclass(getattr(api, name)))

    def test_public_function_call_forms(self) -> None:
        for name, (positional, keywords) in _PUBLIC_FUNCTIONS.items():
            with self.subTest(export=name):
                form = signature(getattr(api, name))
                expected = Signature(
                    [
                        *(Parameter(key, Parameter.POSITIONAL_OR_KEYWORD) for key in positional),
                        *(Parameter(key, Parameter.KEYWORD_ONLY, default=default) for key, default in keywords.items()),
                    ]
                )
                # 新增带默认值的仅关键字参数时, 既有调用形式仍然有效.
                parameters = [
                    parameter.replace(annotation=Parameter.empty)
                    for parameter in form.parameters.values()
                    if parameter.name in expected.parameters or parameter.kind != Parameter.KEYWORD_ONLY or parameter.default is Parameter.empty
                ]
                self.assertEqual(str(Signature(parameters)), str(expected))

    def test_legacy_main_script_still_displays_generation_help(self) -> None:
        script = Path(__file__).resolve().parents[3] / "main.py"
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", [str(script), "--help"]),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as result,
        ):
            runpy.run_path(str(script), run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        self.assertIn("--max-attempts", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_completed_legacy_run_remains_readable_and_downloadable(self) -> None:
        job_root = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = job_root / "output" / "run-legacy"
        legacy = (Path(__file__).resolve().parents[1] / "fixtures" / "legacy_workflow_acceptance.json").read_bytes()
        (root / "delivery").mkdir(parents=True)
        (root / "delivery" / "acceptance.json").write_bytes(legacy)
        snapshot = root / "workflow.json"
        original = self._completed_state(root).encode()
        snapshot.write_bytes(original)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["shader-deep-workflow", "status", str(root)]), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(workflow_main(), 0)
        state = json.loads(stdout.getvalue())
        self.assertEqual((state["phase"], state["revision"], state["delivery_path"]), ("completed", 4, "delivery"))
        self.assertEqual(stderr.getvalue(), "")

        job = Job("legacy", job_root, Submission(mode="workflow", prompt="复现参考图"), ArchivedProcess(0))
        artifact = "output/run-legacy/delivery/acceptance.json"
        view = job.snapshot()
        self.assertEqual(view["status"], "completed")
        files = view["files"]
        if not isinstance(files, list):
            self.fail("工作台未返回制品列表")
        self.assertIn({"name": artifact, "url": f"/files/legacy/{artifact}"}, files)
        self.assertEqual(job.file(artifact).read_bytes(), legacy)
        self.assertEqual(snapshot.read_bytes(), original)

    @staticmethod
    def _completed_state(root: Path) -> str:
        return json.dumps(
            {
                "schema_version": "shader_workflow_v1",
                "revision": 4,
                "directory": str(root),
                "phase": "completed",
                "reference_sha256": "2" * 64,
                "request": "复现参考图",
                "width": 8,
                "height": 8,
                "remaining_model_calls": 0,
                "delivery_path": "delivery",
            }
        )

    def test_workflow_status_missing_run_is_an_input_error(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())) / "missing"
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["shader-deep-workflow", "status", str(root)]), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(workflow_main(), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("workflow.json", stderr.getvalue())
        self.assertFalse(root.exists())
