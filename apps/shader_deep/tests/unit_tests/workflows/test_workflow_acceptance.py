"""覆盖门禁 B 的裁定、正式证据和旧工作流读写契约."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from langsmith import tracing_context
from PIL import Image

from shader_deep.cli.workflow import _panel
from shader_deep.domain.review_items import CheckAnswer, CheckFinding, summarize_checks
from shader_deep.domain.scene_planning import RiskProbe
from shader_deep.domain.visual_review import PixelRegion, ReviewSource
from shader_deep.imaging.review_evidence import WorkflowEvidence
from shader_deep.infrastructure.storage.review_package import (
    capture_workflow_review_source,
    freeze_workflow_review,
    read_review_package,
    write_review_package,
)
from shader_deep.studio import graph
from shader_deep.web.jobs import ArchivedProcess, Job, Submission
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
from tests.unit_tests.fixtures._review_fixture import review_request
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.workflows import test_optimization_workflow as fixture

if TYPE_CHECKING:
    from shader_deep.domain.visual_review import BoundReviewCriteria
    from shader_deep.infrastructure.storage.review_package import ReviewPackage


def _criteria(**overrides: str) -> BoundReviewCriteria:
    request = review_request()
    dimensions = tuple(row.model_copy(update={"source_refs": ("F1",)}) if row.required_checks else row for row in request.dimensions)
    return freeze_workflow_review(request.model_copy(update={"protocol": "visual_review_v2", "dimensions": dimensions, **overrides}))


class WorkflowAcceptanceTests(TestCase):
    def setUp(self) -> None:
        self.studio = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.studio / "workflows" / "run-acceptance"
        self.root.mkdir(parents=True)
        self.reference = self.root / "reference.png"
        self.preview = self.root / "candidate.png"
        for path, color in ((self.reference, "black"), (self.preview, (1, 0, 0))):
            with Image.new("RGB", (8, 8), color) as image:
                image.save(path)
        self.shader = self.root / "shader.glsl"
        self.shader.write_text("void mainImage(out vec4 c, in vec2 p) {c = vec4(0.0);}", encoding="utf-8")
        bound = _criteria()
        review = self._publish_minor_review(bound)
        self.candidate = WorkflowCandidate(
            id="candidate-a",
            native_id="native-a",
            task_id="task-a",
            planning_path="planning",
            observation_path="observations",
            scene_criteria_path="criteria.json",
            scene_criteria_sha256=bound.criteria_sha256,
            sketch_id="S1",
            run_path="generation",
            code_path=self.shader.name,
            preview_path=self.preview.name,
            code_sha256=hashlib.sha256(self.shader.read_bytes()).hexdigest(),
            preview_sha256=hashlib.sha256(self.preview.read_bytes()).hexdigest(),
            scope="scene",
            verdict=review.report.verdict,
            criteria_sha256=bound.criteria_sha256,
            review_path="formal-review",
            review_sha256=review.content_sha256,
            minor_issue_count=1,
            time=0.0,
        )

    def _publish_minor_review(self, bound: BoundReviewCriteria) -> ReviewPackage:
        source = capture_workflow_review_source(
            self.reference, self.preview, self.root / "review-input", bound, WorkflowEvidence(), source=ReviewSource(candidate_id="candidate-a")
        )
        finding = CheckFinding(
            region="左侧圆弧", reference_observation="贴合圆边", rendered_observation="略离圆边", severity="minor", impact="轮廓仍清楚"
        )
        answers = (CheckAnswer(check_id=source.criteria.checks[0].check_id, rationale="比较了两侧圆弧", findings=(finding,)),)
        submission = summarize_checks(source.criteria, source.coverage, answers, summary="圆弧略有偏差")
        return read_review_package(write_review_package(self.root / "formal-review", source, submission, check_answers=answers))

    def _save_workflow(self, candidate: WorkflowCandidate | None, *, strict_adoption: bool = False) -> WorkflowState:
        state = WorkflowState(
            directory=str(self.root),
            phase="gate_b",
            revision=7,
            request="复刻圆弧",
            reference_sha256=hashlib.sha256(self.reference.read_bytes()).hexdigest(),
            width=8,
            height=8,
            strict_adoption=strict_adoption,
            remaining_model_calls=4,
            observation_path=self.candidate.observation_path,
            planning_path=self.candidate.planning_path,
            sketch_id=self.candidate.sketch_id,
            frozen_criteria_path=self.candidate.scene_criteria_path,
            frozen_criteria_sha256=self.candidate.scene_criteria_sha256,
            current_candidate=candidate,
            candidates=(candidate,) if candidate is not None else (),
            pending_probe=candidate.probe if candidate is not None else None,
        )
        return save_fixture(state)

    def test_minor_difference_remains_in_the_formal_report_after_acceptance_without_reason(self) -> None:
        state = self._save_workflow(self.candidate)
        panel = _panel(state)
        self.assertEqual(panel["gate_b_status"], "acceptance")
        self.assertEqual(panel["acceptance"], {"candidate_id": self.candidate.id, "effect": "deliver_scene", "reason_required": False})
        assessment = panel["visual_assessment"]
        self.assertEqual(assessment["status"], "differences_observed")
        self.assertEqual([item["severity"] for item in assessment["differences"]], ["minor"])
        review_path = self.root / "formal-review" / "review.json"
        evidence = review_path.read_bytes()
        completed = advance_workflow(self.root, approved(state, GateBDecision(action="accept", expected_revision=state.revision)))
        self.assertEqual(completed.phase, "completed")
        self.assertEqual(review_path.read_bytes(), evidence)
        record = json.loads((self.root / "delivery" / "acceptance.json").read_bytes())
        self.assertEqual(record["review_sha256"], self.candidate.review_sha256)
        self.assertIsNone(record["reason"])

    def test_strict_minor_acceptance_uses_formal_evidence_and_preserves_it(self) -> None:
        candidate = self.candidate.model_copy(update={"minor_issue_count": 0})
        state = self._save_workflow(candidate, strict_adoption=True)
        evidence = self.root / "formal-review" / "review.json"
        original = evidence.read_bytes()
        self.assertTrue(_panel(state)["acceptance"]["reason_required"])
        with self.assertRaisesRegex(ValueError, "必须填写人工采用理由"):
            advance_workflow(self.root, approved(state, GateBDecision(action="accept", expected_revision=state.revision)))
        self.assertFalse((self.root / "delivery").exists())
        accepted = advance_workflow(
            self.root, approved(state, GateBDecision(action="accept", expected_revision=state.revision, reason="已复核轻微圆弧偏差"))
        )
        self.assertEqual(accepted.phase, "completed")
        self.assertEqual(evidence.read_bytes(), original)
        record = json.loads((self.root / "delivery" / "acceptance.json").read_bytes())
        self.assertEqual(record["reason"], "已复核轻微圆弧偏差")
        self.assertEqual(record["review_sha256"], candidate.review_sha256)

    def test_strict_reason_cannot_substitute_for_a_verified_formal_report(self) -> None:
        state = self._save_workflow(self.candidate, strict_adoption=True)
        (self.root / "formal-review" / "review.json").write_text("{}", encoding="utf-8")
        panel = _panel(state)
        self.assertNotIn("acceptance", panel)
        self.assertEqual(panel["gate_b_status"], "needs_decision")
        with self.assertRaises(ValueError):
            advance_workflow(self.root, approved(state, GateBDecision(action="accept", expected_revision=state.revision, reason="已人工确认")))
        self.assertFalse((self.root / "delivery").exists())

    def test_workbench_and_benchmark_refresh_gate_b_when_only_evidence_changes(self) -> None:
        output = self.root.parent.rename(self.studio / "output")
        self.root = output / self.root.name
        self.reference = self.root / self.reference.name
        self._save_workflow(self.candidate, strict_adoption=True)
        job = Job("web-tests", self.studio, Submission(mode="workflow", prompt="复刻圆弧"), ArchivedProcess(0))
        snapshot = self.root / "workflow.json"
        original = snapshot.read_bytes()
        manifest = self.root / "formal-review" / "manifest.json"
        workflow = job.snapshot()["workflow"]
        self.assertEqual(workflow["gate_b_status"], "acceptance")
        self.assertIn("archive", workflow["allowed_actions"])
        with patch.object(Path, "rglob", side_effect=AssertionError("stable file lists need not be rebuilt")):
            hidden = manifest.rename(manifest.with_suffix(".hidden"))
            workflow = job.snapshot()["workflow"]
            self.assertEqual(workflow["gate_b_status"], "needs_decision")
            self.assertEqual(job.status_details()[1]["gate_b_status"], workflow["gate_b_status"])
            self.assertNotIn("accept", workflow["allowed_actions"])
            self.assertNotIn("acceptance", workflow)

            hidden.rename(manifest)
            workflow = job.snapshot()["workflow"]
            self.assertEqual(workflow["gate_b_status"], "acceptance")
            self.assertEqual(job.status_details()[1]["gate_b_status"], workflow["gate_b_status"])
            (self.root / "delivery").mkdir()
            self.assertEqual(job.snapshot()["workflow"]["allowed_actions"], ["accept"])
        self.assertEqual(snapshot.read_bytes(), original)

    def test_no_candidate_and_missing_review_conclusion_cannot_be_accepted(self) -> None:
        for candidate, error in (
            (None, "No rendered candidate"),
            (self.candidate.model_copy(update={"verdict": None}), "requires a formal review"),
            (self.candidate.model_copy(update={"review_path": None}), "has no identified formal review"),
            (self.candidate.model_copy(update={"review_sha256": None}), "has no identified formal review"),
        ):
            with self.subTest(candidate=candidate):
                state = self._save_workflow(candidate)
                panel = _panel(state)
                self.assertNotIn("acceptance", panel)
                self.assertEqual(panel["visual_assessment"]["status"], "unknown")
                with self.assertRaisesRegex(ValueError, error):
                    advance_workflow(self.root, approved(state, GateBDecision(action="accept", reason="人工确认")))
                self.assertFalse((self.root / "delivery").exists())

    def test_gate_b_status_describes_the_current_available_step(self) -> None:
        empty = _panel(self._save_workflow(None))
        self.assertEqual(empty["gate_b_status"], "no_candidate")
        self.assertEqual(empty["allowed_actions"], ["archive", "reroute"])
        unreviewed = self.candidate.model_copy(update={"review_path": None, "verdict": None})
        self.assertEqual(_panel(self._save_workflow(unreviewed))["gate_b_status"], "review")

    def test_scene_regression_requires_an_explicit_reason_and_studio_output_stays_a_workflow_state(self) -> None:
        state = self._save_workflow(self.candidate.model_copy(update={"regressions": ("shape-check",)}))
        self.assertEqual(_panel(state)["acceptance"], {"candidate_id": self.candidate.id, "effect": "deliver_scene", "reason_required": True})
        command = {
            "operation": {
                "action": "advance",
                "run_id": self.root.name,
                "decision": {"action": "accept", "expected_revision": state.revision, "run_id": self.root.name, "candidate_id": self.candidate.id},
            }
        }
        with patch("shader_deep.studio._ROOT", self.studio), tracing_context(enabled=False):
            with self.assertRaisesRegex(ValueError, "written reason"):
                graph.invoke(command)
            command["operation"]["decision"]["reason"] = "接受此处回归"
            result = graph.invoke(command)
        self.assertEqual(WorkflowState.model_validate(result["workflow"]), read_workflow(self.root))
        self.assertEqual(result["workflow"]["reason"], "接受此处回归")

    def test_failed_or_regressed_local_probe_cannot_be_promoted_with_a_reason(self) -> None:
        # 用真实试画的局部评审与规划绑定, 避免用整图报告冒充局部晋升依据.
        workflow = fixture.OptimizationWorkflowTests()
        self.addCleanup(workflow.doCleanups)
        workflow.setUp()
        ready = workflow.generate_one()
        root = Path(ready.directory)
        choice = GateBDecision(
            action="reroute",
            reason="复核局部色场",
            route="code_structure",
            target_region=PixelRegion(left=0, top=0, right=8, bottom=8),
            probe_override=RiskProbe(target_ids=("F8",), reason="检验渐变", context_mode="isolated_solid"),
        )
        probed = advance_workflow(root, approved(ready, choice))
        local = probed.current_candidate
        self.assertEqual(_panel(probed)["acceptance"]["effect"], "promote_probe")
        for updates in ({"verdict": "inconclusive"}, {"regressions": ("shape-check",)}, {"review_sha256": None}):
            with self.subTest(updates=updates):
                changed = local.model_copy(update=updates)
                candidates = tuple(changed if row.id == local.id else row for row in probed.candidates)
                state = save_fixture(probed.model_copy(update={"current_candidate": changed, "candidates": candidates}))
                self.assertNotIn("acceptance", _panel(state))
                with self.assertRaisesRegex(ValueError, "Only a passing, reviewed local candidate can be promoted"):
                    advance_workflow(root, approved(state, GateBDecision(action="accept", reason="人工确认")))
                self.assertFalse(read_workflow(root).verified_probes)
