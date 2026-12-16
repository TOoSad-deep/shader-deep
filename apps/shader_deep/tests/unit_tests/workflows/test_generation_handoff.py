"""检查完整有效的生成回执是否属于门禁实际批准的同一份输入."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.revision_receipt import seal_receipt, verify_handoff
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.generation_comparison import run_planning_generation_comparison
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow,
    advance_workflow_stage,
    read_workflow,
    start_workflow,
    submit_workflow_decision,
    workflow_actions,
)
from shader_deep.workflows.optimization_workflow.candidates import candidate_ineligibility
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.workflows import test_optimization_workflow as fixture

if TYPE_CHECKING:
    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.domain.generation_comparison import PlanningGenerationComparison
    from shader_deep.domain.generation_options import GenerationOptions
    from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
    from shader_deep.workflows.optimization_workflow import WorkflowState

_GENERATE = "shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning"
_REVIEW = "shader_deep.workflows.optimization_workflow.candidates.run_workflow_review"
_COMPARE = "shader_deep.workflows.generation_comparison"
_SCENE = GateADecision(action="generate_scene", sketch_id="S1")
_COMPARE_CHOICE = GateADecision.model_validate(
    {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
)


class GenerationHandoffTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fault = ""

    def _start(self) -> WorkflowState:
        return start_workflow(self.fixture.reference, fixture._REQUEST, output_dir=self.fixture.root / "runs")

    def _mismatched(self, path: Path, *, options: GenerationOptions, **kwargs: object) -> GenerationOutcome:
        (expected,) = options.handoffs
        if self.fault == "reference":
            wrong = self.fixture.root / "wrong.png"
            with Image.new("RGBA", options.frame[:2], (5, 12, 16, 255)) as image:
                image.save(wrong)
            with patch.object(self.fixture, "reference", wrong):
                outcome = self.fixture.generate(path, options=options, **kwargs)
        else:
            if self.fault == "frame":
                options = replace(options, time=options.time + 1)
            elif self.fault == "alternative":
                kwargs["alternative_index"] = 0
            elif self.fault == "planning":
                kwargs["expected_planning_sha256"] = "b" * 64
            else:
                options = replace(options, handoffs=(replace(expected, **{self.fault: "c" * 64}),))
            outcome = self.fixture.generate(path, options=options, **kwargs)
        # 整份原件与它自己的摘要正确, 只有与门禁授权比较时才会发现冲突.
        verify_handoff(outcome.run_dir, outcome.selected_candidate, outcome.selected_receipt_sha256)
        return outcome

    def test_self_consistent_wrong_input_is_not_registered_or_reviewed(self) -> None:
        for fault in ("reference", "alternative", "frame", "planning", "criteria_sha256", "operation_id", "observation_sha256", "workflow_id"):
            self.fault = fault
            start = self._start()
            root = Path(start.directory)
            with self.subTest(fault=fault), patch(_GENERATE, side_effect=self._mismatched), patch(_REVIEW) as review:
                result = advance_workflow(root, approved(start, _SCENE))
                review.assert_not_called()
                self.assertIn("选稿交接", result.reason)
                self.assertFalse(result.candidates)
                self.assertIsNone(result.current_candidate)
                self.assertNotIn("accept", workflow_actions(read_workflow(root)))
                self.assertFalse((root / "delivery").exists())

    def test_stepped_generation_uses_the_original_gate_after_restart(self) -> None:
        start = self._start()
        root = Path(start.directory)
        submit_workflow_decision(root, approved(start, _SCENE))
        frozen = read_workflow(root)
        self.fault = "alternative"
        with patch(_GENERATE, side_effect=self._mismatched), patch(_REVIEW) as review:
            result = advance_workflow_stage(root, "generate_shader", expected_revision=frozen.revision)
        review.assert_not_called()
        self.assertFalse(result.candidates)
        self.assertEqual(result.pending_stage, "gate_b")
        self.assertIn("选稿交接", result.reason)

    def test_wrong_alternative_isolated_before_parallel_review(self) -> None:
        def generate(*args: object, inputs: CapturedPlanningInputs, **kwargs: object) -> GenerationOutcome:
            if inputs.binding.alternative is not None:
                inputs = replace(inputs, binding=replace(inputs.binding, alternative=None))
            return self.fixture.compared_render(*args, inputs=inputs, **kwargs)

        start = self._start()
        root = Path(start.directory)
        with (
            patch(f"{_COMPARE}._run_session", side_effect=generate),
            patch(f"{_COMPARE}.build_model", return_value=SimpleNamespace(model_name="offline")),
            patch("shader_deep.workflows.review.entry._invoke", side_effect=self.fixture.accept_checks) as review,
        ):
            result = advance_workflow(root, approved(start, _COMPARE_CHOICE))
        self.assertEqual(review.call_count, 1)
        (candidate,) = result.candidates
        self.assertIsNone(candidate.alternative_index)
        self.assertEqual(result.comparison_candidate_ids, (candidate.id,))
        items = json.loads((root / result.comparison_path).read_bytes())["items"]
        self.assertIn("交接失败", items[1]["error"])
        self.assertIsNone(items[1]["review_report_dir"])

    def test_whole_reviewed_run_cannot_be_relabelled_as_its_sibling(self) -> None:
        def swap(*args: object, **kwargs: object) -> PlanningGenerationComparison:
            result = run_planning_generation_comparison(*args, **kwargs)
            left, right = result.items
            self.assertTrue(left.review_report_dir and right.review_report_dir)
            return replace(result, items=(replace(right, plan=left.plan), replace(left, plan=right.plan)))

        start = self._start()
        root = Path(start.directory)
        with (
            patch(f"{_COMPARE}._run_session", side_effect=self.fixture.compared_render),
            patch(f"{_COMPARE}.build_model", return_value=SimpleNamespace(model_name="offline")),
            patch("shader_deep.workflows.optimization_workflow.comparison.run_planning_generation_comparison", side_effect=swap),
        ):
            result = advance_workflow(root, approved(start, _COMPARE_CHOICE))
        self.assertFalse(result.candidates)
        self.assertFalse(result.comparison_candidate_ids)
        self.assertIsNone(result.best_candidate)
        self.assertNotIn("select_comparison", workflow_actions(read_workflow(root)))

    def test_committed_archive_rejects_conflicting_registration_before_delivery(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        for change in ({"alternative_index": 0}, {"generation_operation_id": "generation:2"}, {"time": 3.0}, {"selected_receipt_sha256": None}):
            with self.subTest(change=change):
                copy = ready.current_candidate.model_copy(update=change)
                self.assertIsNotNone(candidate_ineligibility(ready, copy))
        copy = ready.current_candidate.model_copy(update={"generation_operation_id": "generation:2"})
        changed = save_fixture(ready.model_copy(update={"current_candidate": copy, "candidates": (copy,), "best_candidate": copy}))
        reloaded = read_workflow(root)
        self.assertNotIn("accept", workflow_actions(reloaded))
        with self.assertRaises(ValueError):
            advance_workflow(root, approved(changed, GateBDecision(action="accept")))
        self.assertFalse((root / "delivery").exists())

    def test_conflicting_pending_operation_cannot_recover_an_already_published_review(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        choice = approved(ready, GateBDecision(action="reroute", route="code_structure", reason="重绘色带"))

        def interrupt(path: Path) -> object:
            if path != root / ready.current_candidate.review_path:
                raise KeyboardInterrupt
            return read_review_package(path)

        with (
            patch("shader_deep.workflows.optimization_workflow.candidates.read_review_package", side_effect=interrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            advance_workflow(root, choice)
        pending = read_workflow(root)
        self.assertTrue((root / pending.revision_operation.report_path / "manifest.json").is_file())
        baseline, candidate = pending.candidates
        conflict = candidate.model_copy(update={"generation_operation_id": "other-operation"})
        save_fixture(pending.model_copy(update={"candidates": (baseline, conflict)}))
        with patch(_REVIEW) as review, patch(_GENERATE) as generate:
            recovered = advance_workflow(root, choice)
        review.assert_not_called()
        generate.assert_not_called()
        self.assertEqual(recovered.current_candidate, baseline)
        self.assertEqual(recovered.revision_status, "unreviewed")
        self.assertIn("选稿来源", recovered.reason)
        self.assertIsNone(recovered.candidates[-1].review_path)
        self.assertEqual(recovered.remaining_model_calls, pending.remaining_model_calls)

    def test_old_receipt_can_be_read_but_conflicting_legacy_capture_is_rejected(self) -> None:
        ready = self.fixture.generate_one()
        candidate = ready.current_candidate
        run = Path(ready.directory) / candidate.run_path
        snapshot = json.loads((run / "run.json").read_bytes())
        record = snapshot["revision_evidence"][candidate.native_id]
        record.pop("generation")
        original, digest = seal_receipt(run, record, None, provenance=record["provenance"])
        snapshot["revision_evidence"][candidate.native_id] = original
        snapshot["inputs"] = {"planning": {"sketch_id": "S1", "alternative_index": None}}
        write_snapshot(run / "run.json", snapshot)
        archived = candidate.model_copy(update={"selected_receipt_sha256": digest, "generation_operation_id": None})
        self.assertIsNone(candidate_ineligibility(ready, archived))
        snapshot["inputs"]["planning"]["alternative_index"] = 0
        write_snapshot(run / "run.json", snapshot)
        self.assertIsNotNone(candidate_ineligibility(ready, archived))
        snapshot["inputs"]["planning"]["alternative_index"] = None
        record["digests"]["reference"] = "d" * 64
        wrong, wrong_digest = seal_receipt(run, record, None, provenance=record["provenance"])
        snapshot["revision_evidence"][candidate.native_id] = wrong
        write_snapshot(run / "run.json", snapshot)
        conflict = archived.model_copy(update={"selected_receipt_sha256": wrong_digest})
        self.assertIsNotNone(candidate_ineligibility(ready, conflict))
