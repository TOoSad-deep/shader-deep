"""验证实际变化、冻结目标和跨补丁硬锁, 不依赖渲染器或模型."""

from __future__ import annotations

import io
import unittest
from hashlib import sha256

from PIL import Image, PngImagePlugin

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy, RevisionTarget
from shader_deep.imaging.visual_revision import RevisionEvidence, verify_revision

_LEFT = PixelRegion(left=0, top=0, right=2, bottom=1)
_RIGHT = PixelRegion(left=2, top=0, right=4, bottom=1)
_FULL = PixelRegion(left=0, top=0, right=4, bottom=1)
_MIDDLE = PixelRegion(left=1, top=0, right=3, bottom=1)


def _png(
    reds: tuple[int, ...] = (0, 0, 0, 0),
    *,
    alpha: int = 255,
    info: PngImagePlugin.PngInfo | None = None,
) -> bytes:
    with Image.new("RGBA", (len(reds), 1)) as image, io.BytesIO() as stream:
        for x, red in enumerate(reds):
            image.putpixel((x, 0), (red, 0, 0, alpha))
        image.save(stream, "PNG", pnginfo=info)
        return stream.getvalue()


def _policy(
    base: bytes,
    *targets: RevisionTarget,
    locks: tuple[RevisionLock, ...] = (),
    purpose: str | None = None,
) -> RevisionPolicy:
    return RevisionPolicy(
        baseline_id="run-b:b",
        native_id="b",
        editable=True,
        width=4,
        height=1,
        time=0.0,
        code_sha256="a" * 64,
        preview_sha256=sha256(base).hexdigest(),
        planning_sha256="b" * 64,
        observation_sha256="c" * 64,
        sketch_id="S1",
        targets=targets,
        locks=locks,
        soft_regions=(_MIDDLE,),
        impact_regions=(_LEFT, _MIDDLE),
        intent="structure_only" if purpose else "visual_change",
        structure_purpose=purpose,
    )


def _lock(original: bytes, *, tolerance: float = 0.0) -> RevisionLock:
    return RevisionLock(
        candidate_id="run-l:l",
        preview_sha256=sha256(original).hexdigest(),
        preview_path="L.png",
        region=_MIDDLE,
        tolerance=tolerance,
    )


def _compare(
    base: bytes,
    candidate: bytes,
    policy: RevisionPolicy | None = None,
    *,
    parent: bytes | None = None,
    original: bytes | None = None,
    reference: bytes | None = None,
    verified: bool = False,
) -> RevisionEvidence:
    return verify_revision(
        reference=reference or base,
        baseline=base,
        parent=base if parent is None else parent,
        candidate=candidate,
        policy=policy,
        lock_images={"run-l:l": original} if original is not None else {},
        source_changed=True,
        structure_verified=verified,
    )


class VisualRevisionPixelTests(unittest.TestCase):
    def test_low_alpha_compares_integer_products_before_display_rounding(self) -> None:
        result = _compare(_png((0,), alpha=1), _png((1,), alpha=1))
        self.assertTrue(result.finishable)
        self.assertEqual(result.direct.changed_pixels, 1)
        self.assertEqual(result.direct.black_changed_pixels, 0)
        self.assertEqual(result.direct.white_changed_pixels, 0)
        self.assertEqual(result.direct.max_difference, 1 / 255)
        self.assertEqual(result.direct.bbox, (0, 0, 1, 1))

    def test_hidden_rgb_only_affects_raw_change_and_raw_lock(self) -> None:
        a, b = _png(alpha=0), _png((0, 255, 0, 0), alpha=0)
        lock = _lock(a)
        result = _compare(a, b, _policy(a, locks=(lock,)), original=a)
        self.assertEqual(result.direct.changed_pixels, 0)
        self.assertEqual(result.direct.raw_changed_pixels, 1)
        self.assertIsNone(result.direct.bbox)
        self.assertEqual(result.effect, "no_visual_effect")
        self.assertTrue(result.modifiable)
        self.assertFalse(result.finishable)
        self.assertEqual(result.locks[0].result, "passed")
        raw = lock.model_copy(update={"comparison": "raw", "channels": ("r",)})
        self.assertEqual(_compare(a, b, _policy(a, locks=(raw,)), original=a).effect, "lock_violation")

    def test_alpha_only_and_equal_mae_different_positions(self) -> None:
        alpha = _compare(_png(alpha=253), _png(alpha=254))
        self.assertEqual(alpha.direct.changed_pixels, 4)
        self.assertEqual(alpha.candidate_error.alpha_mae, 1)
        self.assertEqual(alpha.direct.max_difference, 1)
        moved = _compare(_png((0, 255, 0, 0)), _png((0, 0, 0, 255)), reference=_png())
        self.assertEqual(moved.direct.changed_pixels, 2)
        self.assertEqual(moved.direct.bbox, (1, 0, 4, 1))
        self.assertEqual(moved.baseline_error, moved.candidate_error)
        self.assertTrue(moved.finishable)

    def test_file_identity_does_not_replace_pixel_or_color_semantics(self) -> None:
        info = PngImagePlugin.PngInfo()
        info.add_text("extra", "different encoder")
        result = _compare(_png(), _png(info=info))
        self.assertNotEqual(result.digests["baseline"], result.digests["candidate"])
        self.assertEqual(result.effect, "no_visual_effect")
        self.assertFalse(result.finishable)
        info.add(b"gAMA", (45000).to_bytes(4))
        self.assertEqual(_compare(_png(), _png(info=info)).effect, "unverifiable_material")

    def test_hard_lock_has_no_local_exemption_with_single_or_union_overlap(self) -> None:
        original = _png()
        candidate = _png((0, 10, 0, 0))
        for regions in ((_LEFT,), (_FULL,), (_LEFT, _RIGHT)):
            target = RevisionTarget(key="blue", regions=regions, reliable=True, coverage="complete")
            with self.subTest(regions=regions):
                result = _compare(original, candidate, _policy(original, target, locks=(_lock(original),)), original=original)
                self.assertEqual(result.effect, "lock_violation")
                self.assertFalse(result.modifiable)
                self.assertFalse(result.finishable)
                self.assertEqual(result.locks[0].maximum, 10)

    def test_cumulative_lock_does_not_drift_after_rebinding_round_baseline(self) -> None:
        original = _png()
        parent, candidate = _png((0, 4, 0, 0)), _png((0, 8, 0, 0))
        lock = _lock(original, tolerance=0.02)
        first = _compare(original, parent, _policy(original, locks=(lock,)), original=original)
        self.assertTrue(first.finishable)
        for start in (original, parent):
            second = _compare(start, candidate, _policy(start, locks=(lock,)), parent=parent, original=original)
            self.assertEqual(second.direct.max_difference, 4)
            self.assertEqual(second.locks[0].maximum, 8)
            self.assertEqual(second.effect, "lock_violation")
        exact_limit = _lock(original, tolerance=8 / 255)
        self.assertTrue(_compare(original, candidate, _policy(original, locks=(exact_limit,)), original=original).finishable)

    def test_unknown_materials_never_authorize_a_candidate(self) -> None:
        original = _png()
        candidate = _png((0, 1, 0, 0))
        policy = _policy(original, locks=(_lock(original),))
        for missing in (None, candidate, b"non-png"):
            result = _compare(original, candidate, policy, original=missing)
            self.assertEqual(result.effect, "lock_unverified")
            self.assertFalse(result.modifiable)
            self.assertFalse(result.finishable)
        for result in (
            _compare(candidate, candidate, policy, original=original),
            _compare(original, b"invalid"),
            _compare(original, candidate, parent=b"invalid"),
            _compare(original, _png((1,))),
        ):
            self.assertEqual(result.effect, "unverifiable_material")
            self.assertFalse(result.modifiable)
            self.assertFalse(result.finishable)

    def test_first_frame_and_reverting_to_start_have_distinct_eligibility(self) -> None:
        base = _png()
        middle = _png((0, 1, 0, 0))
        first = verify_revision(reference=base, baseline=None, parent=None, candidate=base, policy=None, lock_images={})
        self.assertTrue(first.modifiable and first.finishable)
        self.assertEqual(first.effect, "first_frame")
        for candidate in (base, middle):
            result = _compare(base, candidate, parent=middle)
            self.assertTrue(result.modifiable)
            self.assertFalse(result.finishable)
            self.assertEqual(result.effect, "no_visual_effect")
            self.assertEqual(result.direct.changed_pixels + result.cumulative.changed_pixels, 1)

    def test_target_no_change_partially_changed_and_missing_scope(self) -> None:
        base, candidate = _png(), _png((0, 0, 0, 1))
        blue = RevisionTarget(key="blue", regions=(_LEFT,), reliable=True, coverage="complete")
        green = RevisionTarget(key="green", regions=(_RIGHT,), reliable=True, coverage="complete")
        missing = RevisionTarget(key="unknown")
        outside = _compare(base, candidate, _policy(base, blue))
        self.assertEqual(outside.effect, "no_target_effect")
        self.assertFalse(outside.finishable)
        self.assertEqual(outside.cumulative.outside_target_changed_pixels, 1)
        partial = _compare(base, candidate, _policy(base, blue, green))
        self.assertEqual(partial.effect, "partial_change")
        self.assertTrue(partial.finishable)
        self.assertEqual(partial.pending_targets, ("blue",))
        self.assertEqual(partial.cumulative.target_changed_pixels, {"blue": 0, "green": 1})
        unknown = _compare(base, candidate, _policy(base, blue, missing))
        self.assertEqual(unknown.effect, "unverified_target")
        self.assertTrue(unknown.finishable)
        self.assertEqual(unknown.pending_targets, ("blue", "unknown"))
        self.assertIsNone(unknown.cumulative.target_changed_pixels["unknown"])
        self.assertEqual(unknown.target_effects["unknown"].change, "unknown")
        self.assertEqual(unknown.target_effects["blue"].change, "unchanged")

    def test_target_union_is_not_double_counted_and_never_proves_visual_success(self) -> None:
        base, candidate = _png(), _png((0, 12, 0, 3))
        target = RevisionTarget(key="blue", regions=(_LEFT, _MIDDLE), reliable=True, coverage="complete")
        result = _compare(base, candidate, _policy(base, target))
        self.assertEqual(result.effect, "target_changed")
        self.assertEqual(result.target_effects["blue"].change, "changed")
        self.assertEqual(result.target_effects["blue"].visual, "pending_review")
        self.assertEqual(result.direct.target_changed_pixels, {"blue": 1})
        self.assertEqual(result.direct.outside_target_changed_pixels, 1)
        self.assertEqual(result.direct.outside_impact_changed_pixels, 1)
        self.assertEqual(result.direct.soft_changed_pixels, (1,))
        self.assertEqual(result.candidate_error.targets["blue"].white_rgb_mae, 12 / 9)
        self.assertEqual(result, RevisionEvidence.model_validate_json(result.model_dump_json()))

    def test_structure_only_requires_predeclared_and_independently_verified_purpose(self) -> None:
        base = _png()
        policy = _policy(base, purpose="提取可调参数")
        self.assertFalse(_compare(base, base, policy).finishable)
        changed = _png((0, 1, 0, 0))
        self.assertTrue(_compare(base, base, policy, verified=True).finishable)
        self.assertTrue(_compare(base, base, policy, parent=changed, verified=True).finishable)
        self.assertFalse(_compare(base, changed, policy, verified=True).finishable)
        self.assertFalse(_compare(base, base, _policy(base), verified=True).finishable)

    def test_incomplete_windows_preserve_counts_without_asserting_complete_coverage(self) -> None:
        base, candidate = _png(), _png((0, 0, 0, 1))
        complete = RevisionTarget(key="complete", regions=(_LEFT,), reliable=True, coverage="complete")
        partial = RevisionTarget(key="aperture", regions=(_LEFT,), reliable=True, coverage="partial")
        legacy = RevisionTarget(key="old", regions=(_LEFT,), reliable=True)
        for target in (partial, legacy):
            with self.subTest(target=target):
                evidence = _compare(base, candidate, _policy(base, complete, target))
                self.assertEqual(evidence.effect, "unverified_target")
                self.assertTrue(evidence.finishable)
                self.assertEqual(evidence.pending_targets, (complete.key, target.key))
                self.assertEqual(evidence.cumulative.target_changed_pixels, {complete.key: 0, target.key: 0})
                self.assertEqual(evidence.cumulative.outside_target_changed_pixels, 1)
                self.assertEqual(evidence.target_effects[target.key].visual, "insufficient_evidence")
        self.assertFalse(_compare(base, candidate, _policy(base, complete, complete.model_copy(update={"key": "edge"}))).finishable)

    def test_same_pixels_do_not_verify_two_attributes(self) -> None:
        base = _png()
        edge = RevisionTarget(key="edge", regions=(_LEFT,), reliable=True, coverage="complete")
        hole = edge.model_copy(update={"key": "hole"})
        result = _compare(base, _png((8, 0, 0, 1)), _policy(base, edge, hole))
        self.assertEqual(result.cumulative.target_changed_pixels, {"edge": 1, "hole": 1})
        self.assertEqual(result.cumulative.target_union_changed_pixels, 1)
        self.assertEqual(result.cumulative.outside_target_changed_pixels, 1)
        for item in result.target_effects.values():
            self.assertFalse(item.attribute_measured)
            self.assertIsNone(item.satisfied)
            self.assertEqual(item.source, "pixel_window")
        summary = result.summary()
        self.assertEqual(summary["candidate_error"]["alpha_mae"], 0)
        self.assertEqual(summary["direct"]["bbox"], [0, 0, 4, 1])
        self.assertEqual(summary["cumulative"]["soft_changed_pixels"], [0])
