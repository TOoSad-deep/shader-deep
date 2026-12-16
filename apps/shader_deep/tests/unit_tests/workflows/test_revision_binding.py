"""用真实工作流门禁和报告验证整图修订的原件、变化与跨轮保护."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from shader_deep.agents.generation.options import GenerationOptions
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import LockRequest, RevisionRequest
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.workflows.numeric_revision import _publish, seal_numeric_output
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options
from shader_deep.workflows.review import run_workflow_review
from tests.unit_tests.fixtures._revision_receipt import sealed_output
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture as _save
from tests.unit_tests.workflows import test_optimization_workflow as fixture

if TYPE_CHECKING:
    from shader_deep.workflows.numeric_revision import NumericRevision, RevisionInput
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState

_LOCK = PixelRegion(left=0, top=0, right=2, bottom=2)
_GENERATE = "shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning"
_NUMERIC = "shader_deep.workflows.optimization_workflow.revisions.run_numeric_revision"
_REVIEW = "shader_deep.workflows.optimization_workflow.candidates.run_workflow_review"
_CHOICE = GateBDecision(action="reroute", reason="检查后圆填充", route="code_structure")


class RevisionBindingTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    @staticmethod
    def _without_vista(ready: WorkflowState, time: float) -> WorkflowState:
        candidate = ready.current_candidate.model_copy(
            update={"time": time, "vista_record": None, "selected_receipt_sha256": None, "generation_operation_id": None}
        )
        return _save(ready.model_copy(update={"current_candidate": candidate, "best_candidate": candidate, "candidates": (candidate,)}))

    def test_frame_conflict_rejected_before_round_or_request(self) -> None:
        state = self._without_vista(self.fixture._generate_unparameterized_scene(), 3.0)
        with patch(_GENERATE) as generate, patch(_REVIEW) as review, self.assertRaisesRegex(ValueError, "实际时刻"):
            advance_workflow(Path(state.directory), approved(state, _CHOICE))
        generate.assert_not_called()
        review.assert_not_called()
        self.assertEqual(read_workflow(Path(state.directory)), state)

    def test_missing_independent_time_allows_reference_only(self) -> None:
        with patch(_REVIEW, side_effect=lambda *args, **kwargs: run_workflow_review(*args, **{**kwargs, "rendered_time": None})):
            ready = self.fixture._generate_unparameterized_scene()
        state = self._without_vista(ready, 1.25)
        root = Path(state.directory)
        choice = _CHOICE.model_copy(update={"revision_request": RevisionRequest(hard_locks=(LockRequest(region=_LOCK),))})
        with self.assertRaisesRegex(ValueError, "仅能作参考"):
            advance_workflow(root, approved(state, choice))
        self.assertEqual(read_workflow(root), state)
        with patch(_GENERATE, side_effect=self.fixture.generate) as generate:
            advance_workflow(root, approved(state, _CHOICE))
        self.assertFalse(generate.call_args.kwargs["revision_policy"].editable)

    def test_unknown_target_or_unauthorized_unlock_does_not_spend_a_round(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        # 人只确认了原稿和版本, 没有确认改锁所需的范围及旧锁摘要.
        decision = GateBDecision(
            action="reroute",
            route="code_structure",
            reason="检查后圆填充",
            run_id=root.name,
            expected_revision=ready.revision,
            candidate_id=ready.current_candidate.id,
        )
        for request, message in (
            (RevisionRequest(target_keys=("fake",)), "目标 fake 不能唯一定位"),
            (RevisionRequest(replace_locks=True), "旧锁集合摘要"),
        ):
            with self.subTest(request=request), patch(_GENERATE) as generate, self.assertRaisesRegex(ValueError, message):
                advance_workflow(root, decision.model_copy(update={"revision_request": request}))
            generate.assert_not_called()
            self.assertEqual(read_workflow(root), ready)

    def test_selection_cannot_bypass_zero_change_even_with_a_new_code_file(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        duplicate = self.fixture.generate(self.fixture.fixture, options=GenerationOptions(output_dir=root / "generation", time=ready.time))

        def generate(_plan: Path, **kwargs: object) -> object:
            return sealed_output(duplicate, self.fixture.reference, kwargs)

        with patch(_GENERATE, side_effect=generate), patch(_REVIEW) as review:
            result = advance_workflow(root, approved(ready, _CHOICE))
        review.assert_not_called()
        self.assertIn("no_visual_effect", result.reason)
        self.assertEqual(result.current_candidate, ready.current_candidate)
        self.assertEqual(result.candidates, ready.candidates)

    def test_generation_arm_is_frozen_at_creation(self) -> None:
        with patch.dict("os.environ", {"SHADER_DEEP_REVISION_PATCH": "0"}):
            ready = self.fixture.generate_one()
        with patch(_GENERATE, side_effect=self.fixture.generate) as generate:
            result = advance_workflow(Path(ready.directory), approved(ready, _CHOICE))
        policy = generate.call_args.kwargs["revision_policy"]
        self.assertTrue(policy.editable)
        self.assertFalse(policy.allow_revision_patch)
        self.assertEqual(result.revision_policy, policy)

    @staticmethod
    def _numeric(source: RevisionInput, _reference: bytes, *, output_dir: Path, **_kwargs: object) -> NumericRevision:
        directory = create_run_directory(output_dir)
        with Image.open(io.BytesIO(source.preview)) as image, io.BytesIO() as data:
            red, green, blue, alpha = image.getpixel((0, 0))
            image.putpixel((0, 0), (red + 4, green, blue, alpha))
            image.save(data, "PNG")
            png = data.getvalue()
        output = _publish(
            directory,
            source.candidate,
            source.glsl,
            png,
            source.parameters,
            {"status": "improved", "start_error": 0.2, "end_error": 0.1},
            source.time,
        )

        return seal_numeric_output(output, source, _reference, _kwargs["revision_policy"], _kwargs["lock_images"])

    def test_numeric_winner_and_later_round_remain_bound_to_the_original_lock(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        request = RevisionRequest(hard_locks=(LockRequest(region=_LOCK, comparison="raw", tolerance=0.02),))
        choice = GateBDecision(action="reroute", route="numeric_tuning", parameter_names=("u_gain",), reason="尝试调整", target_region=_LOCK)
        with patch(_NUMERIC, side_effect=self._numeric):
            first = advance_workflow(root, approved(ready, choice.model_copy(update={"revision_request": request})))
            self.assertEqual(first.revision_status, "reviewed", first.reason)
            self.assertNotEqual(first.current_candidate.id, ready.current_candidate.id)
            pair = workflow_gate_options(first)["revision_pair"]
            self.assertEqual(pair["evidence"]["cumulative"]["changed_pixels"], 1)
            self.assertEqual(pair["evidence"]["locks"][0]["maximum"], 4)
            with patch(_REVIEW) as review:
                second = advance_workflow(root, approved(first, choice))
            review.assert_not_called()
        self.assertEqual(second.current_candidate.id, first.current_candidate.id)
        self.assertEqual(second.revision_policy.locks[0].candidate_id, ready.current_candidate.id)
        self.assertEqual(second.revision_status, "failed")
        self.assertIn("lock_violation", second.reason)
        self.assertEqual(second.remaining_model_calls, first.remaining_model_calls)
        receipts = [json.loads(path.read_bytes()) for path in (root / "revisions").glob("run-*/run.json")]
        failures = [row for run in receipts for row in run["revision_evidence"].values() if not row["finishable"]]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["locks"][0]["maximum"], 8)

    def test_exit_immediately_after_publication_recovers_only_the_reserved_report(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        decision = _CHOICE.model_copy(update={"expected_revision": ready.revision})
        with (
            patch("shader_deep.workflows.optimization_workflow.candidates.record_publication", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            advance_workflow(root, approved(ready, decision))
        pending = read_workflow(root)
        self.assertIsNone(pending.revision_operation.report_path)
        folder = root / pending.revision_operation.review_attempt_path
        self.assertEqual(len(list(folder.glob("run-*/report/manifest.json"))), 1)
        with patch(_GENERATE) as generate, patch(_REVIEW) as review:
            recovered = advance_workflow(root, approved(ready, decision))
        generate.assert_not_called()
        review.assert_not_called()
        self.assertEqual(recovered.current_candidate.id, pending.pending_review_candidate_id)
        self.assertEqual(recovered.revision_status, "reviewed")
        self.assertEqual(recovered.remaining_model_calls, pending.remaining_model_calls)
        self.assertTrue((root / recovered.current_candidate.review_path).is_relative_to(folder))
