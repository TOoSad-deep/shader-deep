"""核对同帧修订结算的证据下限、失败计次及会话停因."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from shader_deep.agents.generation.contracts import GenerationOutcome
from shader_deep.domain.blackboard import new_blackboard
from shader_deep.domain.visual_review import EvidenceGap, PixelRegion
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.history import diagnosis_history
from shader_deep.workflows.optimization_workflow.observe import read_comparison
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.workflows import test_visual_decision as fixture

if TYPE_CHECKING:
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.workflows.optimization_workflow import WorkflowState
    from shader_deep.workflows.review.session import ReviewSession

_GENERATE = "shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning"
_REVIEW = "shader_deep.workflows.review.entry._invoke"
_COMPARE = "shader_deep.workflows.optimization_workflow.candidates.compare_disputes"
_REVISE = GateBDecision(action="reroute", route="code_structure", reason="修复后圆")


class SettlementTests(TestCase):
    def setUp(self) -> None:
        self.case = fixture.DecisionTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def _start(self, *, mode: str = "observe", observer: str = "0", blind: bool = False) -> WorkflowState:
        config = {
            "SHADER_DEEP_VISUAL_REVISION": mode,
            "SHADER_DEEP_OBSERVE_COMPARISON": observer,
            "SHADER_DEEP_BLIND_REVIEW": "1" if blind else "0",
        }
        with patch.dict("os.environ", config):
            return self.case.workflow.generate_one(max_rounds=5)

    def _advance(self, initial: WorkflowState) -> WorkflowState:
        root = Path(initial.directory)
        decision = approved(initial, _REVISE)
        result = advance_workflow(root, decision)
        self.assertEqual(read_workflow(root).attempts, result.attempts)
        self.assertEqual(advance_workflow(root, decision).attempts, result.attempts)
        return result

    def test_missing_review_inputs_cannot_resolve_or_fail_with_or_without_observer(self) -> None:
        for mode, observer in (("observe", "0"), ("observe", "1"), ("enforce", "1")):
            for status in ("match", "major"):
                with self.subTest(mode=mode, observer=observer, status=status):
                    self.case.statuses = ("major", "minor")
                    self.case.capture_evidence = True
                    initial = self._start(mode=mode, observer=observer)
                    self.case.capture_evidence = False
                    self.case.statuses = (status, "minor")
                    result = self._advance(initial)
                    (attempt,) = result.attempts
                    (row,) = attempt.outcomes
                    self.assertEqual((row.before, row.after, row.result), ("major", status, "unknown"))
                    self.assertEqual(attempt.unresolved_keys, (row.key,))
                    if mode == "observe":
                        old, new = result.candidates
                        self.assertIsNone(new.visual_decision)
                        self.assertEqual(read_comparison(result, old, new) is not None, observer == "1")

    def test_different_defects_with_the_same_severity_do_not_add_or_erase_failure(self) -> None:
        def other_defect(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            session.record_runtime({"model_evidence": session.source.model_evidence})
            answer = fixture._answer(session.checks[0].check_id, "major")
            other = answer.findings[0].model_copy(update={"rendered_observation": "圆边弯曲"})
            session.finish(
                "独立核对", answers=(answer.model_copy(update={"findings": (other,)}), fixture._answer(session.checks[1].check_id, "minor"))
            )

        for mode in ("observe", "enforce"):
            with self.subTest(mode=mode):
                first = self._advance(self._start(mode=mode))
                self.assertEqual(first.attempts[0].outcomes[0].result, "failed")
                # 后两轮从各自起点继续调色, 避免把完全相同的重复帧当作正式修订.
                with patch(_REVIEW, side_effect=other_defect), patch(_GENERATE, side_effect=self.case.workflow.generate):
                    second = self._advance(first)
                    self.assertEqual(second.attempts[-1].outcomes[0].result, "unknown")
                    self.assertFalse(second.escalation_routes())
                    third = self._advance(second)
                self.assertEqual(third.attempts[-1].outcomes[0].result, "failed")
                self.assertEqual(set(third.escalation_routes().values()), {("code_structure", "planning_limit")})

    def test_only_the_changed_target_can_receive_progress(self) -> None:
        for mode in ("observe", "enforce"):
            with self.subTest(mode=mode):
                self.case.statuses = ("major", "major")
                initial = self._start(mode=mode)
                self.case.statuses = ("minor", "match")
                attempt = self._advance(initial).attempts[0]
                self.assertEqual(tuple(row.result for row in attempt.outcomes), ("progress", "disputed"))
                self.assertEqual(attempt.unresolved_keys, attempt.issue_keys)

    def test_complete_and_partial_windows_are_settled_independently(self) -> None:
        for mode in ("observe", "enforce"):
            with self.subTest(mode=mode):
                self.case.statuses = ("major", "major")
                initial = self._start(mode=mode)
                self.case.statuses = ("match", "match")
                with patch(_GENERATE, side_effect=self.case.workflow.generate):
                    attempt = self._advance(initial).attempts[0]
                self.assertEqual(tuple(row.result for row in attempt.outcomes), ("resolved", "unknown"))
                self.assertEqual(attempt.unresolved_keys, (attempt.issue_keys[1],))

    def test_supplement_and_equal_vote_replace_only_the_same_attempt(self) -> None:
        initial = self._start(mode="enforce", blind=True)
        gap = EvidenceGap(kind="insufficient_crop_or_sample", sample_region=PixelRegion(left=1, top=1, right=5, bottom=5))
        reports = []

        def review(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            session.record_runtime({"model_evidence": session.source.model_evidence})
            first, second = session.checks
            answer = (
                fixture._answer(first.check_id, "match")
                if reports
                else fixture._answer(first.check_id, "unknown").model_copy(update={"evidence_gap": gap})
            )
            session.finish("核对后圆", answers=(answer, fixture._answer(second.check_id, "minor")))
            reports.append(session.directory)

        (key,) = initial.candidates[0].major_issues
        vote = {"status": "completed", "items": {key: {"choice": "equal"}}}
        with patch(_REVIEW, side_effect=review), patch(_COMPARE, return_value=vote) as compare:
            result = self._advance(initial)
        self.assertEqual(len(reports), 2)
        compare.assert_called_once()
        (attempt,) = result.attempts
        (row,) = attempt.outcomes
        self.assertEqual((row.before, row.after, row.result), ("major", "match", "equal"))
        self.assertEqual(attempt.unresolved_keys, (key,))
        self.assertEqual(attempt.result_review_sha256, read_review_package(reports[1] / "report").content_sha256)
        self.assertEqual(result.candidates[1].supplemented_review_path, str((reports[0] / "report").relative_to(result.directory)))

    def test_recovery_after_report_publication_does_not_reissue_or_guess_a_result(self) -> None:
        initial = self._start()
        self.case.capture_evidence = False
        self.case.statuses = ("match", "minor")
        decision = approved(initial, _REVISE)
        root = Path(initial.directory)
        with (
            patch("shader_deep.workflows.optimization_workflow.candidates.record_publication", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            advance_workflow(root, decision)
        pending = read_workflow(root)
        self.assertFalse(pending.attempts)
        with patch(_GENERATE) as generate, patch(_REVIEW) as review:
            recovered = self._advance(initial)
        generate.assert_not_called()
        review.assert_not_called()
        self.assertEqual(recovered.remaining_model_calls, pending.remaining_model_calls)
        (attempt,) = recovered.attempts
        self.assertEqual(attempt.outcomes[0].result, "unknown")

    def test_local_limits_restore_baseline_with_remaining_workflow_budget(self) -> None:
        for reason in ("model_limit", "attempt_limit"):
            with self.subTest(reason=reason):
                initial = self._start()

                def limit(_plan: Path, *, options: GenerationOptions, stop: str = reason, **_kwargs: object) -> GenerationOutcome:
                    return GenerationOutcome(
                        state=new_blackboard(),
                        run_dir=create_run_directory(options.output_dir),
                        selected_candidate=None,
                        stop_reason=stop,
                        attempts=options.max_attempts if stop == "attempt_limit" else 0,
                        model_calls=options.max_model_calls or 1,
                    )

                with patch(_GENERATE, side_effect=limit):
                    result = self._advance(initial)
                self.assertEqual(result.current_candidate, initial.current_candidate)
                self.assertGreater(result.remaining_model_calls, 0)
                (attempt,) = result.attempts
                self.assertEqual((attempt.stop_reason, attempt.outcomes[0].result), (reason, "exhausted"))
                self.assertIsNone(attempt.candidate_id)
                self.assertIn(reason, str(diagnosis_history(result)))

    def test_last_call_error_is_technical_but_no_budget_for_review_is_exhausted(self) -> None:
        for fail, stop, outcome in ((True, "technical", "technical"), (False, "workflow_limit", "exhausted")):
            with self.subTest(fail=fail):
                initial = save_fixture(self._start().model_copy(update={"remaining_model_calls": 2}))
                with patch(_GENERATE, side_effect=RuntimeError("模型响应中断") if fail else self.case._generate):
                    result = self._advance(initial)
                self.assertEqual(result.remaining_model_calls, 0)
                self.assertEqual(result.current_candidate, initial.current_candidate)
                (attempt,) = result.attempts
                self.assertEqual((attempt.stop_reason, attempt.outcomes[0].result), (stop, outcome))

    def test_review_failure_on_last_call_is_still_technical(self) -> None:
        def interrupted(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            msg = "评审响应损坏"
            raise RuntimeError(msg)

        initial = save_fixture(self._start().model_copy(update={"remaining_model_calls": 3}))
        with patch(_REVIEW, side_effect=interrupted):
            result = self._advance(initial)
        self.assertEqual(result.remaining_model_calls, 0)
        self.assertEqual(result.current_candidate, initial.current_candidate)
        (attempt,) = result.attempts
        self.assertEqual((attempt.stop_reason, attempt.outcomes[0].result), ("technical", "technical"))
        self.assertIn("评审响应损坏", attempt.reason or "")
