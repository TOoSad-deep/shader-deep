"""跨轮修订原件、副本、实际入模和补丁资格的离线回归."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from langchain_core.exceptions import ModelConnectionError
from PIL import Image

from shader_deep.agents.generation.agent import _execute
from shader_deep.agents.generation.middleware import GenerationContextMiddleware
from shader_deep.agents.generation.tools.session import RenderSession
from shader_deep.domain.evidence import ImageRegion
from shader_deep.domain.generation_options import GenerationHandoff
from shader_deep.domain.scene_observations import ReferenceMeasurement
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy, RevisionTarget, ScoringAnchor
from shader_deep.infrastructure.llm.budget import BudgetChatOpenAI, workflow_model
from shader_deep.infrastructure.llm.client import build_model
from shader_deep.infrastructure.storage.generation_inputs import _write_baseline_render
from shader_deep.infrastructure.storage.observation_package import write_observation_package
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.infrastructure.storage.planning_inputs import capture_planning_source
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.infrastructure.storage.revision_receipt import verify_handoff
from shader_deep.workflows.generation_from_planning import _prepare_planning_generation, run_generation_from_planning
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.agents.test_generation_memory import finishable, memory_images, memory_receipts
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report

if TYPE_CHECKING:
    from langchain.agents.middleware import ModelRequest
    from langchain_core.language_models import LanguageModelInput


def _without_revision_text(payload: dict, field: str) -> None:
    """保留原图、基线、候选与裁片, 仅撤走含指定字段的文字块."""
    for message in payload["messages"]:
        content = message["content"]
        if isinstance(content, list):
            message["content"] = [block for block in content if field not in block.get("text", "")]
        elif isinstance(content, str) and field in content:
            message["content"] = ""


def _remove_context_material(middleware: GenerationContextMiddleware, prepared: ModelRequest, field: str) -> ModelRequest:
    first, *rest = prepared.messages
    blocks = [dict(block) for block in first.content]
    if field in {"reference", "baseline", "preview"}:
        images = [i for i, block in enumerate(blocks) if block["type"] == "image_url"]
        blocks.pop(images[{"reference": 0, "baseline": 1, "preview": -1}[field]])
    elif field in {"code", "parameterized_render"} and middleware.memory:
        current = middleware.memory.candidates[middleware.memory.latest]
        identity = current.code if field == "code" else current.render_record
        index = next(i for i, block in enumerate(blocks) if f'"material_id": "{identity}"' in block.get("text", ""))
        blocks.pop(index + 1)
    else:
        data = json.loads(blocks[0]["text"])
        record = data["candidates"][-1] if field in {"code", "parameterized_render"} else data
        del record[field]
        blocks[0]["text"] = json.dumps(data, ensure_ascii=False, indent=2)
    return prepared.override(messages=[first.model_copy(update={"content": blocks}), *rest])


class RevisionInheritanceTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.report = planning_report(self.root)
        package = read_planning_package(self.report)
        self.options = replace(
            self.options, width=32, height=24, time=1.5, scoped_refinements=True, optimize_parameters=True, max_attempts=1, max_model_calls=3
        )
        self.code = self.root / "previous.glsl"
        self.code.write_bytes(b"uniform float u_gain;\r\nvoid mainImage(out vec4 c, in vec2 p) { c = vec4(u_gain); }")
        self.preview = self.root / "previous.png"
        with Image.new("RGBA", (32, 24), (32, 64, 128, 255)) as image:
            image.save(self.preview)
        self.sidecar = self.root / "previous.json"
        spec = ParameterSpec(name="u_gain", type="float", min=0.0, max=1.0, default=0.5, target_ref="R9")
        CandidateParameters(specs=(spec,), uniforms={"u_gain": 0.75}).save(self.sidecar, self.code, self.preview, time=1.5)
        self.candidate = CandidateRecord(
            id="C1", task_id="G1", code_path=str(self.code), preview_path=str(self.preview), render_record_path=str(self.sidecar)
        )
        self.region = PixelRegion(left=0, top=0, right=4, bottom=4)
        self.policy = RevisionPolicy(
            baseline_id="run-original:C1",
            native_id="C1",
            editable=True,
            width=32,
            height=24,
            time=1.5,
            code_sha256=hashlib.sha256(self.code.read_bytes()).hexdigest(),
            preview_sha256=hashlib.sha256(self.preview.read_bytes()).hexdigest(),
            render_record_sha256=hashlib.sha256(self.sidecar.read_bytes()).hexdigest(),
            planning_sha256=package.content_sha256,
            observation_sha256=package.source.observation_sha256,
            sketch_id="S1",
            targets=(RevisionTarget(key="R9", reliable=True, regions=(self.region,)),),
        )
        renderer = patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", ThreadBoundRenderer)
        renderer.start()
        self.addCleanup(renderer.stop)
        output = patch.object(ThreadBoundRenderer, "render", return_value=package.source.reference_bytes)
        self.render = output.start()
        self.addCleanup(output.stop)

    def _patch_then_select(self, request: dict[str, object]) -> dict[str, object]:
        if len(self.requests) == 1:
            return self.call(
                "patch_shader",
                {
                    "baseline_id": self.policy.baseline_id,
                    "target_ref": "R9",
                    "region": self.region.model_dump(),
                    "old_text": "vec4(u_gain)",
                    "new_text": "vec4(u_gain * 0.8)",
                    "expected_change": "降低高光",
                },
            )
        candidate_id = memory_receipts(request)[-1]["candidate_id"]
        return self.call("finish_shader", {"candidate_id": candidate_id, "assessment": "局部变化已复核", "remaining_targets": []})

    def test_adapter_cannot_remove_revision_or_comparison_text_while_preserving_all_images(self) -> None:
        self.response = self._patch_then_select
        for memory in (False, True):
            for field, sent in (("approved_revision", 0), ("current_revision_comparisons", 1)):
                with self.subTest(memory=memory, field=field):
                    self._assert_lost_material_blocked(field, sent, memory=memory)

    def test_first_generation_requires_the_actual_reference_plan_and_rendered_candidate(self) -> None:
        for memory in (False, True):
            for field, sent in (("reference", 0), ("planning_scheme", 0), ("reference", 1), ("preview", 1), ("code", 1)):
                with self.subTest(memory=memory, field=field, sent=sent):
                    self._assert_missing_context_blocked(field, sent, memory=memory, revision=False)

    def test_missing_revision_materials_cannot_borrow_a_previous_successful_presentation(self) -> None:
        self.response = self._patch_then_select
        for memory in (False, True):
            for field, sent in (("reference", 0), ("approved_revision", 0), ("approved_revision", 1), ("baseline", 1), ("parameterized_render", 1)):
                with self.subTest(memory=memory, field=field, sent=sent):
                    self._assert_missing_context_blocked(field, sent, memory=memory, revision=True)

    def _assert_missing_context_blocked(self, field: str, sent: int, *, memory: bool, revision: bool) -> None:
        self.requests.clear()
        self.render.reset_mock()
        original = GenerationContextMiddleware._prepare

        def strip(middleware: GenerationContextMiddleware, request: ModelRequest) -> ModelRequest:
            prepared = original(middleware, request)
            return _remove_context_material(middleware, prepared, field) if len(self.requests) == sent else prepared

        with (
            patch.object(GenerationContextMiddleware, "_prepare", strip),
            patch("shader_deep.workflows.generation._execute", wraps=_execute) as executed,
            self.assertRaisesRegex(ValueError, "生成请求"),
        ):
            run_generation_from_planning(
                self.report,
                sketch_id="S1",
                options=replace(self.options, visual_memory=memory),
                revision_candidate=self.candidate if revision else None,
                revision_policy=self.policy if revision else None,
            )
        session = executed.call_args.args[0]
        self.assertEqual((len(self.requests), self.render.call_count), (sent, sent))
        self.assertEqual(session.revision_presented_at, 1 if revision and sent else None)
        self.assertFalse(session.presented)
        self.assertIsNone(session.comparison_request)
        self.assertIsNone(session.selected)
        self.assertIsNone(session.selected_receipt_sha256)

    def _assert_lost_material_blocked(self, field: str, sent: int, *, memory: bool) -> None:
        self.requests.clear()
        self.render.reset_mock()
        original = BudgetChatOpenAI._get_request_payload

        def strip(model: BudgetChatOpenAI, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: object) -> dict:
            payload = original(model, input_, stop=stop, **kwargs)
            _without_revision_text(payload, field)
            return payload

        with (
            patch.object(BudgetChatOpenAI, "_get_request_payload", strip),
            patch("shader_deep.workflows.generation._execute", wraps=_execute) as executed,
            self.assertRaises(ModelConnectionError),
        ):
            run_generation_from_planning(
                self.report,
                sketch_id="S1",
                options=replace(self.options, visual_memory=memory),
                revision_candidate=self.candidate,
                revision_policy=self.policy,
                model=workflow_model(build_model()),
            )
        session = executed.call_args.args[0]
        self.assertEqual((len(self.requests), self.render.call_count), (sent, sent))
        self.assertEqual(session.revision_presented_at, 1 if sent else None)
        self.assertIsNone(session.comparison_request)
        self.assertFalse(session.current_comparisons)
        self.assertFalse(session.presented)
        self.assertIsNone(session.selected)
        rows = [json.loads(line) for line in (session.run_dir / "model-trace.jsonl").read_text().splitlines()]
        conflicts = [row for row in rows if row["kind"] == "material_conflict"]
        self.assertEqual([(row["logical_call"], row["boundary"]) for row in conflicts], [(sent + 1, "sdk_send")])
        self.assertNotEqual(conflicts[0]["expected_sha256"], conflicts[0]["observed_sha256"])

    def test_selection_seals_actual_planning_choice_independently_of_workflow_authority(self) -> None:
        package = read_planning_package(self.report)
        approved = GenerationHandoff(
            workflow_id="workflow",
            operation_id="generation:1",
            criteria_sha256="a" * 64,
            reference_sha256=package.source.observation_manifest.reference.sha256,
            observation_sha256=package.source.observation_sha256,
            planning_sha256=package.content_sha256,
            sketch_id="S1",
            alternative_index=None,
            frame=self.options.frame,
            local=False,
        )
        options = replace(self.options, handoffs=(approved,))
        result = run_generation_from_planning(self.report, sketch_id="S1", alternative_index=0, options=options)
        self.assertEqual(result.stop_reason, "completed")
        verify_handoff(result.run_dir, result.selected_candidate, result.selected_receipt_sha256, expected=replace(approved, alternative_index=0))
        with self.assertRaisesRegex(ValueError, "规划选择"):
            verify_handoff(result.run_dir, result.selected_candidate, result.selected_receipt_sha256, expected=approved)

    def test_authorized_parent_is_editable_only_after_successful_full_request(self) -> None:
        expected = "data:image/png;base64," + base64.b64encode(self.preview.read_bytes()).decode()

        def respond(request: dict[str, object]) -> dict[str, object]:
            self.assertNotIn(self.policy.baseline_id, finishable(request))
            if len(self.requests) == 1:
                approved = task_payloads(request)[0]["approved_revision"]
                self.assertEqual(approved["baseline_glsl"], self.code.read_bytes().decode())
                self.assertEqual(approved["baseline_candidate_id"], self.policy.baseline_id)
                self.assertEqual(approved["parameterized_render"]["render"]["uniforms"], {"u_gain": 0.75})
                self.assertIn(expected, memory_images(request))
                return self._patch_then_select(request)
            receipt = memory_receipts(request)[-1]
            self.assertEqual(receipt["status"], "rendered", receipt)
            self.assertIn(receipt["candidate_id"], finishable(request))
            return self._patch_then_select(request)

        self.response = respond
        for memory in (False, True):
            with self.subTest(memory=memory):
                self.requests.clear()
                self.render.reset_mock()
                outcome = run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, visual_memory=memory),
                    revision_candidate=self.candidate,
                    revision_policy=self.policy,
                )
                self.assertEqual((outcome.stop_reason, outcome.attempts), ("completed", 1))
                self.assertEqual(self.render.call_count, 1)
                self.assertEqual(self.render.call_args.kwargs["uniforms"], {"u_gain": 0.75})
                self.assertIn("u_gain * 0.8", Path(outcome.selected_candidate.code_path).read_text())
                snapshot = json.loads((outcome.run_dir / "run.json").read_bytes())
                self.assertEqual(snapshot["revision_presented_at"], 1)
                self.assertIsNotNone(outcome.selected_receipt_sha256)
                verify_handoff(outcome.run_dir, outcome.selected_candidate, outcome.selected_receipt_sha256)
                changed = {**snapshot, "render": {**snapshot["render"], "time": 0.25}}
                (outcome.run_dir / "run.json").write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, "实际渲染条件"):
                    verify_handoff(outcome.run_dir, outcome.selected_candidate, outcome.selected_receipt_sha256)
                self.assertNotIn(self.policy.baseline_id, snapshot["finishable_candidates"])
                saved = snapshot["inputs"]["planning"]
                self.assertNotEqual(saved["revision_render_copy_sha256"], self.policy.render_record_sha256)
                self.assertEqual(saved["revision_render_copy_sha256"], hashlib.sha256(Path(saved["revision_inputs"][2]).read_bytes()).hexdigest())

    def test_history_label_without_actual_image_never_grants_permission(self) -> None:
        original = GenerationContextMiddleware._prepare
        expected = "data:image/png;base64," + base64.b64encode(self.preview.read_bytes()).decode()

        def remove_preview(middleware: GenerationContextMiddleware, request: ModelRequest) -> ModelRequest:
            prepared = original(middleware, request)
            first, *rest = prepared.messages
            # 模拟只传了目录和完整源码, 预览在到达模型前丢失.
            blocks = [block for block in first.content if not isinstance(block, dict) or block.get("image_url", {}).get("url") != expected]
            return prepared.override(messages=[first.model_copy(update={"content": blocks}), *rest])

        def respond(request: dict[str, object]) -> dict[str, object]:
            self.assertNotIn(expected, memory_images(request))
            if len(self.requests) == 1:
                return self.call("keep_baseline", {"baseline_id": self.policy.baseline_id, "reason": "无法对照"})
            if len(memory_receipts(request)) == 1:
                self.assertEqual(memory_receipts(request)[-1]["status"], "invalid_keep")
                return self.call("render_shader", {"glsl_code": self.code.read_text(), "rewrite_reason": "无法对照"})
            self.assertEqual(memory_receipts(request)[-1]["status"], "invalid_revision")
            return self.call("stop_generation", {"reason": "缺少基线预览", "next_action": "provide_input"})

        self.response = respond
        for memory in (False, True):
            self.requests.clear()
            with self.subTest(memory=memory), patch.object(GenerationContextMiddleware, "_prepare", remove_preview):
                outcome = run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, visual_memory=memory),
                    revision_candidate=self.candidate,
                    revision_policy=self.policy,
                )
                self.assertEqual(outcome.stop_reason, "blocked")
                self.assertIsNone(json.loads((outcome.run_dir / "run.json").read_bytes())["revision_presented_at"])
                self.render.assert_not_called()

    def test_failed_preview_request_does_not_credit_the_new_candidate(self) -> None:
        def fail_after_render(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                return self.call("render_shader", {"glsl_code": "void mainImage(out vec4 c, in vec2 p) { c = vec4(0.05); }"})
            self.assertTrue(finishable(request))
            msg = "fixture preview request failed"
            raise RuntimeError(msg)

        self.response = fail_after_render
        with (
            patch("shader_deep.workflows.generation._execute", wraps=_execute) as executed,
            self.assertRaises(ModelConnectionError),
        ):
            run_generation_from_planning(self.report, sketch_id="S1", options=self.options)
        session = executed.call_args.args[0]
        self.assertTrue(session.successful)
        self.assertFalse(session.presented)

    def test_failed_first_request_never_authorizes_editing(self) -> None:
        def fail(_request: dict[str, object]) -> dict[str, object]:
            msg = "fixture first request failed"
            raise RuntimeError(msg)

        self.response = fail
        for memory in (False, True):
            with self.subTest(memory=memory), patch("shader_deep.workflows.generation._execute", wraps=_execute) as executed:
                with self.assertRaises(ModelConnectionError):
                    run_generation_from_planning(
                        self.report,
                        sketch_id="S1",
                        options=replace(self.options, visual_memory=memory),
                        revision_candidate=self.candidate,
                        revision_policy=self.policy,
                    )
                self.assertIsNone(executed.call_args.args[0].revision_presented_at)
                self.render.assert_not_called()

    def test_ordinary_material_and_missing_frame_evidence_are_reference_only(self) -> None:
        for policy in (None, self.policy.model_copy(update={"editable": False, "targets": ()})):
            with self.subTest(policy=policy):
                prepared = _prepare_planning_generation(
                    self.report, "S1", options=self.options, revision_candidate=self.candidate, revision_policy=policy
                )
                revision = prepared.inputs.revision
                self.assertIsNone(revision.editable)
                with self.assertRaises(ValueError):
                    revision.verified_parent()

    def test_reference_only_or_disabled_verification_cannot_silently_drop_locks(self) -> None:
        lock = RevisionLock(
            candidate_id=self.policy.baseline_id, preview_sha256=self.policy.preview_sha256, preview_path=str(self.preview), region=self.region
        )
        for changes, verify in (({"editable": False, "locks": (lock,)}, True), ({"locks": (lock,)}, False), ({"editable": False}, True)):
            with self.subTest(changes=changes, verify=verify), self.assertRaises(ValueError):
                run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, verify_revisions=verify),
                    revision_candidate=self.candidate,
                    revision_policy=self.policy.model_copy(update=changes),
                )
        self.assertFalse(self.requests)
        self.render.assert_not_called()

    def test_missing_presentation_and_altered_copy_do_not_authorize_patch(self) -> None:
        prepared = _prepare_planning_generation(
            self.report, "S1", options=self.options, revision_candidate=self.candidate, revision_policy=self.policy
        )
        revision = prepared.inputs.revision
        with RenderSession(prepared.state, "G1", self.options, self.root, run_dir=prepared.run_dir, inputs=prepared.inputs) as session:
            edit = (self.policy.baseline_id, "R9", self.region, "vec4(u_gain)", "vec4(u_gain * 0.8)", "降低高光")
            self.assertEqual(json.loads(session.patch_shader(*edit))["status"], "invalid_patch")
            parent = revision.verified_parent()
            record = Path(parent.render_record_path)
            record.write_text(record.read_text().replace("0.75", "0.76"))
            with self.assertRaises(ValueError):
                revision.verified_parent()
            self.render.assert_not_called()

    def test_rewritten_sidecar_may_only_change_filenames(self) -> None:
        def corrupt(directory: Path, code: Path, preview: Path, settings: str) -> tuple[str, str]:
            path, text = _write_baseline_render(directory, code, preview, settings)
            altered = text.replace("0.75", "0.76")
            Path(path).write_text(altered)
            return path, altered

        with (
            patch("shader_deep.infrastructure.storage.generation_inputs._write_baseline_render", side_effect=corrupt),
            self.assertRaises(ValueError),
        ):
            run_generation_from_planning(
                self.report, sketch_id="S1", options=self.options, revision_candidate=self.candidate, revision_policy=self.policy
            )
        self.assertEqual(self.requests, [])
        self.render.assert_not_called()

    def test_wrong_plan_frame_identity_or_rebound_source_fails_before_model(self) -> None:
        for change in ({"time": 3.0}, {"alternative_index": 0}, {"native_id": "forged"}, {"planning_sha256": "f" * 64}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=self.options,
                    revision_candidate=self.candidate,
                    revision_policy=self.policy.model_copy(update=change),
                )
        self.sidecar.write_text(self.sidecar.read_text().replace("0.75", "0.76"))
        with self.assertRaises(ValueError):
            run_generation_from_planning(
                self.report, sketch_id="S1", options=self.options, revision_candidate=self.candidate, revision_policy=self.policy
            )
        self.assertEqual(self.requests, [])
        self.render.assert_not_called()

    def test_lock_uses_its_own_frozen_source_and_survives_original_changes(self) -> None:
        locked = self.root / "locked.png"
        content = read_planning_package(self.report).source.reference_bytes
        locked.write_bytes(content)
        lock = RevisionLock(
            candidate_id="run-locked:C0", preview_path=str(locked), preview_sha256=hashlib.sha256(content).hexdigest(), region=self.region
        )
        policy = self.policy.model_copy(update={"locks": (lock,)})
        prepared = _prepare_planning_generation(self.report, "S1", options=self.options, revision_candidate=self.candidate, revision_policy=policy)
        locked.write_bytes(self.preview.read_bytes())
        self.assertEqual(prepared.inputs.revision.lock_images[lock.candidate_id], content)
        with self.assertRaises(ValueError):
            _prepare_planning_generation(self.report, "S1", options=self.options, revision_candidate=self.candidate, revision_policy=policy)
        self.assertEqual(self.requests, [])

    def test_existing_uniform_is_not_a_new_extraction(self) -> None:
        policy = self.policy.model_copy(update={"intent": "structure_only", "structure_purpose": "extract_uniform:u_gain"})
        for memory in (True, False):
            with self.subTest(memory=memory), self.assertRaisesRegex(ValueError, "已在起点声明"):
                run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, visual_memory=memory),
                    revision_candidate=self.candidate,
                    revision_policy=policy,
                )
        self.assertFalse(self.requests)
        self.render.assert_not_called()

    def test_scoring_anchor_must_match_the_actual_measured_region_before_generation(self) -> None:
        original = read_planning_package(self.report)
        manifest = original.source.observation_manifest
        measurement = ReferenceMeasurement(
            id="e001",
            kind="region_stats",
            question="测量批准范围",
            image_sha256=manifest.reference.sha256,
            region=ImageRegion(**self.region.model_dump()),
            mean_rgb=(160, 180, 210),
            mean_luma=177.914,
        )
        updated = manifest.model_copy(update={"reference_measurements": (measurement,)})
        observation = write_observation_package(self.root / "measured", original.source.observations, updated, original.source.reference_bytes)
        source = capture_planning_source(observation, self.root / "with-stats", original.source.request, generation_options=self.options)
        report = write_planning_package(self.root / "plan-with-stats", source, original.report)
        anchor = ScoringAnchor(id="e001", region=self.region, image_sha256=manifest.reference.sha256, target_keys=("R9",))
        policy = self.policy.model_copy(
            update={
                "scoring_anchors": (anchor,),
                "observation_sha256": source.observation_sha256,
                "planning_sha256": read_planning_package(report).content_sha256,
            }
        )
        result = _prepare_planning_generation(report, "S1", options=self.options, revision_candidate=self.candidate, revision_policy=policy)
        self.assertEqual(result.inputs.revision.policy.scoring_anchors, (anchor,))
        for change in ({"image_sha256": "0" * 64}, {"region": self.region.model_copy(update={"right": 3})}):
            changed = anchor.model_copy(update=change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "评分锚点"):
                _prepare_planning_generation(
                    report,
                    "S1",
                    options=self.options,
                    revision_candidate=self.candidate,
                    revision_policy=policy.model_copy(update={"scoring_anchors": (changed,)}),
                )
        self.assertFalse(self.requests)
        self.render.assert_not_called()
