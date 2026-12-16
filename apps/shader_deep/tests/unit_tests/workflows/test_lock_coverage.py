"""按通道和矩形联合验证修订前仍有可改的可见像素."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import LockRequest, RevisionRequest, RevisionTarget, is_locked, require_editable_region
from shader_deep.imaging.visual_revision import check_protected_frame
from shader_deep.optimization.revision_scope import authorized_search
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, read_workflow
from tests.unit_tests import test_visual_revision_pixels as pixels
from tests.unit_tests.agents import test_revision_tools as tools
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture


class LockCoverageTests(TestCase):
    def test_split_rgba_stops_both_routes_before_reservation(self) -> None:
        workflow = fixture.OptimizationWorkflowTests()
        self.addCleanup(workflow.doCleanups)
        workflow.setUp()
        ready = workflow.generate_one()
        root = Path(ready.directory)
        region = PixelRegion(left=0, top=0, right=ready.width, bottom=ready.height)
        for comparison in ("raw", "premultiplied"):
            request = RevisionRequest(
                hard_locks=(
                    LockRequest(region=region, comparison=comparison, channels=("r", "g", "b")),
                    LockRequest(region=region, comparison=comparison, channels=("a",)),
                )
            )
            for route, names in (("code_structure", ()), ("numeric_tuning", ("u_gain",))):
                choice = GateBDecision(action="reroute", route=route, reason="检查整图保护", parameter_names=names, revision_request=request)
                with (
                    self.subTest(comparison=comparison, route=route),
                    patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate,
                    patch("shader_deep.workflows.optimization_workflow.revisions.run_numeric_revision") as numeric,
                ):
                    with self.assertRaisesRegex(ValueError, "硬保护"):
                        advance_workflow(root, approved(ready, choice))
                    generate.assert_not_called()
                    numeric.assert_not_called()
                    self.assertEqual(read_workflow(root), ready)

    def test_split_channels_across_regions_and_origins_preserve_exact_lock_checks(self) -> None:
        base = pixels._png()
        other = pixels._png((0, 0, 5, 10))
        lock = pixels._lock(base)
        left = lock.model_copy(update={"region": pixels._LEFT, "comparison": "raw", "channels": ("r", "g")})
        right = lock.model_copy(update={"region": pixels._RIGHT, "channels": ("r", "g")})
        rest = lock.model_copy(
            update={
                "region": pixels._FULL,
                "channels": ("b", "a"),
                "candidate_id": "second",
                "preview_sha256": hashlib.sha256(other).hexdigest(),
            }
        )
        target = RevisionTarget(key="T", regions=(pixels._FULL,))
        policy = pixels._policy(base, target, locks=(left, right, rest))
        self.assertTrue(is_locked(policy, target))
        with self.assertRaisesRegex(ValueError, "硬保护"):
            require_editable_region(policy)
        originals = {left.candidate_id: base, rest.candidate_id: other}
        checks = check_protected_frame(base, (4, 1), policy.locks, originals)
        self.assertEqual([c.result for c in checks], ["passed"] * 3)
        bad = check_protected_frame(pixels._png((0, 0, 5, 0)), (4, 1), policy.locks, originals)
        self.assertEqual([c.result for c in bad], ["passed", "violation", "passed"])
        self.assertFalse(is_locked(pixels._policy(base, target, locks=policy.locks, purpose="extract_uniform:uX"), target))

    def test_partial_region_or_missing_channel_is_editable_but_frozen_search_window_is_not(self) -> None:
        base = pixels._png()
        lock = pixels._lock(base)
        colors = lock.model_copy(update={"region": pixels._FULL, "channels": ("r", "g", "b")})
        alpha = lock.model_copy(update={"region": pixels._LEFT, "channels": ("a",)})
        target = RevisionTarget(key="T", regions=(pixels._FULL,))
        policy = pixels._policy(base, target, locks=(colors, alpha))
        require_editable_region(policy)
        self.assertFalse(is_locked(policy, target))
        self.assertTrue(is_locked(policy, RevisionTarget(key="L", regions=(pixels._LEFT,))))
        with self.assertRaisesRegex(ValueError, "搜索区域"):
            authorized_search(policy, (), (), (pixels._LEFT,), None, ())
        for update in ({"tolerance": 0.02}, {"channels": ("g",)}, {"region": pixels._MIDDLE}):
            changed = policy.model_copy(update={"locks": (colors, alpha.model_copy(update=update))})
            self.assertFalse(is_locked(changed, RevisionTarget(key="L", regions=(pixels._LEFT,))))

    def test_split_locks_on_small_patch_leave_another_patch_editable(self) -> None:
        case = tools.RevisionToolTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        frozen = PixelRegion(left=0, top=0, right=2, bottom=4)
        free = PixelRegion(left=2, top=0, right=4, bottom=4)
        locks = tuple(case.lock.model_copy(update={"region": frozen, "channels": channels}) for channels in (("r", "b"), ("g", "a")))
        session = case._session(locks=locks)
        baseline = case.policy.baseline_id

        def edit(region: PixelRegion) -> str:
            return json.loads(session.patch_shader(baseline, "R9", region, "0.25", "0.5", "提高目标区域亮度"))["status"]

        self.assertEqual(edit(frozen), "invalid_patch")
        self.assertEqual(session.attempts, 0)
        case.render.assert_not_called()
        case.render.return_value = tools._preview(3)
        self.assertEqual(edit(free), "rendered")
        self.assertEqual(session.attempts, 1)
        self.assertEqual(case.render.call_count, 1)
