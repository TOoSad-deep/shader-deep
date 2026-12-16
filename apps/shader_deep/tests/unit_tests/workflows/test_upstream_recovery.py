"""从已评整图发起跨阶段探索, 在普通与分步入口验证中断恢复及预算归属."""

from __future__ import annotations

from itertools import product
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow,
    advance_workflow_stage,
    parse_workflow_decision,
    read_workflow,
    start_workflow,
    submit_workflow_decision,
    workflow_actions,
)
from shader_deep.workflows.optimization_workflow.protection import active_locks
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options
from shader_deep.workflows.optimization_workflow.stages import _Context, _trace
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture
from tests.unit_tests.workflows.test_scope_protection import _CHOICE

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from shader_deep.workflows.optimization_workflow import WorkflowCandidate, WorkflowState

_STAGES = "shader_deep.workflows.optimization_workflow.stages"
_GENERATE = GateADecision(action="generate_scene", sketch_id="S1")
_REPLAN = GateBDecision(action="reroute", route="planning_limit", reason="测试重新规划")
_OBSERVE = GateBDecision(action="reroute", route="observation_error", reason="复查观察", disputed_ids=("F8",))


def _restore(view: WorkflowState) -> GateADecision:
    return approved(
        view,
        GateADecision(
            action="restore_protected",
            run_id=Path(view.directory).name,
            expected_revision=view.revision,
            candidate_id=view.protection_fallback_id,
            reason="放弃本次探索, 保留原稿",
        ),
    )


def _after_publication(state: WorkflowState, event: str, **details: object) -> None:
    _trace(state, event, **details)
    if event == "stage_end":
        raise KeyboardInterrupt


class UpstreamRecoveryTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def _current(self, state: WorkflowState) -> WorkflowCandidate:
        if not state.current_candidate:
            self.fail(state.reason or "缺少已评起点")
        return state.current_candidate

    def _allowed(self, state: WorkflowState) -> set[str]:
        actions = workflow_gate_options(state)["allowed_actions"]
        if not isinstance(actions, list):
            self.fail("缺少门禁动作列表")
        return {item for item in actions if isinstance(item, str)}

    def _baseline(self, *, locked: bool, last_call: bool = False) -> WorkflowState:
        calls = (9 if locked else 7) if last_call else 50
        start = start_workflow(self.fixture.reference, fixture._REQUEST, output_dir=self.fixture.root / "runs", max_model_calls=calls, max_rounds=5)
        root = Path(start.directory)
        ready = advance_workflow(root, approved(start, _GENERATE))
        if locked:
            ready = advance_workflow(root, approved(ready, _CHOICE))
        self.assertIsNotNone(self._current(ready).review_sha256)
        self.assertEqual(bool(active_locks(ready)), locked)
        if last_call:
            self.assertEqual(ready.remaining_model_calls, 1)
        return ready

    def _assert_original(self, baseline: WorkflowState, restored: WorkflowState) -> None:
        self.assertEqual(restored, read_workflow(Path(restored.directory)))
        self.assertEqual((restored.phase, restored.inflight, restored.pending_stage), ("gate_b", None, None))
        self.assertEqual(restored.current_candidate, baseline.current_candidate)
        self.assertEqual(restored.planning_path, baseline.planning_path)
        self.assertEqual(restored.observation_path, baseline.observation_path)
        self.assertEqual(restored.frozen_criteria_path, baseline.frozen_criteria_path)
        self.assertEqual(active_locks(restored), active_locks(baseline))
        self.assertIsNone(restored.protection_fallback_id)
        self.assertIn("accept", self._allowed(restored))

    def test_caught_failure_restores_both_locked_and_unlocked_baselines(self) -> None:
        for locked, stepped, choice in product((False, True), (False, True), (_REPLAN, _OBSERVE)):
            with self.subTest(locked=locked, stepped=stepped, route=choice.route):
                baseline = self._baseline(locked=locked, last_call=True)
                submit = submit_workflow_decision if stepped else advance_workflow
                stage = "planning" if choice == _REPLAN else "analysis"
                with patch(f"{_STAGES}.run_{stage}", side_effect=RuntimeError("上游未返回")) as operation:
                    result = submit(Path(baseline.directory), approved(baseline, choice))
                operation.assert_called_once()
                self._assert_original(baseline, result)
                self.assertEqual(result.remaining_model_calls, 0)
                self.assertEqual(result.round, baseline.round + 1)

    def test_restart_before_claim_after_reservation_or_publication_never_resends(self) -> None:
        for locked, stepped, choice, moment in product((False, True), (False, True), (_REPLAN, _OBSERVE), ("before", "reserved", "published")):
            with self.subTest(locked=locked, stepped=stepped, route=choice.route, moment=moment):
                baseline = self._baseline(locked=locked, last_call=True)
                stage = "planning" if choice == _REPLAN else "analysis"
                submit = submit_workflow_decision if stepped else advance_workflow
                root = Path(baseline.directory)
                original = approved(baseline, choice)
                fault = {
                    "before": patch.object(_Context, "invoke", side_effect=KeyboardInterrupt),
                    "reserved": patch(f"{_STAGES}.run_{stage}", side_effect=KeyboardInterrupt),
                    "published": patch(f"{_STAGES}._trace", side_effect=_after_publication),
                }[moment]
                with fault, self.assertRaises(KeyboardInterrupt):
                    submit(root, original)
                saved = read_workflow(root)
                self.assertEqual(saved.protection_fallback_id, self._current(baseline).id)
                self.assertEqual(saved.round, baseline.round + 1)
                self.assertEqual(saved.remaining_model_calls, int(moment == "before"))
                self.assertEqual(workflow_actions(saved), {"archive", "restore_protected"})
                self._recover_and_deliver(baseline, saved, original, stepped=stepped)

    def _recover_and_deliver(self, baseline: WorkflowState, saved: WorkflowState, original: GateBDecision, *, stepped: bool) -> None:
        root = Path(saved.directory)
        submit = submit_workflow_decision if stepped else advance_workflow
        with patch.object(_Context, "invoke", side_effect=AssertionError("重发未知请求")) as request:
            self.assertEqual(submit(root, original), saved)
            decision = _restore(saved)
            parsed = parse_workflow_decision(saved, decision.model_dump_json(exclude_unset=True))
            restored = submit(root, parsed)
            self._assert_original(baseline, restored)
            self.assertEqual(submit(root, decision), restored)
            self.assertEqual(restored.round, saved.round)
            self.assertEqual(restored.remaining_model_calls, saved.remaining_model_calls)
            self.assertEqual(restored.remaining_output_tokens, saved.remaining_output_tokens)
            self.assertEqual(restored.unconfirmed_request_details, saved.unconfirmed_request_details)
            accepted = submit(root, approved(restored, GateBDecision(action="accept", reason="核实原稿")))
            self.assertEqual(accepted.phase, "completed")
            self.assertEqual(accepted.remaining_model_calls, saved.remaining_model_calls)
            self.assertEqual((root / "delivery/preview.png").read_bytes(), (root / self._current(baseline).preview_path).read_bytes())
            request.assert_not_called()

    def test_abandon_preserves_the_unconfirmed_token_reservation(self) -> None:
        def request(*_args: object, model: BaseChatModel, **_kwargs: object) -> None:
            model.invoke("仅注入本地替身", max_tokens=73)

        baseline = self._baseline(locked=False, last_call=True)
        root = Path(baseline.directory)
        original = approved(baseline, _REPLAN)
        with (
            patch(f"{_STAGES}.run_planning", side_effect=request),
            patch.object(FakeListChatModel, "_call", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            advance_workflow(root, original, model=FakeListChatModel(responses=["不会返回"]))
        saved = read_workflow(root)
        self.assertEqual(saved.unconfirmed_requests, 1)
        self.assertEqual(saved.remaining_output_tokens, baseline.remaining_output_tokens - 73)
        self._recover_and_deliver(baseline, saved, original, stepped=False)

    def test_recovery_rejects_wrong_object_damaged_original_and_frozen_criteria(self) -> None:
        baseline = self._baseline(locked=False)
        root = Path(baseline.directory)
        with patch(f"{_STAGES}.run_planning", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            advance_workflow(root, approved(baseline, _REPLAN))
        saved = read_workflow(root)
        resume = _restore(saved)
        with self.assertRaises(ValueError):
            advance_workflow(root, resume.model_copy(update={"candidate_id": "another:C1"}))
        source = self._current(baseline)
        if not source.review_path:
            self.fail("缺少正式评审")
        for relative in (source.code_path, source.scene_criteria_path, source.review_path + "/manifest.json"):
            path = root / relative
            original = path.read_bytes()
            try:
                path.write_bytes(b"{}")
                self.assertNotIn("restore_protected", self._allowed(saved))
                with self.assertRaises(ValueError):
                    advance_workflow(root, resume)
                self.assertEqual(read_workflow(root), saved)
            finally:
                path.write_bytes(original)
        self._assert_original(baseline, advance_workflow(root, resume))

    def test_corrupt_original_prevents_spending_the_first_round(self) -> None:
        baseline = self._baseline(locked=False)
        root = Path(baseline.directory)
        (root / self._current(baseline).scene_criteria_path).write_bytes(b"{}")
        with patch.object(_Context, "invoke") as request, self.assertRaises(ValueError):
            advance_workflow(root, approved(baseline, _REPLAN))
        request.assert_not_called()
        self.assertEqual(read_workflow(root), baseline)

    def test_invalid_new_artifacts_never_replace_the_verified_return_point(self) -> None:
        for locked, after_review in product((False, True), repeat=2):
            with self.subTest(locked=locked, after_review=after_review):
                baseline = self._baseline(locked=locked)
                root = Path(baseline.directory)
                gate = submit_workflow_decision(root, approved(baseline, _REPLAN))
                pending = submit_workflow_decision(root, approved(gate, _GENERATE))
                generated = advance_workflow_stage(root, "generate_shader", expected_revision=pending.revision)
                saved = advance_workflow_stage(root, "review_candidate", expected_revision=generated.revision) if after_review else generated
                new = self._current(saved)
                self.assertNotEqual(new.id, self._current(baseline).id)
                path = new.scene_criteria_path if after_review else new.preview_path
                (root / path).write_bytes(b"{}")
                with patch.object(_Context, "invoke", side_effect=AssertionError("无效新稿不得送评")):
                    result = advance_workflow_stage(root, "gate_b" if after_review else "review_candidate", expected_revision=saved.revision)
                self._assert_original(baseline, result)
                self.assertEqual(result.remaining_model_calls, saved.remaining_model_calls)
                rollback = workflow_gate_options(result)["rollback_candidate_ids"]
                if not isinstance(rollback, list):
                    self.fail("缺少可回滚候选列表")
                self.assertNotIn(new.id, rollback)

    def test_abandoning_stepped_generation_invalidates_old_continuations(self) -> None:
        for moment in ("waiting", "reserved", "published", "registered"):
            with self.subTest(moment=moment):
                baseline = self._baseline(locked=False)
                root = Path(baseline.directory)
                gate = submit_workflow_decision(root, approved(baseline, _REPLAN))
                pending = submit_workflow_decision(root, approved(gate, _GENERATE))
                self.assertEqual(pending.pending_stage, "generate_shader")
                if moment == "reserved":
                    with (
                        patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=KeyboardInterrupt),
                        self.assertRaises(KeyboardInterrupt),
                    ):
                        advance_workflow_stage(root, "generate_shader", expected_revision=pending.revision)
                if moment in {"published", "registered"}:
                    review = advance_workflow_stage(root, "generate_shader", expected_revision=pending.revision)
                    if moment == "published":
                        with patch(f"{_STAGES}._trace", side_effect=_after_publication), self.assertRaises(KeyboardInterrupt):
                            advance_workflow_stage(root, "review_candidate", expected_revision=review.revision)
                    else:
                        reviewed = advance_workflow_stage(root, "review_candidate", expected_revision=review.revision)
                        self.assertEqual(reviewed.pending_stage, "gate_b")
                        self.assertNotEqual(self._current(reviewed).id, self._current(baseline).id)
                saved = read_workflow(root)
                self.assertIn("restore_protected", self._allowed(saved))
                restored = submit_workflow_decision(root, _restore(saved))
                self._assert_original(baseline, restored)
                self.assertEqual(restored.remaining_model_calls, saved.remaining_model_calls)
                with self.assertRaises(ValueError):
                    advance_workflow_stage(root, "generate_shader", expected_revision=pending.revision)

    def test_successful_exploration_settles_and_archive_cannot_reopen(self) -> None:
        for archive in (False, True):
            with self.subTest(archive=archive):
                baseline = self._baseline(locked=False)
                root = Path(baseline.directory)
                gate = advance_workflow(root, approved(baseline, _REPLAN))
                choice = GateADecision(action="archive") if archive else _GENERATE
                result = advance_workflow(root, approved(gate, choice))
                self.assertEqual(result.phase, "blocked" if archive else "gate_b")
                self.assertIsNone(result.protection_fallback_id)
                self.assertNotIn("restore_protected", workflow_actions(result))
                if not archive:
                    self.assertNotEqual(self._current(result).id, self._current(baseline).id)
                    self.assertIn("accept", workflow_actions(result))
                with self.assertRaises(ValueError):
                    advance_workflow(root, _restore(gate).model_copy(update={"expected_revision": result.revision}))
