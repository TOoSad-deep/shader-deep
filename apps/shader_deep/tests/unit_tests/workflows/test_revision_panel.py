"""核对修订起点和待评稿在三个门禁入口中的身份与证据."""

from __future__ import annotations

import json
from unittest import TestCase
from unittest.mock import patch

from langsmith import tracing_context

from shader_deep.cli.workflow import _panel
from shader_deep.domain.review_items import CheckAnswer, summarize_checks
from shader_deep.domain.visual_review import ReviewSource
from shader_deep.domain.visual_revision import RevisionPolicy
from shader_deep.imaging.review_evidence import WorkflowEvidence
from shader_deep.imaging.visual_revision import verify_revision
from shader_deep.infrastructure.storage.review_package import capture_workflow_review_source, read_review_package, write_review_package
from shader_deep.studio import graph
from shader_deep.web.jobs import ArchivedProcess, Job, Submission
from shader_deep.workflows.optimization_workflow.contracts import RevisionOperation, WorkflowCandidate, WorkflowState
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.workflows import test_workflow_acceptance as fixture


class RevisionPanelTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.WorkflowAcceptanceTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root
        self.baseline = self.fixture.candidate
        self.proposal = self.baseline.model_copy(
            update={"id": "candidate-c", "native_id": "native-c", "review_path": None, "review_sha256": None, "verdict": None}
        )
        self.state = self.fixture._save_workflow(self.baseline, strict_adoption=True).model_copy(
            update={
                "revision_mode": "observe",
                "revision_baseline_id": self.baseline.id,
                "revision_candidate_id": self.proposal.id,
                "revision_status": "pending",
                "pending_review_candidate_id": self.proposal.id,
                "revision_operation": RevisionOperation(id="1" * 64, route="code_structure", started_revision=4),
                "candidates": (self.baseline, self.proposal),
            }
        )
        self.state = save_fixture(self.state)

    def test_pending_review_projects_only_c_for_retry_and_only_b_for_keep_in_all_surfaces(self) -> None:
        panel = _panel(self.state)
        self.assertEqual(panel["allowed_actions"], ["archive", "keep_baseline", "retry_review"])
        self.assertEqual(panel["retry_review_candidate_id"], self.proposal.id)
        self.assertEqual(panel["assessed_candidate_id"], self.baseline.id)
        self.assertIsNone(panel["revision_pair"]["candidate"]["review_path"])
        self.assertNotIn("acceptance", panel)
        operation = {"action": "inspect", "run_id": self.root.name}
        with patch("shader_deep.studio._ROOT", self.fixture.studio), tracing_context(enabled=False):
            result = graph.invoke({"operation": operation})
        output = self.root.parent.rename(self.fixture.studio / "output")
        state = self.state.model_copy(update={"directory": str(output / self.root.name)})
        state = save_fixture(state)
        job = Job("web-tests", self.fixture.studio, Submission(mode="workflow", prompt=state.request), ArchivedProcess(0))
        for view in (result["gate"], job.snapshot()["workflow"]):
            for key in ("allowed_actions", "gate_b_status", "retry_review_candidate_id", "revision_pair"):
                self.assertEqual(view[key], panel[key])

    def test_studio_keep_restores_b_without_charging_for_a_review_or_marking_a_rollback(self) -> None:
        decision = {
            "action": "keep_baseline",
            "run_id": self.root.name,
            "candidate_id": self.baseline.id,
            "pending_review_candidate_id": self.proposal.id,
            "expected_revision": self.state.revision,
            "reason": "新稿的边缘不够清晰",
        }
        with patch("shader_deep.studio._ROOT", self.fixture.studio), tracing_context(enabled=False):
            result = graph.invoke({"operation": {"action": "advance", "run_id": self.root.name, "decision": decision}})
        saved = WorkflowState.model_validate(result["workflow"])
        self.assertEqual(saved.current_candidate, self.baseline)
        self.assertEqual(saved.revision_status, "kept")
        self.assertIsNone(saved.pending_review_candidate_id)
        self.assertIsNone(saved.manual_best_candidate_id)
        self.assertEqual(saved.remaining_model_calls, self.state.remaining_model_calls)
        self.assertEqual(result["gate"]["acceptance"]["candidate_id"], self.baseline.id)
        self.assertNotIn("retry_review", result["gate"]["allowed_actions"])

    def _reviewed(self) -> WorkflowCandidate:
        source = capture_workflow_review_source(
            self.fixture.reference,
            self.fixture.preview,
            self.root / "new-input",
            fixture._criteria(),
            WorkflowEvidence(),
            source=ReviewSource(candidate_id=self.proposal.id),
        )
        answers = (CheckAnswer(check_id=source.criteria.checks[0].check_id, rationale="圆弧轮廓吻合"),)
        submission = summarize_checks(source.criteria, source.coverage, answers, summary="符合要求")
        report = read_review_package(write_review_package(self.root / "new-report", source, submission, check_answers=answers))
        return self.proposal.model_copy(
            update={
                "verdict": report.report.verdict,
                "review_sha256": report.content_sha256,
                "review_path": "new-report",
                "visual_decision": {
                    "baseline_id": self.baseline.id,
                    "candidate_id": self.proposal.id,
                    "baseline_review_sha256": self.baseline.review_sha256,
                    "candidate_review_sha256": report.content_sha256,
                    "recommendation": "candidate",
                    "reason": "圆弧轮廓更准确",
                },
            }
        )

    def test_zero_budget_can_adopt_each_verified_version_with_its_own_reason_requirement(self) -> None:
        candidate = self._reviewed()
        state = self.state.model_copy(
            update={
                "remaining_model_calls": 0,
                "revision_status": "reviewed",
                "pending_review_candidate_id": None,
                "current_candidate": candidate,
                "candidates": (self.baseline, candidate),
            }
        )
        panel = _panel(state)
        self.assertEqual(panel["allowed_actions"], ["accept", "archive"])
        self.assertEqual(
            {item["candidate_id"]: item["reason_required"] for item in panel["acceptances"]}, {candidate.id: False, self.baseline.id: True}
        )
        self.assertEqual(panel["revision_pair"]["visual_decision"], candidate.visual_decision)
        self.assertEqual([member["status"] for member in panel["member_assessments"].values()], ["match"])
        other = candidate.model_copy(update={"review_sha256": "1" * 64})
        replaced = state.model_copy(update={"current_candidate": other, "candidates": (self.baseline, other)})
        self.assertIsNone(_panel(replaced)["revision_pair"]["visual_decision"])
        (self.root / "new-report" / "manifest.json").rename(self.root / "unavailable.json")
        self.assertEqual([item["candidate_id"] for item in _panel(state)["acceptances"]], [self.baseline.id])

    def test_wrong_snapshot_cannot_supply_a_change_receipt_for_the_current_pair(self) -> None:
        run = self.root / self.proposal.run_path
        run.mkdir()
        preview, reference = self.fixture.preview.read_bytes(), self.fixture.reference.read_bytes()
        policy = RevisionPolicy(
            baseline_id=self.baseline.id,
            native_id=self.baseline.native_id,
            editable=True,
            width=self.state.width,
            height=self.state.height,
            time=self.baseline.time,
            code_sha256=self.baseline.code_sha256,
            preview_sha256=self.baseline.preview_sha256,
            observation_sha256="1" * 64,
            planning_sha256="2" * 64,
            sketch_id=self.baseline.sketch_id,
        )
        state = self.state.model_copy(update={"revision_policy": policy})
        pixels = verify_revision(reference=reference, baseline=preview, parent=reference, candidate=preview, policy=policy, lock_images={})
        receipt = {
            **pixels.model_dump(mode="json"),
            "baseline_id": self.baseline.id,
            "parent_id": "native-b",
            "candidate_id": self.proposal.native_id,
            "code_sha256": self.proposal.code_sha256,
            "preview_sha256": self.proposal.preview_sha256,
            "render_record_sha256": self.proposal.render_record_sha256,
        }
        for field in (None, "baseline_id", "candidate_id", "code_sha256", "preview_sha256", "render_record_sha256", "digests"):
            with self.subTest(field=field):
                row = {**receipt, field: "other"} if field else receipt
                (run / "run.json").write_text(json.dumps({"revision_evidence": {self.proposal.native_id: row}}), encoding="utf-8")
                # 即使全部身份字段一致, 旧回执也没有来源处的独立摘要.
                self.assertIsNone(_panel(state)["revision_pair"]["evidence"])
