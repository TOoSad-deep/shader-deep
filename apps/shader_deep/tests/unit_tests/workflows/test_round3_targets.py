"""按实际搜索结果、双稿评审和操作重放核对 A06/A12."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.visual_revision import (
    RevisionPolicy,
    RevisionRequest,
    RevisionTarget,
    ScoringAnchor,
    is_locked,
    require_editable_region,
    resolve_target_keys,
)
from shader_deep.optimization import ProtectedRegion, optimize_uniforms
from shader_deep.optimization.revision_scope import authorized_search
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.contracts import TargetOutcome, WorkflowAttempt, _issue_escalation
from tests.unit_tests import test_uniform_optimization as search, test_visual_revision_pixels as pixels
from tests.unit_tests.agents import test_revision_tools as tools
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_visual_decision as compare


class TargetTests(TestCase):
    def test_two_requirements_do_not_alias_when_order_swaps(self) -> None:
        first = RevisionTarget(key="F51:shape:E5:opening", source_ref="F51")
        second = RevisionTarget(key="F51:shape:E5:color", source_ref="F51")
        for rows in ((first, second), (second, first)):
            with self.assertRaisesRegex(ValueError, "color.*opening"):
                resolve_target_keys(rows, ("F51",))
            self.assertEqual(resolve_target_keys(rows, (first.key,)), (first.key,))
            self.assertEqual(set(resolve_target_keys(rows, ("F51",), group=True)), {first.key, second.key})
            self.assertEqual(resolve_target_keys(rows, ()), ())
            with self.assertRaises(ValueError):
                resolve_target_keys(rows, ("F7",))

    def test_same_minor_target_is_settled_once_and_unselected_major_does_not_count(self) -> None:
        case = compare.DecisionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.statuses = ("minor", "major")
        state = case.workflow.generate_one()
        root = Path(state.directory)
        if state.current_candidate is None:
            self.fail("未产生已评审起点")
        package = compare.read_candidate_review(state, state.current_candidate)
        key = next(key for key, row in package.member_assessments.items() if row.status == "minor")
        self.assertNotIn(key, state.current_candidate.major_issues)
        decision = GateBDecision(
            action="reroute", route="code_structure", reason="只修轻微差异", revision_request=RevisionRequest(target_keys=(key,))
        )
        bound = approved(state, decision)
        case.statuses = ("major", "major")
        result = advance_workflow(root, bound)
        self.assertEqual(advance_workflow(root, bound), result)
        self.assertEqual(read_workflow(root).attempts, result.attempts)
        if not result.current_candidate or not result.revision_operation or not result.revision_policy:
            self.fail("修订操作必须在结算后保留可核对的身份")
        (attempt,) = result.attempts
        self.assertEqual(attempt.issue_keys, (key,))
        self.assertEqual(attempt.operation_id, result.revision_operation.id)
        self.assertEqual(attempt.candidate_id, result.current_candidate.id)
        self.assertEqual(attempt.outcomes, (TargetOutcome(key=key, before="minor", after="major", result="failed"),))
        self.assertEqual(result.revision_policy.targets[0].member_id, "E2")
        self.assertTrue(result.revision_policy.targets[0].mechanism_ids)

    def test_kept_unknown_and_failed_actions_are_not_conflated(self) -> None:
        failure = WorkflowAttempt(
            issue_keys=("F51",),
            route="code_structure",
            unresolved_keys=("F51",),
            outcomes=(TargetOutcome(key="F51", before="minor", after="major", result="failed"),),
        )
        for reason in ("technical", "kept", "unknown", "disputed", "equal", "exhausted", "progress", "resolved"):
            step = failure.model_copy(
                update={
                    "outcomes": (failure.outcomes[0].model_copy(update={"result": reason}),),
                    "unresolved_keys": () if reason == "resolved" else ("F51",),
                }
            )
            self.assertIsNone(_issue_escalation((failure, step), "F51"))
            actual = _issue_escalation((failure, step, failure), "F51")
            expected = None if reason in {"progress", "resolved"} else ("code_structure", "planning_limit")
            self.assertEqual(actual, expected)

    def test_union_of_independent_locks_and_channel_or_tolerance_exceptions(self) -> None:
        base = pixels._png()
        left = pixels._lock(base).model_copy(update={"region": pixels._LEFT})
        right = left.model_copy(update={"candidate_id": "L2", "region": pixels._RIGHT})
        row = RevisionTarget(key="F51", regions=(pixels._FULL,))
        policy = pixels._policy(base, row, locks=(left, right))
        self.assertTrue(is_locked(policy, row))
        with self.assertRaisesRegex(ValueError, "硬保护"):
            require_editable_region(policy)
        for changes in ({"channels": ("a",)}, {"tolerance": 0.02}):
            partial = policy.model_copy(update={"locks": (left, right.model_copy(update=changes))})
            require_editable_region(partial)
            self.assertFalse(is_locked(partial, row))

    def test_wrong_member_parameter_roi_and_anchor_do_not_consume_attempt(self) -> None:
        case = tools.RevisionToolTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        session = case._session()
        case.render.return_value = tools._preview(1)
        parent = json.loads(session.render_shader(tools._UNIFORM, parameter_specs=[tools._SPEC], rewrite_reason="提取参数"))["candidate_id"]
        tools._present(session, parent)
        attempts = session.attempts
        with patch("shader_deep.agents.generation.tools.optimize.optimize_uniforms") as search_call:
            for name, box, anchors in (("uX", tools._OTHER, []), ("uX", tools._REGION, [tools._OTHER]), ("uUnknown", tools._REGION, [])):
                result = json.loads(session.optimize_uniforms(parent, [name], [box], anchors))
                self.assertEqual(result["status"], "invalid_optimization")
                self.assertEqual(session.attempts, attempts)
            search_call.assert_not_called()

    def test_anchor_opt_in_and_explicit_empty_change_the_real_winner(self) -> None:
        spec = search._spec().model_copy(update={"target_ref": "F51"})
        with Image.new("RGBA", (8, 8), "white") as image:
            image.paste((0, 0, 0, 255), (0, 0, 8, 4))
            png = search._encode(image)
        row = RevisionTarget(key="F51:blue", regions=(search._TOP,), member_id="E5", approved_refs=("F51",), eligible_parameters=(spec.name,))
        policy = RevisionPolicy(
            baseline_id="B",
            native_id="b",
            editable=True,
            width=8,
            height=8,
            time=0.0,
            code_sha256="a" * 64,
            preview_sha256="b" * 64,
            planning_sha256="c" * 64,
            observation_sha256="d" * 64,
            sketch_id="S1",
            targets=(row,),
            impact_regions=(search._BOTTOM,),
            scoring_anchors=(ScoringAnchor(id="green", region=search._BOTTOM, image_sha256="e" * 64, dependency=True),),
        )
        args = ((spec,), (spec.name,), (search._TOP,))
        no_anchor = policy.model_copy(update={"scoring_anchors": ()})
        with self.assertRaisesRegex(ValueError, "评分锚点"):
            authorized_search(no_anchor, *args, (search._BOTTOM,), ())
        other = spec.model_copy(update={"target_ref": "F7"})
        with self.assertRaisesRegex(ValueError, "target_ref"):
            authorized_search(policy, (other,), *args[1:], None, ())
        for authorization, requested, selected in ((policy, None, True), (policy, (), False), (no_anchor, None, False)):
            anchors, guards = authorized_search(authorization, *args, requested, ())
            result = optimize_uniforms(
                search._SyntheticRenderer(linked_halves=True),
                search._CODE,
                png,
                8,
                8,
                0.0,
                specs=(spec,),
                regions=(search._TOP,),
                anchors=anchors,
                protected_regions=guards,
            )
            value = result.uniforms[spec.name]
            if not result.end_scores or not isinstance(value, float):
                self.fail("缺少实际标量值或评分分项")
            roi, anchor = result.end_scores
            if selected:
                self.assertGreater(value, 0.98)
                if anchor is None:
                    self.fail("批准的锚点未参与损失")
                self.assertAlmostEqual((roi + anchor) / 2, result.end_error)
            else:
                self.assertLess(value, 0.02)
                self.assertIsNone(anchor)
                self.assertEqual(roi, result.end_error)
        constrained = policy.model_copy(update={"soft_regions": (search._BOTTOM,), "soft_tolerances": (0.005,)})
        _, guards = authorized_search(constrained, *args, None, (ProtectedRegion(region=search._BOTTOM, tolerance=0.5),))
        self.assertEqual(min(guard.tolerance for guard in guards), 0.005)
