"""验证历史排序与比较证据不共用候选资格, 原锁在清理临时操作后仍然有效."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import LockRequest, RevisionRequest
from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.acceptance import project_workflow_acceptances
from shader_deep.workflows.optimization_workflow.candidates import _rollback_best
from shader_deep.workflows.optimization_workflow.contracts import FrameProtection, ProtectionTransfer
from shader_deep.workflows.optimization_workflow.delivery import _publish_delivery
from shader_deep.workflows.optimization_workflow.protection import (
    active_locks,
    active_scope,
    candidate_scope,
    lock_digest,
    protection_changes,
    require_comparison_preview,
    require_protected,
    target_scope,
)
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options
from shader_deep.workflows.optimization_workflow.revision_state import cleared_revision
from shader_deep.workflows.optimization_workflow.stages import _Context
from shader_deep.workflows.review import freeze_workflow_review
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow import WorkflowState

_BOX = PixelRegion(left=0, top=0, right=2, bottom=2)
_LOCK = RevisionRequest(hard_locks=(LockRequest(region=_BOX, comparison="raw"),))
_CHOICE = GateBDecision(action="reroute", route="code_structure", reason="保留左上角", revision_request=_LOCK)


class ScopeProtectionTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def _locked(self) -> WorkflowState:
        ready = self.fixture.generate_one(max_rounds=5)
        root = Path(ready.directory)
        marked = advance_workflow(root, approved(ready, GateBDecision(action="rollback", candidate_id=ready.current_candidate.id)))
        second = self.fixture._revise(marked)
        self.assertEqual(second.manual_best_candidate_id, ready.current_candidate.id)
        # 夹具下一轮整图红通道再次 +1, 在已批准的锁上失败, 不应撤销已批准的保护.
        result = advance_workflow(root, approved(second, _CHOICE))
        self.assertEqual(result, read_workflow(root))
        self.assertEqual(result.current_candidate.id, second.current_candidate.id)
        self.assertEqual(len(active_locks(result)), 1)
        return result

    def test_locked_history_excluded_even_after_failed_revision_and_reload(self) -> None:
        state = self._locked()
        old, good = state.candidates
        root = Path(state.directory)
        self.assertEqual(_rollback_best(state), good)
        self.assertEqual(state.best_candidate, good)
        self.assertIsNone(state.manual_best_candidate_id)
        panel = workflow_gate_options(state)
        self.assertIn("硬保护", panel["ineligible_candidates"][old.id])
        self.assertNotIn(old.id, panel["rollback_candidate_ids"])
        with self.assertRaisesRegex(ValueError, "硬保护"):
            advance_workflow(root, approved(state, GateBDecision(action="rollback", candidate_id=old.id)))
        with self.assertRaisesRegex(ValueError, "硬保护"):
            _publish_delivery(_Context(state), old, "可接受视觉差异")
        self.assertFalse((root / "delivery").exists())
        self.assertEqual(read_workflow(root), state)
        self.assertEqual([item.candidate_id for item in project_workflow_acceptances(state)], [good.id])
        accepted = advance_workflow(root, approved(state, GateBDecision(action="accept", reason="确认新锁")))
        self.assertEqual(accepted.phase, "completed")
        self.assertEqual((root / "delivery/preview.png").read_bytes(), (root / good.preview_path).read_bytes())

    def test_valid_comparison_survives_ineligible_baseline_but_not_missing_report(self) -> None:
        state = self._locked()
        before, candidate = state.candidates
        decision = {
            "baseline_id": before.id,
            "baseline_review_sha256": before.review_sha256,
            "candidate_id": candidate.id,
            "candidate_review_sha256": candidate.review_sha256,
            "eligible": True,
            "recommendation": "candidate",
        }
        good = candidate.model_copy(update={"visual_decision": decision})
        view = state.model_copy(update={"revision_mode": "enforce", "current_candidate": good, "candidates": (before, good)})
        self.assertEqual(_rollback_best(view), good)
        (Path(state.directory) / before.review_path / "manifest.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(_rollback_best(view))

    def test_scope_transfer_requires_both_plan_identities_and_rechecks_original_png(self) -> None:
        state = self._locked()
        old, good = state.candidates
        view = state.model_copy(update={**cleared_revision(clear_policy=True), "phase": "gate_a", "current_candidate": None})
        criteria = state.frozen_criteria_sha256
        source = candidate_scope(state, good)
        target = target_scope(view, criteria, "S2", None)
        self.assertEqual(active_scope(view), source)
        choice = approved(view, GateADecision(action="generate_scene", sketch_id="S2", reason="仅换方案"))
        with self.assertRaisesRegex(ValueError, "目标范围"):
            protection_changes(view, choice, criteria)
        transfer = ProtectionTransfer(
            source_scope_digest=source,
            expected_lock_digest=lock_digest(active_locks(view)),
            target_scope_digests=(target,),
            actor="审核者",
            mode="inherit",
        )
        choice = choice.model_copy(update={"protection_transfer": transfer})
        with self.assertRaisesRegex(ValueError, "目标范围"):
            protection_changes(view, choice, "b" * 64)
        migrated = view.model_copy(update=protection_changes(view, choice, criteria))
        self.assertEqual(active_scope(migrated), target)
        self.assertEqual(active_locks(migrated), active_locks(view))
        require_protected(migrated, good)
        with self.assertRaisesRegex(ValueError, "硬保护"):
            require_protected(migrated, old)
        with self.assertRaisesRegex(ValueError, "硬保护"):
            require_comparison_preview(migrated, "S2", None, (Path(state.directory) / old.preview_path).read_bytes())
        (Path(state.directory) / good.preview_path).write_bytes(b"changed")
        self.assertIsNone(_rollback_best(state))
        self.assertFalse(project_workflow_acceptances(state))
        with self.assertRaisesRegex(ValueError, "硬保护"):
            protection_changes(view, choice, criteria)

    def test_no_silent_unlock_on_wrong_digest_frame_or_probe(self) -> None:
        state = self._locked()
        root = Path(state.directory)
        change = approved(state, _CHOICE).model_copy(update={"expected_lock_digest": "0" * 64})
        frame = approved(state, GateBDecision(action="reroute", route="evidence_gap", time=state.time + 1, reason="更换时刻"))
        probe = approved(state, GateBDecision(action="reroute", route="code_structure", probe_id=0, target_region=_BOX, reason="试画"))
        with patch("shader_deep.workflows.optimization_workflow.entry._frame") as renderer:
            for decision in (change, frame, probe):
                with self.subTest(decision=decision), self.assertRaises(ValueError):
                    advance_workflow(root, decision)
                self.assertEqual(read_workflow(root), state)
        renderer.assert_not_called()
        unlock = approved(state, _CHOICE).model_copy(update={"revision_request": RevisionRequest(replace_locks=True), "reason": "允许左侧变化"})
        released = advance_workflow(root, unlock)
        self.assertEqual(active_locks(released), ())
        self.assertEqual(len(released.protection_history), 2)
        self.assertNotEqual(released.current_candidate.id, state.current_candidate.id)
        self.assertIn(state.candidates[0].id, workflow_gate_options(released)["rollback_candidate_ids"])

    def test_replanning_unconfirmed_transfer_costs_nothing_and_failed_scene_restores_original(self) -> None:
        state = self._locked()
        root = Path(state.directory)
        baseline = state.current_candidate
        original = active_locks(state)
        view = advance_workflow(root, approved(state, GateBDecision(action="reroute", route="planning_limit", reason="重新规划")))
        self.assertEqual(view.phase, "gate_a")
        new = scene_task(source="E2")
        criteria = freeze_workflow_review(new, reference_png=self.fixture.reference.read_bytes())
        choice = approved(view, GateADecision(action="generate_scene", sketch_id="S1", criteria=new, reason="换标准, 保留原锁"))
        with self.assertRaisesRegex(ValueError, "确认硬保护"):
            advance_workflow(root, choice)
        self.assertEqual(read_workflow(root), view)
        transfer = ProtectionTransfer(
            source_scope_digest=candidate_scope(view, baseline),
            expected_lock_digest=lock_digest(original),
            target_scope_digests=(target_scope(view, criteria.criteria_sha256, "S1", None),),
            actor="审核人",
            mode="inherit",
        )
        with patch("shader_deep.workflows.optimization_workflow.candidates.run_workflow_review") as review:
            restored = advance_workflow(root, choice.model_copy(update={"protection_transfer": transfer}))
        review.assert_not_called()
        self.assertEqual(restored.phase, "gate_b")
        self.assertEqual(restored.current_candidate, baseline)
        self.assertEqual(restored.frozen_criteria_sha256, state.frozen_criteria_sha256)
        self.assertEqual(active_locks(restored), original)
        self.assertEqual(restored, read_workflow(root))
        self.assertEqual(restored.remaining_model_calls, view.remaining_model_calls - 2)

    def test_cross_frame_preview_needs_explicit_rebind_and_preserves_original_scope(self) -> None:
        ready = self.fixture.generate_one(max_rounds=5)
        root = Path(ready.directory)
        state = advance_workflow(root, approved(ready, _CHOICE))
        source = state.current_candidate
        locks = active_locks(state)
        decision = GateBDecision(
            action="reroute",
            route="evidence_gap",
            time=state.time + 2.5,
            reason="复查另一帧",
            expected_scope_digest=candidate_scope(state, source),
            expected_lock_digest=lock_digest(locks),
            frame_protection=FrameProtection(mode="preview"),
        )
        renderer_name = "shader_deep.workflows.numeric_revision.WebGL2Renderer"
        with patch(renderer_name) as renderer, self.assertRaisesRegex(RuntimeError, "模拟渲染中断"):
            renderer.return_value.__enter__.return_value.render.side_effect = RuntimeError("模拟渲染中断")
            advance_workflow(root, approved(state, decision))
        self.assertEqual(read_workflow(root), state)
        with patch(renderer_name) as renderer, patch("shader_deep.workflows.optimization_workflow.candidates.run_workflow_review") as review:
            renderer.return_value.__enter__.return_value.render.return_value = self.fixture.reference.read_bytes()
            pending = advance_workflow(root, approved(state, decision))
            review.assert_not_called()
        self.assertEqual(pending.current_candidate, source)
        self.assertEqual(pending.candidates, state.candidates)
        self.assertEqual(pending.remaining_model_calls, state.remaining_model_calls)
        self.assertEqual(pending.round, state.round)
        self.assertEqual(active_locks(pending), locks)
        preview = pending.protection_preview
        self.assertEqual(preview.revision, pending.revision)
        self.assertIn("frame_preview", workflow_gate_options(pending))
        with self.assertRaises(ValueError):
            advance_workflow(root, approved(pending, GateBDecision(action="accept", candidate_id=preview.candidate.id)))
        confirmation = FrameProtection(mode="rebind", preview_id=preview.candidate.id, target_scope_digest=preview.target_scope_digest)
        with patch(renderer_name) as renderer:
            invalid = confirmation.model_copy(update={"preview_id": "wrong"})
            with self.assertRaisesRegex(ValueError, "预览"):
                advance_workflow(root, approved(pending, decision.model_copy(update={"frame_protection": invalid})))
            self.assertEqual(read_workflow(root), pending)
            result = advance_workflow(root, approved(pending, decision.model_copy(update={"frame_protection": confirmation})))
            renderer.assert_not_called()
        self.assertEqual(result.current_candidate.id, preview.candidate.id)
        self.assertIsNotNone(result.current_candidate.review_sha256)
        self.assertEqual(active_locks(result)[0].candidate_id, preview.candidate.id)
        self.assertIsNone(result.protection_preview)
        self._replan_and_restore_frame(result, state)

    def _replan_and_restore_frame(self, result: WorkflowState, state: WorkflowState) -> None:
        root = Path(result.directory)
        source = state.current_candidate
        locks = active_locks(state)
        self.assertEqual(result.time, 2.5)
        view = advance_workflow(root, approved(result, GateBDecision(action="reroute", route="planning_limit", reason="新帧重新规划")))
        self.assertEqual(view.phase, "gate_a")
        self.assertEqual(view.time, 2.5)
        self.assertIn("restore_protected", workflow_gate_options(view)["allowed_actions"])
        resume = GateADecision(
            action="restore_protected", candidate_id=result.current_candidate.id, run_id=root.name, expected_revision=view.revision, reason="保留新帧"
        )
        with self.assertRaises(ValueError):
            advance_workflow(root, resume.model_copy(update={"candidate_id": source.id}))
        restored = advance_workflow(root, resume)
        self.assertEqual(restored.time, 2.5)
        self.assertEqual(restored.phase, "gate_b")
        self.assertEqual(restored.current_candidate, result.current_candidate)
        self.assertEqual(active_locks(restored), active_locks(result))
        self.assertEqual(restored.remaining_model_calls, view.remaining_model_calls)
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.fixture.generate) as generate:
            revised = self.fixture._revise(restored)
        self.assertEqual(generate.call_args.kwargs["options"].time, 2.5)
        self.assertEqual(generate.call_args.kwargs["revision_policy"].locks, active_locks(result))
        old = advance_workflow(root, approved(revised, GateBDecision(action="rollback", candidate_id=source.id)))
        self.assertEqual(old.time, state.time)
        self.assertEqual(active_locks(old), locks)
        self.assertEqual(old.current_candidate, source)

    def test_independent_lock_origins_survive_reload_and_neither_can_be_skipped(self) -> None:
        state = self.fixture.generate_one(max_rounds=5)
        root = Path(state.directory)
        tolerant = RevisionRequest(hard_locks=(LockRequest(region=_BOX, comparison="raw", tolerance=0.005),))
        first = advance_workflow(root, approved(state, _CHOICE.model_copy(update={"revision_request": tolerant})))
        self.assertNotEqual(first.current_candidate.id, state.current_candidate.id)
        second = advance_workflow(root, approved(first, _CHOICE))
        self.assertEqual(second, read_workflow(root))
        self.assertEqual([lock.candidate_id for lock in active_locks(second)], [state.current_candidate.id, first.current_candidate.id])
        self.assertEqual(second.current_candidate.id, first.current_candidate.id)
        self.assertNotIn(state.current_candidate.id, workflow_gate_options(second)["rollback_candidate_ids"])
        damaged = second.model_copy(update={"protection_history": (), **cleared_revision(clear_policy=True)})
        self.assertFalse(project_workflow_acceptances(damaged))
        (root / state.current_candidate.preview_path).write_bytes(b"broken")
        self.assertFalse(project_workflow_acceptances(second))
        self.assertIsNone(_rollback_best(second))

    def test_failed_observation_or_replan_recovers_the_specific_original_without_refunding_calls(self) -> None:
        for route, stage in (("planning_limit", "planning"), ("observation_error", "analysis"), ("observation_error", "planning")):
            with self.subTest(route=route, stage=stage):
                state = self._locked()
                root = Path(state.directory)
                decision = GateBDecision(
                    action="reroute", route=route, disputed_ids=("F8",) if route == "observation_error" else (), reason="验证审批范围"
                )
                if route == "observation_error" and stage == "planning":
                    updated = self.fixture.root / "changed-observation"
                    planning_report(updated, gaps=True)
                    self.fixture.observation = updated / "observations"
                with patch(f"shader_deep.workflows.optimization_workflow.stages.run_{stage}", side_effect=RuntimeError("模拟上游失败")) as failed:
                    result = advance_workflow(root, approved(state, decision))
                failed.assert_called_once()
                self.assertEqual(result.phase, "gate_b")
                self.assertEqual(result.planning_path, state.planning_path)
                self.assertEqual(result.observation_path, state.observation_path)
                self.assertEqual(result.frozen_criteria_path, state.frozen_criteria_path)
                self.assertEqual(result.current_candidate, state.current_candidate)
                self.assertIsNone(result.protection_fallback_id)
                self.assertEqual(active_locks(result), active_locks(state))
                self.assertLess(result.remaining_model_calls, state.remaining_model_calls)
                self.assertIn("accept", workflow_gate_options(result)["allowed_actions"])
                self.assertEqual(result, read_workflow(root))

    def test_user_can_cancel_successful_replan_then_revise_original_at_its_frame(self) -> None:
        state = self._locked()
        root = Path(state.directory)
        view = advance_workflow(root, approved(state, GateBDecision(action="reroute", route="planning_limit", reason="探索")))
        self.assertEqual(view.protection_fallback_id, state.current_candidate.id)
        choice = GateADecision(
            action="restore_protected", run_id=root.name, candidate_id=view.protection_fallback_id, expected_revision=view.revision, reason="保留原稿"
        )
        restored = advance_workflow(root, choice)
        self.assertEqual(restored.current_candidate, state.current_candidate)
        self.assertEqual(restored.remaining_model_calls, view.remaining_model_calls)
        self.assertEqual(advance_workflow(root, choice), restored)
        revised = self.fixture._revise(restored)
        self.assertEqual(active_locks(revised), active_locks(state))
        self.assertEqual(revised.time, state.time)
        self.assertEqual(revised.current_candidate.id, state.current_candidate.id)
