import hashlib
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from scripts.template_reuse_blind import main
from shader_deep.domain.review_items import CheckAnswer, summarize_checks
from shader_deep.domain.visual_review import ReviewSource
from shader_deep.imaging.review_evidence import WorkflowEvidence
from shader_deep.infrastructure.storage.review_package import (
    capture_workflow_review_source,
    freeze_workflow_review,
    read_review_package,
    write_review_package,
)
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
from tests.unit_tests.fixtures._review_fixture import review_request


class TemplateReuseBlindTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.reference = self._write_image("reference.png", (4, 3), "blue")
        ratings = {
            "schema_version": 1,
            "task_id": "test",
            "reference_sha256": hashlib.sha256(self.reference.read_bytes()).hexdigest(),
            "canvas_wh": [4, 3],
            "time_seconds": 0.0,
            "rois": {"detail": [1, 1, 4, 3]},
            "checks": [{"id": "visible", "rois": ["detail"], "expected": "red", "tolerance": "none", "pass_if": "red"}],
        }
        self.ratings_path = self.root / "ratings.json"
        self.ratings_path.write_text(json.dumps(ratings))
        self.digest = hashlib.sha256(self.ratings_path.read_bytes()).hexdigest()
        self.output = self.root / "view"
        self.audit_path = self.root / "private.json"

    def _write_image(self, name: str, size: tuple[int, int], color: str) -> Path:
        path = self.root / name
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Version", "secret-build")
        with Image.new("RGB", size, color) as image:
            image.save(path, pnginfo=metadata)
        return path

    def _run(self, entries: list[dict[str, str]], *, smoke: bool = True) -> int:
        candidates = self.root / "candidates.json"
        candidates.write_text(json.dumps(entries))
        args = [
            "template_reuse_blind.py",
            "--ratings",
            str(self.ratings_path),
            "--ratings-sha256",
            self.digest,
            "--reference",
            str(self.reference),
            "--candidates",
            str(candidates),
            "--output",
            str(self.output),
            "--private-map",
            str(self.audit_path),
        ]
        if smoke:
            args.append("--smoke")
        with patch("sys.argv", args):
            return main()

    def test_uses_same_crop_and_keeps_failures_and_source_info_private(self) -> None:
        source = self._write_image("secret-build.png", (4, 3), "red")
        self._write_image("wrong-size.png", (3, 3), "red")
        entries = [
            {"id": "secret-build", "status": "completed", "png": source.name},
            {"id": "wrong-size", "status": "completed", "png": "wrong-size.png"},
            {"id": "stopped", "status": "partial", "reason": "private stop reason"},
        ]
        self.assertEqual(self._run(entries), 1)
        self.assertEqual(self.ratings_path.read_bytes(), (self.output / "ratings.json").read_bytes())
        review = json.loads((self.output / "review.json").read_text())
        self.assertEqual(review["ratings_sha256"], self.digest)
        self.assertEqual(
            review["candidates"], [{"id": "candidate-001", "status": None, "checks": [{"id": "visible", "status": None, "evidence": ""}]}]
        )
        for role, color in (("reference", (0, 0, 255)), ("candidate-001", (255, 0, 0))):
            with Image.open(self.output / role / "detail.png") as crop:
                self.assertEqual(crop.size, (3, 2))
                self.assertEqual(crop.getpixel((0, 0)), color)
                self.assertNotIn("Version", crop.info)
        audit = json.loads(self.audit_path.read_text())
        attempts = {attempt["source"]["id"]: attempt for attempt in audit["attempts"]}
        self.assertEqual(attempts["secret-build"]["alias"], "candidate-001")
        self.assertEqual(attempts["secret-build"]["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertIsNone(attempts["wrong-size"]["alias"])
        self.assertIn("尺寸", attempts["wrong-size"]["evidence_error"])
        self.assertEqual(stat.S_IMODE(self.audit_path.stat().st_mode), 0o600)

    def test_failed_only_preserves_audit_but_publishes_no_review_directory(self) -> None:
        entries = [{"id": "stopped", "status": "blocked", "reason": "budget exhausted"}]
        self.assertEqual(self._run(entries), 2)
        self.assertFalse(self.output.exists())
        self.assertIn("budget exhausted", self.audit_path.read_text())

    def test_refuses_mismatched_frozen_ratings_before_writing_outputs(self) -> None:
        self.ratings_path.write_text("{}")
        with self.assertRaises(SystemExit) as result:
            self._run([{"id": "stopped", "status": "blocked", "reason": "budget exhausted"}])
        self.assertEqual(result.exception.code, 2)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.audit_path.exists())

    def _unit(self) -> tuple[Path, Path, WorkflowState]:
        unit = self.root / "private-unit"
        directory = unit / "workflow" / "workflow-run"
        directory.mkdir(parents=True)
        reference = self.reference.read_bytes()
        reference_sha = hashlib.sha256(reference).hexdigest()
        (unit / "input.png").write_bytes(reference)
        (unit / "input.json").write_text(json.dumps({"reference_sha256": reference_sha, "limits": {"time": 0.0}, "request": "固定测试"}))
        (directory / "reference.png").write_bytes(reference)
        return (
            unit,
            directory,
            WorkflowState(
                directory=str(directory),
                phase="gate_a",
                width=4,
                height=3,
                request="固定测试",
                reference_sha256=reference_sha,
                remaining_model_calls=1,
            ),
        )

    def _formal_review(self, directory: Path, state: WorkflowState) -> WorkflowState:
        shader = directory / "candidate.glsl"
        shader.write_text("void mainImage(out vec4 c, in vec2 p) { c = vec4(1.0); }")
        preview = directory / "preview.png"
        preview.write_bytes(self._write_image("synthetic-candidate.png", (4, 3), "red").read_bytes())
        request = review_request()
        dimensions = tuple(row.model_copy(update={"source_refs": ("F1",)}) if row.required_checks else row for row in request.dimensions)
        criteria = freeze_workflow_review(request.model_copy(update={"protocol": "visual_review_v2", "dimensions": dimensions}))
        (directory / "frozen.json").write_text(criteria.model_dump_json())
        source = capture_workflow_review_source(
            directory / "reference.png",
            preview,
            directory / "review-input",
            criteria,
            WorkflowEvidence(rendered_time=0.0),
            source=ReviewSource(candidate_id="candidate-test", run_id="generation"),
        )
        answers = tuple(CheckAnswer(check_id=check.check_id, rationale="冻结样例已核对") for check in source.criteria.checks)
        submission = summarize_checks(source.criteria, source.coverage, answers, summary="固定样例")
        review = read_review_package(write_review_package(directory / "formal-review", source, submission, check_answers=answers))
        candidate = WorkflowCandidate(
            id="candidate-test",
            native_id="native-test",
            task_id="task-test",
            planning_path="planning",
            observation_path="observation",
            scene_criteria_path="frozen.json",
            scene_criteria_sha256=criteria.criteria_sha256,
            criteria_sha256=criteria.criteria_sha256,
            sketch_id="S1",
            run_path="generation",
            code_path=shader.name,
            preview_path=preview.name,
            code_sha256=hashlib.sha256(shader.read_bytes()).hexdigest(),
            preview_sha256=hashlib.sha256(preview.read_bytes()).hexdigest(),
            review_path=review.directory.name,
            review_sha256=review.content_sha256,
            verdict=review.report.verdict,
            time=0.0,
            scope="scene",
        )
        return state.model_copy(
            update={
                "phase": "gate_b",
                "current_candidate": candidate,
                "candidates": (candidate,),
                "frozen_criteria_path": "frozen.json",
                "frozen_criteria_sha256": criteria.criteria_sha256,
            }
        )

    def test_formal_bundles_verified_current_frame(self) -> None:
        unit, directory, state = self._unit()
        state = self._formal_review(directory, state)
        (directory / "workflow.json").write_text(state.model_dump_json())
        self.assertEqual(self._run([{"id": "private-source", "unit": unit.name}], smoke=False), 0)
        public = json.loads((self.output / "review.json").read_text())
        audit = json.loads(self.audit_path.read_text())["attempts"][0]
        self.assertEqual(public["mode"], "formal")
        self.assertEqual(audit["eligibility"], "eligible")
        self.assertEqual(audit["review_sha256"], state.current_candidate.review_sha256)
        self.assertEqual(audit["workflow_phase"], "gate_b")

    def test_formal_rejects_changed_code_after_its_review(self) -> None:
        unit, directory, state = self._unit()
        state = self._formal_review(directory, state)
        (directory / "workflow.json").write_text(state.model_dump_json())
        (directory / "candidate.glsl").write_text("changed after review")
        self.assertEqual(self._run([{"id": "private-source", "unit": unit.name}], smoke=False), 2)
        self.assertFalse(self.output.exists())
        audit = json.loads(self.audit_path.read_text())["attempts"][0]
        self.assertIn("源码身份", audit["evidence_error"])

    def test_gate_a_hold_is_partial_not_a_visual_failure(self) -> None:
        unit, directory, state = self._unit()
        (directory / "workflow.json").write_text(state.model_dump_json())
        (unit / "experimental-hold.json").write_text(json.dumps({"reason": "待选方案"}))
        self.assertEqual(self._run([{"id": "private-source", "unit": unit.name}], smoke=False), 2)
        self.assertFalse(self.output.exists())
        audit = json.loads(self.audit_path.read_text())["attempts"][0]
        self.assertEqual(audit["eligibility"], "partial")
        self.assertEqual(audit["reason"], "待选方案")

    def test_formal_rejects_direct_png_manifest(self) -> None:
        with self.assertRaises(SystemExit) as result:
            self._run([{"id": "manual", "status": "completed", "png": self.reference.name}], smoke=False)
        self.assertEqual(result.exception.code, 2)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.audit_path.exists())

    def test_formal_rejects_bound_input_at_different_time(self) -> None:
        unit, directory, state = self._unit()
        binding_path = unit / "input.json"
        binding = json.loads(binding_path.read_text())
        binding["limits"]["time"] = 1.5
        binding_path.write_text(json.dumps(binding))
        (directory / "workflow.json").write_text(state.model_dump_json())
        self.assertEqual(self._run([{"id": "private-source", "unit": unit.name}], smoke=False), 2)
        self.assertFalse(self.output.exists())
        audit = json.loads(self.audit_path.read_text())["attempts"][0]
        self.assertIn("时刻", audit["evidence_error"])

    def _diagnosis_failed(self, directory: Path, state: WorkflowState, *, matching_review: bool) -> WorkflowState:
        candidate = state.current_candidate
        self.assertIsNotNone(candidate)
        error = "归因阶段曾失败"
        trace = {
            "event": "stage_error",
            "stage": "diagnosis",
            "candidate": candidate.id,
            "review": candidate.review_path if matching_review else "another-review",
            "error": error,
            "revision": 9,
        }
        (directory / "workflow-trace.jsonl").write_text(json.dumps(trace) + "\n")
        return state.model_copy(update={"revision": 10, "reason": f"diagnosis: {error}"})

    def test_trace_confirmed_downstream_failure_keeps_formally_reviewed_candidate(self) -> None:
        unit, directory, state = self._unit()
        state = self._diagnosis_failed(directory, self._formal_review(directory, state), matching_review=True)
        (directory / "workflow.json").write_text(state.model_dump_json())
        self.assertEqual(self._run([{"id": "private-source", "unit": unit.name}], smoke=False), 0)
        self.assertNotIn("diagnosis", (self.output / "review.json").read_text())
        audit = json.loads(self.audit_path.read_text())["attempts"][0]
        self.assertEqual(audit["eligibility"], "eligible")
        self.assertEqual(audit["downstream_failure"], {"stage": "diagnosis", "reason": state.reason})

    def test_failure_linked_to_another_review_cannot_bypass_gate(self) -> None:
        unit, directory, state = self._unit()
        state = self._diagnosis_failed(directory, self._formal_review(directory, state), matching_review=False)
        (directory / "workflow.json").write_text(state.model_dump_json())
        self.assertEqual(self._run([{"id": "private-source", "unit": unit.name}], smoke=False), 2)
        self.assertFalse(self.output.exists())
        audit = json.loads(self.audit_path.read_text())["attempts"][0]
        self.assertEqual(audit["eligibility"], "failed")
        self.assertEqual(audit["reason"], state.reason)
