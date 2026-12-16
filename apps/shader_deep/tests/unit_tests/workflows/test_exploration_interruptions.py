"""已评整图进入局部试画、换帧和归因后, 中断不得使原稿失去交付入口."""

from __future__ import annotations

import json
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeVar, cast
from unittest import TestCase
from unittest.mock import patch

from shader_deep.domain.review_items import CheckAnswer, CheckFinding
from shader_deep.domain.scene_planning import RiskProbe
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow,
    advance_workflow_stage,
    parse_workflow_decision,
    read_workflow,
    start_workflow,
    submit_workflow_decision,
)
from shader_deep.workflows.optimization_workflow.protection import active_locks
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options
from shader_deep.workflows.optimization_workflow.stages import _Context
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow import WorkflowCandidate, WorkflowStage, WorkflowState
    from shader_deep.workflows.review.session import ReviewSession

_Choice = TypeVar("_Choice", GateADecision, GateBDecision)
_REVIEW = "shader_deep.workflows.review.entry._invoke"
_DIAGNOSIS = "shader_deep.workflows.optimization_workflow.candidates.run_prepared_diagnosis"
_GENERATION = "shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning"
_FAILURE_POINTS = {"generation": _GENERATION, "review": _REVIEW, "diagnosis": _DIAGNOSIS}
_PROBE = RiskProbe(target_ids=("F8",), reason="检验渐变", context_mode="isolated_solid")
_REGION = PixelRegion(left=0, top=0, right=8, bottom=8)
_REPLAN = GateBDecision(action="reroute", route="planning_limit", reason="重新规划后验证另一种方法")


def _mismatch(session: ReviewSession, _usage: object) -> None:
    session.model_calls = 1
    finding = CheckFinding(region="圆内", reference_observation="暗", rendered_observation="亮", severity="major", impact="颜色方向相反")
    answers = tuple(
        CheckAnswer(check_id=row.check_id, rationale="已核对双图", findings=(finding,) if i == 0 else ()) for i, row in enumerate(session.checks)
    )
    session.finish("候选需要修订", answers=answers)


def _advance(view: WorkflowState, choice: _Choice, *, stepped: bool) -> WorkflowState:
    root = Path(view.directory)
    submit = submit_workflow_decision if stepped else advance_workflow
    state = submit(root, approved(view, choice))
    while state.pending_stage is not None:
        state = advance_workflow_stage(root, cast("WorkflowStage", state.pending_stage), expected_revision=state.revision)
    return state


class ExplorationInterruptionTests(TestCase):
    def setUp(self) -> None:
        self.runner = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.runner.doCleanups)
        self.runner.setUp()
        self.enterContext(patch(_DIAGNOSIS, side_effect=AssertionError("未安排归因请求")))

    def _current(self, state: WorkflowState) -> WorkflowCandidate:
        if state.current_candidate is None:
            self.fail(state.reason or "缺少候选")
        return state.current_candidate

    def _actions(self, state: WorkflowState) -> set[str]:
        actions = workflow_gate_options(state)["allowed_actions"]
        if not isinstance(actions, list):
            self.fail("门禁缺少动作列表")
        return {action for action in actions if isinstance(action, str)}

    def _baseline(self, calls: int, *, stepped: bool) -> WorkflowState:
        waiting = start_workflow(self.runner.reference, fixture._REQUEST, output_dir=self.runner.root / "runs", max_model_calls=calls, max_rounds=5)
        baseline = _advance(waiting, GateADecision(action="generate_scene", sketch_id="S1"), stepped=stepped)
        self.assertEqual(active_locks(baseline), ())
        self.assertIsNotNone(self._current(baseline).review_sha256)
        self.assertIn("accept", self._actions(baseline))
        return baseline

    def _interrupt(self, baseline: WorkflowState, view: WorkflowState, choice: _Choice, *, stage: str, stepped: bool, crash: bool = True) -> None:
        original = approved(view, choice)
        root = Path(view.directory)
        submit = submit_workflow_decision if stepped else advance_workflow
        with patch(_FAILURE_POINTS[stage], side_effect=KeyboardInterrupt if crash else RuntimeError("生成未返回")) as operation:
            if crash:
                with self.assertRaises(KeyboardInterrupt):
                    submit(root, original)
            else:
                submit(root, original)
        operation.assert_called_once()
        saved = read_workflow(root)
        self.assertEqual(saved.remaining_model_calls, 0)
        self.assertEqual(saved.round, view.round + int(stage != "diagnosis"))
        with patch.object(_Context, "invoke", side_effect=AssertionError("不得重发未知请求")) as request:
            self.assertEqual(submit(root, original), saved)
            restored = self._restore(baseline, saved, stage=stage, stepped=stepped) if crash else saved
            self.assertEqual(submit(root, original), restored)
            self._deliver(baseline, restored, stepped=stepped)
            request.assert_not_called()

    def _restore(self, baseline: WorkflowState, saved: WorkflowState, *, stage: str, stepped: bool) -> WorkflowState:
        root = Path(saved.directory)
        submit = submit_workflow_decision if stepped else advance_workflow
        self.assertEqual(saved.inflight, stage)
        self.assertEqual(saved.protection_fallback_id, self._current(baseline).id)
        self.assertEqual(self._actions(saved), {"archive", "restore_protected"})
        decision = parse_workflow_decision(
            saved,
            {
                "action": "restore_protected",
                "run_id": root.name,
                "expected_revision": saved.revision,
                "candidate_id": self._current(baseline).id,
                "reason": "放弃中断的探索, 保留原稿",
            },
        )
        restored = submit(root, decision)
        self.assertEqual(submit(root, decision), restored)
        self.assertEqual(restored.round, saved.round)
        self.assertEqual(restored.remaining_output_tokens, saved.remaining_output_tokens)
        self.assertEqual(restored.unconfirmed_request_details, saved.unconfirmed_request_details)
        return restored

    def _deliver(self, baseline: WorkflowState, restored: WorkflowState, *, stepped: bool) -> None:
        root = Path(restored.directory)
        source = self._current(baseline)
        self.assertEqual(restored, read_workflow(root))
        self.assertEqual((restored.phase, restored.inflight, restored.pending_stage), ("gate_b", None, None))
        self.assertEqual(self._current(restored), source)
        self.assertEqual(restored.time, source.time)
        self.assertEqual(restored.planning_path, baseline.planning_path)
        self.assertEqual(restored.frozen_criteria_path, baseline.frozen_criteria_path)
        self.assertIsNone(restored.protection_fallback_id)
        self.assertEqual(restored.remaining_model_calls, 0)
        self.assertIn("accept", self._actions(restored))
        delivered = _advance(restored, GateBDecision(action="accept", candidate_id=source.id, reason="核对后采用原稿"), stepped=stepped)
        self.assertEqual((delivered.phase, delivered.remaining_model_calls), ("completed", 0))
        self.assertEqual(json.loads((root / "delivery/acceptance.json").read_bytes())["candidate_id"], source.id)
        self.assertEqual((root / "delivery/preview.png").read_bytes(), (root / source.preview_path).read_bytes())

    def test_manual_probe_preserves_the_reviewed_scene_if_generation_stops(self) -> None:
        local = GateBDecision(action="reroute", reason="复核局部色场", route="code_structure", target_region=_REGION, probe_override=_PROBE)
        for stepped, crash in product((False, True), repeat=2):
            with self.subTest(stepped=stepped, crash=crash):
                baseline = self._baseline(7, stepped=stepped)
                self._interrupt(baseline, baseline, local, stage="generation", stepped=stepped, crash=crash)

    def test_promoting_a_replanned_probe_preserves_the_original_scene_until_full_review(self) -> None:
        package = read_planning_package(self.runner.fixture)
        sketch = package.report.sketches[0].model_copy(update={"risk_probes": (_PROBE,)})
        report = package.report.model_copy(update={"sketches": (sketch,)})
        self.runner.fixture = write_planning_package(self.runner.root / "probe-plan", package.source, report)
        choice = GateADecision(action="run_probe", sketch_id="S1", probe_id=0, target_region=_REGION)
        for stepped, crash in product((False, True), repeat=2):
            with self.subTest(stepped=stepped, crash=crash):
                baseline = self._baseline(12, stepped=stepped)
                planned = _advance(baseline, _REPLAN, stepped=stepped)
                tested = _advance(planned, choice, stepped=stepped)
                self.assertEqual(self._current(tested).scope, "local")
                self.assertTrue({"accept", "restore_protected", "reroute"} <= self._actions(tested))
                self._interrupt(baseline, tested, GateBDecision(action="accept"), stage="generation", stepped=stepped, crash=crash)

    def test_unlocked_frame_review_can_be_abandoned_without_rerendering(self) -> None:
        choice = GateBDecision(action="reroute", route="evidence_gap", time=2.5, reason="查看另一帧")
        for stepped in (False, True):
            with self.subTest(stepped=stepped), patch("shader_deep.workflows.numeric_revision.WebGL2Renderer") as renderer:
                baseline = self._baseline(7, stepped=stepped)
                render = renderer.return_value.__enter__.return_value.render
                render.return_value = self.runner.reference.read_bytes()
                self._interrupt(baseline, baseline, choice, stage="review", stepped=stepped)
                render.assert_called_once()

    def test_comparison_selection_keeps_the_pre_replan_scene_until_diagnosis_finishes(self) -> None:
        compare = GateADecision.model_validate(
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
        )
        for stepped in (False, True):
            with self.subTest(stepped=stepped):
                baseline = self._baseline(14, stepped=stepped)
                planned = _advance(baseline, _REPLAN, stepped=stepped)
                with (
                    patch("shader_deep.workflows.generation_comparison._run_session", side_effect=self.runner.compared_render),
                    patch("shader_deep.workflows.generation_comparison.build_model", return_value=SimpleNamespace(model_name="offline")),
                    patch(_REVIEW, side_effect=_mismatch),
                ):
                    pair = _advance(planned, compare, stepped=stepped)
                self.assertEqual(len(pair.comparison_candidate_ids), 2)
                self.assertEqual(pair.protection_fallback_id, self._current(baseline).id)
                choice = GateADecision(action="select_comparison", candidate_id=pair.comparison_candidate_ids[1])
                self._interrupt(baseline, pair, choice, stage="diagnosis", stepped=stepped)

    def test_interrupted_diagnosis_retry_still_allows_accepting_the_original_report(self) -> None:
        for stepped in (False, True):
            with self.subTest(stepped=stepped):
                with patch(_REVIEW, side_effect=_mismatch), patch(_DIAGNOSIS, side_effect=ValueError("归因未覆盖问题")):
                    baseline = self._baseline(8, stepped=stepped)
                self.assertIn("retry_diagnosis", self._actions(baseline))
                self._interrupt(baseline, baseline, GateBDecision(action="retry_diagnosis"), stage="diagnosis", stepped=stepped)
