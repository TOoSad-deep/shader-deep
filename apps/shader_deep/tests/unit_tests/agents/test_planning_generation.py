"""正式整图规划通过公开入口生成与局部备选取材的行为."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from shader_deep.agents.generation.agent import _run_config
from shader_deep.agents.generation.context import _build_generation_context
from shader_deep.agents.generation.options import GenerationOptions
from shader_deep.agents.generation.tools.session import RenderSession
from shader_deep.api import run_generation_from_planning, run_planning_generation_comparison
from shader_deep.cli.generation import main
from shader_deep.domain.generation import ScenePlanningBinding
from shader_deep.domain.generation_comparison import GenerationPlan
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.storage.generation_planning_inputs import capture_planning_generation_inputs
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, read_candidate_parameters
from shader_deep.infrastructure.storage.planning_package import (
    PlanningPackage,
    capture_planning_package,
    read_planning_package,
    write_planning_package,
)
from shader_deep.workflows.generation_from_planning import _prepare_planning_generation
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report


class PlanningGenerationTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.report = planning_report(self.root, gaps=True)
        self.execution = replace(self.options, width=40, height=30, time=1.5)
        ThreadBoundRenderer.renders = []
        ThreadBoundRenderer.closed = 0
        renderer = patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", ThreadBoundRenderer)
        renderer.start()
        self.addCleanup(renderer.stop)

    def test_whole_scene_and_both_gap_sources_reach_requests_and_selected_result(self) -> None:
        package = read_planning_package(self.report)
        default = package.select("S1")
        alternative = package.select("S1", alternative_index=0)
        self.assertNotEqual(default.composition, alternative.composition)

        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                shutil.rmtree(self.report)
            return self.render_then_finish(request)

        self.response = respond
        with patch.dict("os.environ", {"SHADER_DEEP_TEMPLATE_REUSE_PILOT": "1"}):
            outcome = run_generation_from_planning(self.report, sketch_id="S1", alternative_index=0, options=self.execution)
        self.assertEqual(outcome.stop_reason, "completed")
        self.assertIsNotNone(outcome.selected_candidate)
        for request in self.requests:
            self.assertIn("落实共享、独立或部分共享的画法", self.assert_input_rules(request, "planning_scheme"))
            payload = task_payloads(request)[0]
            scheme = payload["planning_scheme"]
            self.assertEqual(scheme["content_sha256"], package.content_sha256)
            self.assertEqual(scheme["selected"]["composition"], alternative.composition)
            self.assertEqual(len(scheme["observations"]["elements"]), 2)
            self.assertEqual(len(scheme["observations"]["relations"]), 2)
            self.assertEqual(scheme["selected"]["choices"]["R9"], ["M1", "M2"])
            self.assertEqual([item["id"] for item in scheme["selected"]["mechanisms"]], ["M1", "M2"])
            self.assertTrue(scheme["selected"]["observation_gaps"])
            self.assertEqual(scheme["selected"]["gaps"][0]["refs"], ["R9"])
        result = next(value for value in outcome.state["results"].values() if value.id.endswith("-selection"))
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.limitations), 2)
        record = json.loads((outcome.run_dir / "run.json").read_text())
        self.assertFalse(record["inputs"]["planning"]["complete"])
        self.assertEqual(ThreadBoundRenderer.renders, [(40, 30, 1.5)])

    def test_system_prompt_matches_planning_input_with_or_without_memory(self) -> None:
        for memory in (False, True):
            with self.subTest(visual_memory=memory), patch.dict("os.environ", {"SHADER_DEEP_TEMPLATE_REUSE_PILOT": "0"}):
                self.requests.clear()
                options = replace(self.execution, visual_memory=memory)
                outcome = run_generation_from_planning(self.report, sketch_id="S1", options=options)
                self.assertEqual(outcome.stop_reason, "completed")
                self.assertGreaterEqual(len(self.requests), 2)
                for request in self.requests:
                    prompt = self.assert_input_rules(request, "planning_scheme")
                    self.assertNotIn("落实共享、独立或部分共享的画法", prompt)
                    self.assertEqual("read_materials" in prompt, memory)
                self.assertIn("planning_scheme", task_payloads(self.requests[0])[0])

    def test_default_conditions_are_inherited_and_explicit_render_changes_are_visible(self) -> None:
        inherited = capture_planning_generation_inputs(self.report, self.root / "default-input", "S1")
        self.assertEqual((inherited.options.width, inherited.options.height, inherited.options.time), (40, 30, 1.5))
        changed = GenerationOptions(width=20, height=15, time=2.0, max_attempts=7)
        overridden = capture_planning_generation_inputs(self.report, self.root / "override-input", "S1", options=changed)
        payload = json.loads(overridden.scheme_json)
        self.assertEqual(payload["execution_render"], {"width": 20, "height": 15, "time": 2.0})
        self.assertEqual(payload["render_overrides"]["time"], {"planned": 1.5, "actual": 2.0})
        self.assertEqual(overridden.options.max_attempts, 7)

    def test_cli_budget_override_keeps_planned_dimensions_and_time(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        arguments = [
            "shader-deep",
            "--planning-report",
            str(self.report),
            "--sketch",
            "S1",
            "--max-attempts",
            "5",
            "--max-model-calls",
            "7",
            "--visual-memory",
            "--output-dir",
            str(self.options.output_dir),
        ]
        with patch.object(sys, "argv", arguments), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(main(), 0)
        self.assertIn("mainImage", stdout.getvalue())
        self.assertEqual(ThreadBoundRenderer.renders, [(40, 30, 1.5)])
        record = json.loads((next(self.options.output_dir.iterdir()) / "run.json").read_text())
        self.assertEqual(record["max_attempts"], 5)
        self.assertEqual(record["max_model_calls"], 7)
        self.assertTrue(record["visual_memory"])
        self.assertEqual(record["inputs"]["planning"]["render_overrides"], {})

    def test_cli_inherits_unspecified_conditions_from_the_package_actually_captured(self) -> None:
        original = read_planning_package(self.report)
        changed = original.source.constraints.model_copy(update={"width": 50, "height": 36, "time": 2.0})
        updated = write_planning_package(self.root / "updated", replace(original.source, constraints=changed), original.report)

        def replace_source_at_capture(source: Path, destination: Path, *, expected_planning_sha256: str | None = None) -> PlanningPackage:
            source.rename(self.root / "original")
            updated.rename(source)
            return capture_planning_package(source, destination, expected_planning_sha256=expected_planning_sha256)

        arguments = [
            "shader-deep",
            "--planning-report",
            str(self.report),
            "--sketch",
            "S1",
            "--width",
            "48",
            "--output-dir",
            str(self.options.output_dir),
        ]
        with (
            patch.object(sys, "argv", arguments),
            patch("shader_deep.infrastructure.storage.generation_planning_inputs.capture_planning_package", side_effect=replace_source_at_capture),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(ThreadBoundRenderer.renders, [(48, 36, 2.0)])
        scheme = task_payloads(self.requests[0])[0]["planning_scheme"]
        self.assertEqual(scheme["render_overrides"], {"width": {"planned": 50, "actual": 48}})

    def test_replacing_only_the_plans_at_the_same_path_cannot_reuse_an_approved_digest(self) -> None:
        original = read_planning_package(self.report)
        first, *remaining = original.report.mechanisms
        mechanisms = (first.model_copy(update={"method": "以椭圆距离公式构造掩模"}), *remaining)
        revised = write_planning_package(self.root / "revised", original.source, original.report.model_copy(update={"mechanisms": mechanisms}))
        self.report.rename(self.root / "original")
        revised.rename(self.report)
        approved = original.content_sha256
        with self.assertRaisesRegex(ValueError, "规划包版本已改变"):
            run_generation_from_planning(self.report, sketch_id="S1", options=self.execution, expected_planning_sha256=approved)
        plans = (GenerationPlan(name="默认", sketch_id="S1"), GenerationPlan(name="备选", sketch_id="S1", alternative=0))
        with self.assertRaisesRegex(ValueError, "规划包版本已改变"):
            run_planning_generation_comparison(self.report, plans, options=self.execution, expected_planning_sha256=approved)
        self.assertEqual(self.requests, [])
        self.assertEqual(ThreadBoundRenderer.renders, [])

    def test_revision_snapshot_replays_parameters_and_preserves_original_candidate(self) -> None:
        source = self.root / "previous.glsl"
        code = b"uniform float u_gain;\r\nvoid mainImage(out vec4 c, in vec2 p) { c = vec4(u_gain); }"
        source.write_bytes(code)
        preview = self.root / "previous.png"
        png = read_planning_package(self.report).source.reference_bytes
        preview.write_bytes(png)
        parameters = self.root / "previous.json"
        spec = ParameterSpec(name="u_gain", type="float", min=0.0, max=1.0, default=0.5)
        CandidateParameters(specs=(spec,), uniforms={"u_gain": 0.75}).save(parameters, source, preview, time=0.5)
        original = parameters.read_bytes()
        candidate = CandidateRecord(
            id="old-C1", task_id="old-G1", code_path=str(source), preview_path=str(preview), render_record_path=str(parameters)
        )

        outcome = run_generation_from_planning(
            self.report,
            sketch_id="S1",
            options=replace(self.execution, visual_memory=True),
            revision_candidate=candidate,
            revision_guidance="保留亮度",
        )
        self.assertEqual(outcome.stop_reason, "completed")
        planning = json.loads((outcome.run_dir / "run.json").read_bytes())["inputs"]["planning"]
        self.assertEqual(planning["revision_candidate_id"], candidate.id)
        saved_code, saved_preview, saved_parameters = map(Path, planning["revision_inputs"])
        self.assertEqual((saved_code.read_bytes(), saved_preview.read_bytes()), (code, png))
        self.assertEqual(read_candidate_parameters(saved_parameters, saved_code, saved_preview, expected_time=0.5).uniforms, {"u_gain": 0.75})
        with self.assertRaisesRegex(ValueError, "实际时刻与指定帧不一致"):
            read_candidate_parameters(saved_parameters, saved_code, saved_preview, expected_time=1.5)
        self.assertEqual((source.read_bytes(), preview.read_bytes(), parameters.read_bytes()), (code, png, original))
        revision = task_payloads(self.requests[0])[0]["approved_revision"]
        self.assertEqual(revision["baseline_candidate_id"], candidate.id)
        self.assertEqual(revision["parameterized_render"]["render"]["time"], 0.5)

    def test_invalid_selection_fails_before_any_request_and_task_binding_is_checked(self) -> None:
        with self.assertRaises(ValueError):
            run_generation_from_planning(self.report, sketch_id="S99", options=self.execution)
        self.assertEqual(self.requests, [])
        prepared = _prepare_planning_generation(self.report, "S1", options=self.execution)
        state = prepared.state
        original = state["tasks"]["G1"]
        state["tasks"]["G1"] = replace(original, generation_binding=None)
        with self.assertRaisesRegex(ValueError, "binding"):
            _build_generation_context(state, "G1", inputs=prepared.inputs)
        state["tasks"]["G1"] = original
        with self.assertRaisesRegex(ValueError, "prepared"):
            _build_generation_context(state, "G1")

    def test_trace_metadata_links_the_selected_planning_and_observation_versions(self) -> None:
        prepared = _prepare_planning_generation(self.report, "S1", alternative_index=0, options=self.execution)
        session = RenderSession(prepared.state, "G1", self.execution, self.root, run_dir=prepared.run_dir, inputs=prepared.inputs)
        binding = prepared.inputs.binding
        self.assertIsInstance(binding, ScenePlanningBinding)
        metadata = _run_config(session)["metadata"]
        self.assertEqual(metadata["planning_sha256"], binding.content_sha256)
        self.assertEqual(metadata["observation_sha256"], binding.observation_sha256)
        self.assertEqual((metadata["sketch_id"], metadata["alternative_index"]), ("S1", 0))

    def test_scoped_edit_keeps_baseline_and_requires_one_observed_target(self) -> None:
        options = replace(self.options, scoped_refinements=True, max_model_calls=8)
        prepared = _prepare_planning_generation(self.report, "S1", alternative_index=0, options=options)
        self.enterContext(patch.object(ThreadBoundRenderer, "render", return_value=prepared.inputs.reference_bytes))
        source = "void mainImage(out vec4 c, in vec2 p) { c = vec4(0.25); }"
        region = PixelRegion(left=0, top=0, right=4, bottom=4)
        with RenderSession(prepared.state, "G1", options, self.root, run_dir=prepared.run_dir, inputs=prepared.inputs) as session:
            first = json.loads(session.render_shader(source))["candidate_id"]
            edit = (region, "vec4(0.25)", "vec4(0.5)", "微调交叠亮度")
            self.assertEqual(json.loads(session.patch_shader(first, "R9", *edit))["status"], "invalid_patch")
            session.presented.add(first)
            self.assertEqual(json.loads(session.finish_shader(first, "交叠区偏暗", remaining_targets=["R9"]))["status"], "continue_refining")
            self.assertEqual(json.loads(session.render_shader(source.replace("0.25", "0.5")))["status"], "use_scoped_edit")
            self.assertEqual(json.loads(session.patch_shader(first, "R404", *edit))["status"], "invalid_patch")
            self.assertEqual(json.loads(session.patch_shader(first, "R9", region, source, edit[2], edit[3]))["status"], "invalid_patch")
            self.assertEqual(session.attempts, 1)
            patched = json.loads(session.patch_shader(first, "R9", *edit))
            self.assertEqual(patched["local_edit"]["mechanisms"], ["M1", "M2"])
            self.assertEqual((prepared.run_dir / "candidate-002.glsl").read_text(), source.replace(edit[1], edit[2]))
            self.assertEqual((prepared.run_dir / "candidate-001.glsl").read_text(), source)
            self.assertEqual(json.loads(session.finish_shader(first, "额度耗尽后保留旧版", remaining_targets=["R9"]))["status"], "completed")
            ledger = json.loads((prepared.run_dir / "run.json").read_bytes())
            self.assertEqual(ledger["selected_candidate_id"], first)
            self.assertEqual(ledger["patch_history"][patched["candidate_id"]]["baseline_id"], first)
            self.assertEqual(ledger["selection_check"]["remaining_targets"], ["R9"])
            self.assertIn("生成自检仍待改善: R9", ledger["blackboard"]["results"][prepared.run_dir.name + "-selection"]["limitations"])

    def test_nonmemory_patch_compares_with_the_reference_already_supplied_to_the_model(self) -> None:
        options = replace(self.options, scoped_refinements=True)
        prepared = _prepare_planning_generation(self.report, "S1", options=options)
        reference = Path(prepared.inputs.reference_path)
        original = reference.read_bytes()
        with Image.new("RGBA", (32, 24), (0, 0, 0, 255)) as changed:
            changed.save(reference)
        source = "void mainImage(out vec4 c, in vec2 p) { c = vec4(0.25); }"
        region = PixelRegion(left=0, top=0, right=4, bottom=4)
        with (
            patch.object(ThreadBoundRenderer, "render", return_value=original),
            RenderSession(prepared.state, "G1", options, self.root, run_dir=prepared.run_dir, inputs=prepared.inputs) as session,
        ):
            baseline = json.loads(session.render_shader(source))["candidate_id"]
            session.presented.add(baseline)
            result = json.loads(session.patch_shader(baseline, "R9", region, "vec4(0.25)", "vec4(0.5)", "微调交叠亮度"))
        self.assertEqual(result["status"], "rendered")
        self.assertEqual(result["local_edit"]["baseline_errors"]["inside"], {"rgb_mae": 0.0, "alpha_mae": 0.0})
        self.assertEqual(result["local_edit"]["candidate_errors"]["inside"], {"rgb_mae": 0.0, "alpha_mae": 0.0})
