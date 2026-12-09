"""用正式报告验证门禁视觉证据及网页读取边界."""

from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.review_items import CheckAnswer, CheckFinding, summarize_checks
from shader_deep.domain.visual_review import PixelRegion, RequiredRegion, ReviewCoverage, ReviewIssue, ReviewSample, ReviewSource
from shader_deep.imaging.review_evidence import WorkflowEvidence
from shader_deep.infrastructure.storage.review_package import (
    capture_review_source,
    capture_workflow_review_source,
    freeze_workflow_review,
    read_review_package,
    write_review_package,
)
from shader_deep.web.jobs import ArchivedProcess, Job, Submission
from shader_deep.web.server import Handler
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
from tests.unit_tests.fixtures._review_fixture import matched_review, review_request

if TYPE_CHECKING:
    from shader_deep.infrastructure.storage.review_package import ReviewPackage


class ReviewAssessmentTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.job_root = self.root / "job"
        self.directory = self.job_root / "output" / "run-test"
        self.directory.mkdir(parents=True)
        self.png = self.directory / "reference.png"
        self.preview = self.directory / "candidate.png"
        with Image.new("RGB", (8, 8), "black") as image:
            image.save(self.png)
            image.save(self.preview)

    def _publish(
        self,
        *,
        v2: bool = True,
        minor: bool = False,
        coverage_gap: bool = False,
        model_gap: bool = False,
        ambiguous_v1: bool = False,
        source_run: str | None = "generation",
    ) -> ReviewPackage:
        origin = ReviewSource(candidate_id="candidate-a", run_id=source_run)
        request = review_request().model_copy(update={"source": origin})
        window = PixelRegion(left=0, top=0, right=8, bottom=8)
        if ambiguous_v1:
            dimensions = tuple(
                row.model_copy(update={"required_checks": ("轮廓", "开口")}) if row.id == "shape" else row for row in request.dimensions
            )
            request = request.model_copy(update={"dimensions": dimensions})
        if coverage_gap:
            outside = PixelRegion(left=8, top=0, right=16, bottom=8)
            coverage = ReviewCoverage(
                reference_window=window,
                rendered_window=window,
                required_regions=(RequiredRegion(dimension="shape", check="符合参考表现", region=outside),),
            )
            request = request.model_copy(update={"coverage": coverage})
        if not v2:
            source = capture_review_source(self.png, self.preview, self.directory / "review-run", request)
            submission = matched_review(source.criteria)
            if minor:
                issue = ReviewIssue(
                    id="gap",
                    dimension="shape",
                    severity="minor",
                    check=next(row.required_checks[0] for row in source.criteria.request.dimensions if row.id == "shape"),
                    region="边缘",
                    reference_observation="平滑",
                    rendered_observation="有锯齿",
                    impact="轮廓仍可辨认",
                )
                dimensions = tuple(
                    row.model_copy(update={"status": "minor_gap", "issue_ids": (issue.id,)}) if row.id == issue.dimension else row
                    for row in submission.dimensions
                )
                submission = submission.model_copy(update={"dimensions": dimensions, "issues": (issue,)})
            answers = None
        else:
            dimensions = tuple(row.model_copy(update={"source_refs": ("F1",)}) if row.required_checks else row for row in request.dimensions)
            samples = (ReviewSample(label="边缘采样", reference_region=window, rendered_region=window),)
            frozen = freeze_workflow_review(request.model_copy(update={"dimensions": dimensions, "samples": samples}))
            source = capture_workflow_review_source(self.png, self.preview, self.directory / "review-run", frozen, WorkflowEvidence(), source=origin)
            findings = (
                (CheckFinding(severity="minor", region="边缘", reference_observation="平滑", rendered_observation="有锯齿", impact="轮廓仍可辨认"),)
                if minor
                else ()
            )
            answers = (
                ()
                if coverage_gap
                else (
                    CheckAnswer(
                        check_id=source.criteria.checks[0].check_id,
                        rationale="核对边缘",
                        findings=findings,
                        unassessed_reason="缺少可比帧" if model_gap else None,
                    ),
                )
            )
            submission = summarize_checks(source.criteria, source.coverage, answers, summary="按本轮固定范围核对")
        directory = write_review_package(self.directory / "report", source, submission, check_answers=answers)
        return read_review_package(directory)

    def test_v2_minor_difference_is_visible_even_when_verdict_has_no_major_issue(self) -> None:
        package = self._publish(minor=True)
        summary = package.assessment_summary
        self.assertEqual(package.report.verdict, "no_major_issue_observed")
        self.assertEqual(summary.status, "differences_observed")
        self.assertEqual([(issue.check, issue.severity) for issue in summary.differences], [("符合参考表现", "minor")])
        self.assertFalse(summary.unassessed or summary.unknown_checks)
        self.assertNotIn("assessment_summary", package.report.model_dump(mode="json"))

    def test_v2_can_keep_both_difference_and_model_unassessed_reason(self) -> None:
        summary = self._publish(minor=True, model_gap=True).assessment_summary
        self.assertEqual(summary.status, "differences_observed")
        self.assertEqual([gap.reason for gap in summary.unassessed], ["缺少可比帧"])
        self.assertEqual([issue.check for issue in summary.differences], [summary.unassessed[0].subject])

    def test_v2_program_coverage_can_prove_unassessed_without_model_answers(self) -> None:
        package = self._publish(coverage_gap=True)
        self.assertEqual(package.report.check_answers, ())
        self.assertEqual(package.assessment_summary.status, "unassessed")
        self.assertEqual([gap.subject for gap in package.assessment_summary.unassessed], ["符合参考表现"])
        self.assertFalse(package.assessment_summary.unknown_checks)

    def test_v2_complete_answers_support_matching_the_bound_checks(self) -> None:
        self.assertEqual(self._publish().assessment_summary.status, "all_checks_match")

    def test_v1_retains_an_unambiguous_dimension_match(self) -> None:
        package = self._publish(v2=False)
        self.assertIsNone(package.report.check_answers)
        self.assertEqual(package.assessment_summary.status, "all_checks_match")

    def test_v1_dimension_match_does_not_prove_each_of_multiple_required_checks(self) -> None:
        package = self._publish(v2=False, ambiguous_v1=True)
        self.assertEqual(package.report.verdict, "no_major_issue_observed")
        self.assertEqual(package.assessment_summary.status, "unknown")
        self.assertEqual([row.check for row in package.assessment_summary.unknown_checks], ["轮廓", "开口"])

    def test_v1_keeps_a_named_difference_and_an_undiagnosed_check(self) -> None:
        summary = self._publish(v2=False, ambiguous_v1=True, minor=True).assessment_summary
        self.assertEqual(summary.status, "differences_observed")
        self.assertEqual([issue.check for issue in summary.differences], ["轮廓"])
        self.assertEqual([row.check for row in summary.unknown_checks], ["开口"])

    def _state(self, package: ReviewPackage) -> WorkflowState:
        digest = hashlib.sha256(self.png.read_bytes()).hexdigest()
        criteria_digest = (package.source.workflow_criteria or package.report.criteria).criteria_sha256
        candidate = WorkflowCandidate(
            id="candidate-a",
            native_id="native-a",
            task_id="task-a",
            planning_path="plan",
            observation_path="observation",
            scene_criteria_path="criteria.json",
            scene_criteria_sha256=criteria_digest,
            sketch_id="S1",
            run_path="generation",
            code_path="shader.glsl",
            preview_path="candidate.png",
            code_sha256=digest,
            preview_sha256=digest,
            review_path="report",
            scope="scene",
            verdict=package.report.verdict,
            criteria_sha256=criteria_digest,
            review_sha256=package.content_sha256,
            time=0.0,
        )
        return WorkflowState(
            directory=str(self.directory),
            phase="gate_b",
            request="核对证据",
            reference_sha256=digest,
            width=8,
            height=8,
            time=0.0,
            remaining_model_calls=2,
            current_candidate=candidate,
            candidates=(candidate,),
        )

    def _get(self, state: WorkflowState, candidate_id: str) -> dict[str, object]:
        (self.directory / "workflow.json").write_text(state.model_dump_json(), encoding="utf-8")
        job = Job("job", self.job_root, Submission(mode="workflow", prompt="核对证据"), ArchivedProcess(0))
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(jobs=SimpleNamespace(items={"job": job}))
        with patch.object(handler, "_json") as respond:
            handler._get(f"/api/jobs/job/candidates/{candidate_id}/assessment")
        status, body = respond.call_args.args
        self.assertEqual(status, 200)
        return body

    def test_web_queries_the_registered_candidates_pinned_report(self) -> None:
        package = self._publish(v2=False, source_run=None)
        state = self._state(package)
        self.assertEqual(self._get(state, "candidate-a"), {**package.assessment_summary.model_dump(mode="json"), "samples": []})
        with patch("shader_deep.workflows.optimization_workflow.candidates.read_review_package") as read:
            self.assertEqual(self._get(state, "candidate-elsewhere")["status"], "unknown")
        read.assert_not_called()

    def test_web_downgrades_to_unknown_after_the_shown_reference_or_preview_changes(self) -> None:
        package = self._publish()
        state = self._state(package)
        for path in (self.png, self.preview):
            with self.subTest(path=path):
                self.assertEqual(self._get(state, "candidate-a")["status"], "all_checks_match")
                original = path.read_bytes()
                with Image.new("RGB", (8, 8), "purple") as image:
                    image.save(path)
                unknown = self._get(state, "candidate-a")
                self.assertEqual((unknown["status"], unknown["samples"]), ("unknown", []))
                path.write_bytes(original)

    def test_web_keeps_the_v2_evidence_bound_to_source_run_and_criteria(self) -> None:
        package = self._publish(minor=True)
        state = self._state(package)
        self.assertEqual(
            self._get(state, "candidate-a"),
            {
                **package.assessment_summary.model_dump(mode="json"),
                "samples": [row.model_dump(mode="json") for row in package.report.evidence.samples],
            },
        )
        for changes in (
            {"review_sha256": "f" * 64},
            {"criteria_sha256": "f" * 64},
            {"id": "candidate-b"},
            {"run_path": "other-generation"},
        ):
            with self.subTest(changes=changes):
                changed = state.candidates[0].model_copy(update=changes)
                self.assertEqual(self._get(state.model_copy(update={"candidates": (changed,)}), changed.id)["status"], "unknown")

    def test_web_never_reads_assessment_from_a_report_in_another_job(self) -> None:
        package = self._publish()
        state = self._state(package)
        elsewhere = self.root / "other-job"
        package.directory.rename(elsewhere)
        package.directory.symlink_to(elsewhere, target_is_directory=True)
        with patch("shader_deep.workflows.optimization_workflow.candidates.read_review_package") as read:
            self.assertEqual(self._get(state, "candidate-a")["status"], "unknown")
        read.assert_not_called()
