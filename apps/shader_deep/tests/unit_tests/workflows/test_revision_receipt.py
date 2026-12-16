"""A13 交接间隙与回读反例, 使用真实工作流及本地 PNG 替身."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import LockRequest, RevisionRequest
from shader_deep.imaging.visual_revision import verify_revision
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.infrastructure.storage.revision_receipt import parent_artifacts, seal_receipt, verify_handoff
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.optimization.uniforms import OptimizationResult, TurningPoint
from shader_deep.workflows.numeric_revision import _publish, run_numeric_revision, seal_numeric_output
from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision, advance_workflow, read_workflow, start_workflow
from shader_deep.workflows.optimization_workflow.candidates import candidate_ineligibility
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options
from shader_deep.workflows.optimization_workflow.revision_binding import verify_numeric_output
from shader_deep.workflows.optimization_workflow.revision_state import begin_revision
from shader_deep.workflows.optimization_workflow.revisions import _revision_input
from shader_deep.workflows.optimization_workflow.stages import _Context
from shader_deep.workflows.optimization_workflow.visual_decision import verify_pixel_receipt
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture

if TYPE_CHECKING:
    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState

_GENERATE = "shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning"
_REVIEW = "shader_deep.workflows.optimization_workflow.candidates.run_workflow_review"


class ReceiptTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.tamper = ""

    def _generate(self, path: Path, *, options: GenerationOptions, **kwargs: object) -> GenerationOutcome:
        result = self.fixture.generate(path, options=options, **kwargs)
        directory, candidate = result.run_dir, result.selected_candidate
        previous, policy = kwargs["revision_candidate"], kwargs["revision_policy"]
        code, preview = directory / "parent.glsl", directory / "parent.png"
        code.write_text("void mainImage(out vec4 c, in vec2 p){c=vec4(1.0);}")
        with Image.open(candidate.preview_path) as image:
            image.putpixel((1, 1), (12, 4, 3, 255))
            image.save(preview)
        parent = CandidateRecord(id="P", task_id="G1", code_path=str(code), preview_path=str(preview))
        identity = {
            "code_sha256": hashlib.sha256(code.read_bytes()).hexdigest(),
            "preview_sha256": hashlib.sha256(preview.read_bytes()).hexdigest(),
            "render_record_sha256": None,
        }
        pixels = verify_revision(
            reference=self.fixture.reference.read_bytes(),
            baseline=Path(previous.preview_path).read_bytes(),
            parent=preview.read_bytes(),
            candidate=Path(candidate.preview_path).read_bytes(),
            policy=policy,
            lock_images={},
            source_changed=True,
        )
        snapshot = json.loads((directory / "run.json").read_bytes())
        original = snapshot["revision_evidence"][candidate.id]
        row = {**original, **pixels.model_dump(mode="json"), "parent_id": parent.id}
        if self.tamper == "wrong_measurement":
            row["direct"]["changed_pixels"] += 1
        payload, digest = seal_receipt(
            directory, row, policy, parents=(parent_artifacts(directory, parent, identity),), provenance=original["provenance"]
        )
        if self.tamper == "both_copies":
            payload["cumulative"]["changed_pixels"] = 0
            write_snapshot(directory / f"receipt-{digest}.json", payload)
        if self.tamper == "source":
            code.write_text("// unchanged pixels\n" + code.read_text())
        if self.tamper == "parameters":
            record = Path(candidate.render_record_path)
            record.write_text(record.read_text().replace("0.75", "0.76"))
        if self.tamper == "candidate":
            source = Path(candidate.code_path)
            source.write_text("// replaced\n" + source.read_text())
        write_snapshot(directory / "run.json", {**snapshot, "revision_evidence": {candidate.id: payload}})
        return replace(result, selected_receipt_sha256=digest if self.tamper != "missing" else None)

    def _revise(self, ready: WorkflowState) -> WorkflowState:
        directory = Path(ready.directory)
        choice = GateBDecision(
            action="reroute",
            route="code_structure",
            reason="重新定位色带",
            run_id=directory.name,
            expected_revision=ready.revision,
            candidate_id=ready.current_candidate.id,
        )
        with patch(_GENERATE, side_effect=self._generate):
            return advance_workflow(directory, choice)

    def test_actual_parent_and_cumulative_are_independent_and_policy_is_bound(self) -> None:
        state = self._revise(self.fixture.generate_one())
        self.assertEqual(state.revision_status, "reviewed", state.reason)
        baseline, candidate = state.candidates
        path = Path(state.directory) / candidate.run_path
        row = json.loads((path / "run.json").read_bytes())["revision_evidence"][candidate.native_id]
        receipt = verify_pixel_receipt(state, baseline, candidate, row)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.direct.changed_pixels, 1)
        self.assertGreater(receipt.cumulative.changed_pixels, 1)
        altered = state.revision_policy.model_copy(update={"allow_revision_patch": False})
        self.assertIsNone(verify_pixel_receipt(state.model_copy(update={"revision_policy": altered}), baseline, candidate, row))
        row["direct"]["changed_pixels"] += 1
        self.assertIsNone(verify_pixel_receipt(state, baseline, candidate, row))
        (path / "parent.glsl").write_text("different")
        original = json.loads((path / "run.json").read_bytes())["revision_evidence"][candidate.native_id]
        self.assertIsNone(verify_pixel_receipt(state, baseline, candidate, original))

    def test_corrupt_handoff_stops_before_registration_and_keeps_reviewed_baseline(self) -> None:
        for tamper in ("source", "candidate", "parameters", "both_copies", "wrong_measurement", "missing"):
            self.tamper = tamper
            with self.subTest(tamper=tamper):
                ready = self.fixture.generate_one()
                with patch(_REVIEW) as review:
                    result = self._revise(ready)
                review.assert_not_called()
                self.assertEqual(result.revision_status, "failed", result.reason)
                self.assertEqual(result.current_candidate, ready.current_candidate)
                self.assertEqual(result.candidates, ready.candidates)

    def test_optimizer_binds_winner_and_turning_point_before_workflow_reads_either(self) -> None:
        state = self.fixture.generate_one()
        context = _Context(state)
        baseline = state.current_candidate
        source = _revision_input(context, baseline)
        choice = GateBDecision(
            action="reroute",
            route="numeric_tuning",
            reason="校正亮度",
            parameter_names=("u_gain",),
            run_id=context.directory.name,
            expected_revision=state.revision,
            candidate_id=baseline.id,
        )
        begin_revision(context, baseline, choice, route="numeric_tuning")
        policy = context.state.revision_policy
        with Image.open(BytesIO(source.preview)) as image, BytesIO() as data:
            image.putpixel((1, 1), (12, 4, 3, 255))
            image.save(data, "PNG")
            png = data.getvalue()
        point = TurningPoint(2, 0.15, {"u_gain": 0.65}, png)
        winner = OptimizationResult("improved", {"u_gain": 0.6}, 0.2, 0.1, 0.1, 3, (), 0, source.preview, png, (point,))
        reference = context.reference().read_bytes()
        arguments = {"output_dir": context.directory / "revisions", "width": state.width, "height": state.height, "parameter_names": ("u_gain",)}
        with (
            patch("shader_deep.workflows.numeric_revision.WebGL2Renderer") as renderer,
            patch("shader_deep.workflows.numeric_revision.optimize_uniforms", return_value=winner),
        ):
            with self.assertRaises(ValueError):
                run_numeric_revision(source, reference, revision_policy=policy.model_copy(update={"editable": False}), **arguments)
            with self.assertRaises(ValueError):
                run_numeric_revision(source, reference, lock_images={baseline.id: source.preview}, **arguments)
            renderer.assert_not_called()
            output = run_numeric_revision(source, reference, revision_policy=policy, **arguments)
        self.assertEqual(len(output.receipt_digests), 2)
        self.assertIsNotNone(output.selected_receipt_sha256)
        self.assertIsNone(verify_numeric_output(context, source, reference, output))
        altered = replace(output, diagnostics={**output.diagnostics, "end_error": 0.0})
        self.assertIsNotNone(verify_numeric_output(context, source, reference, altered))
        self.assertIsNotNone(verify_numeric_output(context, source, reference, replace(output, turning_points=())))
        verify_handoff(output.run_dir, output.candidate, output.selected_receipt_sha256)
        diagnostics = output.run_dir / "revision.json"
        original = diagnostics.read_bytes()
        diagnostics.write_text(json.dumps({**json.loads(original), "end_error": 0.0}))
        self.assertIsNotNone(verify_numeric_output(context, source, reference, output))
        with self.assertRaises(ValueError):
            verify_handoff(output.run_dir, output.candidate, output.selected_receipt_sha256)
        diagnostics.write_bytes(original)
        record = Path(output.turning_points[0].render_record_path)
        record.write_text(record.read_text().replace("0.65", "0.66"))
        self.assertIsNotNone(verify_numeric_output(context, source, reference, output))

    def test_numeric_rejects_valid_but_different_uniform_before_seal(self) -> None:
        state = self.fixture.generate_one()
        context = _Context(state)
        baseline = state.current_candidate
        source = _revision_input(context, baseline)
        choice = GateBDecision(
            action="reroute",
            route="numeric_tuning",
            reason="校正亮度",
            parameter_names=("u_gain",),
            run_id=context.directory.name,
            expected_revision=state.revision,
            candidate_id=baseline.id,
        )
        begin_revision(context, baseline, choice, route="numeric_tuning")
        policy = context.state.revision_policy
        reference = context.reference().read_bytes()
        for changed in ("winner", "point", "png"):
            with self.subTest(changed=changed):
                directory = context.directory / f"run-{changed}"
                directory.mkdir()
                point = TurningPoint(2, 0.15, {"u_gain": 0.65}, source.preview)
                output = _publish(
                    directory,
                    source.candidate,
                    source.glsl,
                    source.preview,
                    replace(source.parameters, uniforms={"u_gain": 0.6}),
                    {"status": "improved", "start_error": 0.2, "end_error": 0.1},
                    source.time,
                    (point,),
                )
                record = output.turning_points[0] if changed == "point" else output.candidate
                if changed == "png":
                    path = Path(record.preview_path)
                    with Image.open(path) as image:
                        image.putpixel((1, 1), (0, 0, 0, 255))
                        image.save(path)
                else:
                    path = Path(record.render_record_path)
                    contents = json.loads(path.read_bytes())
                    contents["render"]["uniforms"]["u_gain"] = 0.61
                    write_snapshot(path, contents)
                with self.assertRaisesRegex(ValueError, "发布后"):
                    seal_numeric_output(output, source, reference, policy, {})
                self.assertFalse((directory / "run.json").exists())

    def test_publisher_compares_sidecar_with_original_uniform_values(self) -> None:
        state = self.fixture.generate_one()
        context = _Context(state)
        source = _revision_input(context, state.current_candidate)
        directory = context.directory / "run-changed"
        directory.mkdir()
        save = CandidateParameters.save

        def swapped(params: CandidateParameters, record: Path, code: Path, preview: Path, *, time: float) -> None:
            save(replace(params, uniforms={"u_gain": 0.61}), record, code, preview, time=time)

        with patch.object(CandidateParameters, "save", swapped), self.assertRaisesRegex(ValueError, "实参与实际渲染不一致"):
            _publish(
                directory,
                source.candidate,
                source.glsl,
                source.preview,
                replace(source.parameters, uniforms={"u_gain": 0.6}),
                {"status": "improved", "start_error": 0.2, "end_error": 0.1},
                source.time,
            )
        self.assertFalse((directory / "revision.json").exists())

    def test_unsealed_initial_frame_cannot_be_reviewed_even_when_file_is_valid(self) -> None:
        start = start_workflow(self.fixture.reference, fixture._REQUEST, output_dir=self.fixture.root / "runs")

        def unsealed(*args: object, **kwargs: object) -> GenerationOutcome:
            result = self.fixture.generate(*args, **kwargs)
            self.assertTrue(result.selected_receipt_sha256)
            return replace(result, selected_receipt_sha256=None)

        with patch(_GENERATE, side_effect=unsealed), patch(_REVIEW) as review:
            result = advance_workflow(Path(start.directory), approved(start, GateADecision(action="generate_scene", sketch_id="S1")))
        review.assert_not_called()
        self.assertEqual(result.candidates, ())
        self.assertIsNone(result.current_candidate)
        self.assertIn("缺少选稿来源摘要", result.reason)

    def test_manual_rollback_rechecks_actual_external_parent_after_other_round(self) -> None:
        ready = self.fixture.generate_one()
        root = Path(ready.directory)
        choice = GateBDecision(action="reroute", route="code_structure", reason="变更色带")
        second = advance_workflow(root, approved(ready, choice))
        third = advance_workflow(root, approved(second, choice))
        candidate = second.current_candidate
        self.assertIsNone(candidate_ineligibility(third, candidate))
        self.assertNotEqual(candidate.id, third.current_candidate.id)
        source = root / ready.current_candidate.code_path
        source.write_bytes(b"// same pixels\n" + source.read_bytes())
        self.assertIsNotNone(candidate_ineligibility(third, candidate))
        rollback = approved(third, GateBDecision(action="rollback", candidate_id=candidate.id))
        with self.assertRaises(ValueError):
            advance_workflow(root, rollback)
        self.assertEqual(read_workflow(root), third)

    def test_released_lock_is_still_required_as_historical_evidence(self) -> None:
        origin = self.fixture.generate_one(max_rounds=5)
        root = Path(origin.directory)
        choice = GateBDecision(action="reroute", route="code_structure", reason="变更色带")
        lock = LockRequest(region=PixelRegion(left=1, top=1, right=3, bottom=3), comparison="raw", tolerance=0.02)
        second = advance_workflow(root, approved(origin, choice.model_copy(update={"revision_request": RevisionRequest(hard_locks=(lock,))})))
        third = advance_workflow(root, approved(second, choice))
        self.assertEqual(third.revision_policy.locks[0].candidate_id, origin.current_candidate.id)
        self.assertEqual(third.revision_policy.baseline_id, second.current_candidate.id)
        view = workflow_gate_options(third)
        request = choice.model_copy(
            update={
                "revision_request": RevisionRequest(replace_locks=True),
                "expected_lock_digest": view["lock_digest"],
                "expected_scope_digest": view["scope_digest"],
            }
        )
        fourth = advance_workflow(root, approved(third, request))
        self.assertFalse(fourth.revision_policy.locks)
        self.assertIsNone(candidate_ineligibility(fourth, third.current_candidate))
        (root / origin.current_candidate.preview_path).write_bytes(b"missing")
        self.assertIn("原始锁图", candidate_ineligibility(fourth, third.current_candidate))
