"""使用确定性驱动回执验证编译失败复用与运行预算."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from shader_deep.agents.generation.tools.session import RenderSession
from shader_deep.domain.scene_planning import RiskProbe
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.rendering import RenderError
from shader_deep.workflows.generation import run_generation
from shader_deep.workflows.generation_from_planning import _prepare_planning_generation
from shader_deep.workflows.planning.review_criteria import bind_local_probe
from shader_deep.workflows.review import freeze_workflow_review
from tests.unit_tests.agents.test_context import PNG
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, tool_results
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

_EXPRESSION = "(fragCoord - 0.5*iResolution)"
_BAD_LINE = f"    vec2 uv = {_EXPRESSION}/iResolution.y;"
_BAD = f"void mainImage(out vec4 c, in vec2 fragCoord) {{\n{_BAD_LINE}\n    c = vec4(uv, 0.0, 1.0);\n}}"
_FIXED = _BAD.replace("0.5*iResolution)", "0.5*iResolution.xy)")
_LOG = (
    "ERROR: 0:2: '-' : wrong operand types - no operation '-' exists that takes a left-hand operand of type "
    "'in highp 2-component vector of float' and a right operand of type 'highp 3-component vector of float' "
    "(or there is no acceptable conversion)\n\x00"
)


class CompileFailureReuseTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.render = self.enterContext(patch("shader_deep.agents.generation.tools.render.WebGL2Renderer")).return_value.render
        self.render.side_effect = self.render_code

    @staticmethod
    def render_code(code: str, *_args: object, **_kwargs: object) -> bytes:
        if _EXPRESSION in code:
            raise RenderError(_LOG, stage="fragment_compile")
        return PNG

    def test_model_receives_exact_source_line_and_types_with_memory_and_can_repair(self) -> None:
        correction_round = 3

        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) < correction_round:
                return self.call("render_shader", {"glsl_code": _BAD})
            if len(self.requests) == correction_round:
                original, reused = tool_results(request)
                self.assertEqual(reused["candidate_id"], original["candidate_id"])
                self.assertEqual(reused["code_material_id"], original["code_material_id"])
                self.assertEqual(reused["result_material_id"], original["result_material_id"])
                self.assertTrue(reused["reused_compile_failure"])
                diagnostic = reused["compile_failure"]["diagnostics"][0]
                self.assertEqual((diagnostic["line"], diagnostic["source"]), (2, _BAD_LINE))
                self.assertEqual(
                    diagnostic["operand_types"],
                    {"left": "in highp 2-component vector of float", "right": "highp 3-component vector of float"},
                )
                return self.call("render_shader", {"glsl_code": _FIXED})
            return self.render_then_finish(request)

        self.response = respond
        options = replace(self.options, visual_memory=True)
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=options)
        self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("completed", 2, 4))
        self.assertEqual([call.args[0] for call in self.render.call_args_list], [_BAD, _FIXED])
        self.assertEqual(Path(outcome.selected_candidate.preview_path).read_bytes(), PNG)

    def test_repeated_unmodified_submissions_stop_in_three_model_calls_with_one_attempt(self) -> None:
        self.response = lambda _request: self.call("render_shader", {"glsl_code": _BAD})
        options = replace(self.options, max_attempts=8, max_model_calls=10)
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=options)
        self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("blocked", 1, 3))
        self.assertEqual(outcome.technical_stop_cause, "repeated_compile_error")
        self.assertIsNone(outcome.selected_candidate)
        self.render.assert_called_once()
        run = json.loads((outcome.run_dir / "run.json").read_bytes())
        original = tool_results(self.requests[1])[0]["candidate_id"]
        self.assertEqual(run["compile_failure_reuses"], {original: 2})
        self.assertEqual(set(run["compile_diagnostics"]), {original})
        result = outcome.state["results"][f"{outcome.run_dir.name}-blocked"]
        self.assertIsNone(result.recommendation)
        self.assertIn(original, result.summary)

    def test_duplicates_in_same_model_turn_leave_later_correction_in_batch_eligible(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            if tool_results(request):
                return self.render_then_finish(request)
            combined = self.call("render_shader", {"glsl_code": _BAD})
            for index, shader in enumerate((_BAD, _BAD, _FIXED), start=1):
                entry = self.call("render_shader", {"glsl_code": shader})["tool_calls"][0]
                combined["tool_calls"].append({**entry, "id": f"batch-{index}"})
            return combined

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("completed", 2, 2))
        self.assertEqual([call.args[0] for call in self.render.call_args_list], [_BAD, _FIXED])

    def test_compile_reuse_does_not_extend_the_model_budget(self) -> None:
        self.response = lambda _request: self.call("render_shader", {"glsl_code": _BAD})
        options = replace(self.options, max_attempts=4, max_model_calls=2)
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=options)
        self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("model_limit", 1, 2))
        self.assertIsNone(outcome.technical_stop_cause)
        self.render.assert_called_once()

    def test_replay_still_returns_diagnostics_when_render_attempts_are_exhausted(self) -> None:
        with RenderSession(self.state, "G1", replace(self.options, max_attempts=1), self.root) as session:
            original = json.loads(session.render_shader(_BAD))
            reused = json.loads(session.render_shader(_BAD))
            rejected = json.loads(session.render_shader(_FIXED))
        self.assertEqual(reused["candidate_id"], original["candidate_id"])
        self.assertTrue(reused["reused_compile_failure"])
        self.assertEqual(reused["attempts_remaining"], 0)
        self.assertEqual(rejected["status"], "attempt_limit")
        self.render.assert_called_once()

    def test_second_replay_can_be_followed_by_correction_in_the_same_batch(self) -> None:
        correction_round = 3

        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) > correction_round:
                return self.render_then_finish(request)
            message = self.call("render_shader", {"glsl_code": _BAD})
            if len(self.requests) == correction_round:
                correction = self.call("render_shader", {"glsl_code": _FIXED})["tool_calls"][0]
                message["tool_calls"].append({**correction, "id": "same-round-correction"})
            return message

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("completed", 2, 4))
        self.assertEqual([call.args[0] for call in self.render.call_args_list], [_BAD, _FIXED])

    def test_an_intervening_text_or_read_only_reply_breaks_the_replay_streak(self) -> None:
        review_round = 3
        finish_round = 6
        for read_only in (False, True):
            with self.subTest(read_only=read_only):
                self.requests.clear()
                self.render.reset_mock()

                def respond(request: dict[str, object], *, read_only: bool = read_only) -> dict[str, object]:
                    if len(self.requests) in (1, 2, 4):
                        return self.call("render_shader", {"glsl_code": _BAD})
                    if len(self.requests) == review_round:
                        if read_only:
                            return self.call("list_materials", {"kind": "code"})
                        return {"role": "assistant", "content": "先核对表达式的向量类型。"}
                    if len(self.requests) != finish_round:
                        return self.call("render_shader", {"glsl_code": _FIXED})
                    candidate = next(row["candidate_id"] for row in tool_results(request) if row.get("status") == "rendered")
                    return self.call("finish_shader", {"candidate_id": candidate, "assessment": "已回看修正后的预览"})

                self.response = respond
                options = replace(self.options, max_model_calls=6, visual_memory=read_only)
                outcome = run_generation(self.state, "G1", asset_root=self.root, options=options)
                self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("completed", 2, 6))
                self.assertEqual([call.args[0] for call in self.render.call_args_list], [_BAD, _FIXED])

    def test_second_replay_can_be_followed_by_selection_of_prior_preview(self) -> None:
        selection_round = 4

        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                return self.call("render_shader", {"glsl_code": _FIXED})
            repeated = self.call("render_shader", {"glsl_code": _BAD})
            if len(self.requests) == selection_round:
                select = self.render_then_finish(request)["tool_calls"][0]
                repeated["tool_calls"].append({**select, "id": "same-round-selection"})
            return repeated

        self.response = respond
        options = replace(self.options, max_attempts=3, max_model_calls=5)
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=options)
        self.assertEqual((outcome.stop_reason, outcome.attempts, outcome.model_calls), ("completed", 2, 4))
        self.assertEqual([call.args[0] for call in self.render.call_args_list], [_FIXED, _BAD])

    def test_browser_failure_and_shader_allocation_failure_remain_retryable(self) -> None:
        for stage, log in (("browser", "target closed"), ("fragment_compile", "Could not allocate shader")):
            with self.subTest(stage=stage):
                self.render.reset_mock()
                self.render.side_effect = [RenderError(log, stage=stage), PNG]
                self.response = self.render_then_finish
                outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
                self.assertEqual((outcome.stop_reason, outcome.attempts), ("completed", 2))
                self.assertEqual(self.render.call_count, 2)
                run = json.loads((outcome.run_dir / "run.json").read_bytes())
                self.assertFalse(run["compile_failure_reuses"])

    def test_changed_bound_uniform_values_make_a_fresh_render_attempt(self) -> None:
        code = "uniform float shift;\n" + _BAD.replace("vec4(uv, 0.0, 1.0)", "vec4(uv, shift, 1.0)")
        self.render.side_effect = RenderError(_LOG.replace(":2:", ":3:"), stage="fragment_compile")
        options = replace(self.options, max_attempts=4, optimize_parameters=True)
        with RenderSession(self.state, "G1", options, self.root) as session:
            first = ParameterSpec(name="shift", type="float", min=0.0, max=2.0, default=0.0)
            second = first.model_copy(update={"default": 1.0})
            original = json.loads(session.render_shader(code, parameter_specs=[first]))
            reused = json.loads(session.render_shader(code, parameter_specs=[first]))
            changed = json.loads(session.render_shader(code, parameter_specs=[second]))
            self.assertEqual(session.attempts, 2)
        self.assertEqual(reused["candidate_id"], original["candidate_id"])
        self.assertNotEqual(original["candidate_id"], changed["candidate_id"])
        self.assertEqual(self.render.call_count, 2)

    def test_local_fragment_reuse_uses_linked_full_source_for_lines_and_identity(self) -> None:
        path = planning_report(self.root / "planning")
        plan = read_planning_package(path)
        approved = freeze_workflow_review(scene_task())
        region = PixelRegion(left=0, top=0, right=6, bottom=5)
        risk = RiskProbe(target_ids=("F8",), reason="隔离检查色场", context_mode="scene_baseline_patch")
        probe = bind_local_probe(plan, "S1", risk, approved, region, baseline_glsl=_FIXED, patch_source="(fragCoord - 0.5*iResolution.xy)")
        options = replace(self.options, width=probe.width, height=probe.height, time=probe.time, max_attempts=3)
        run = _prepare_planning_generation(path, "S1", options=options, local_probe=probe)
        with RenderSession(run.state, "G1", options, self.root, run_dir=run.run_dir, inputs=run.inputs) as session:
            original = json.loads(session.render_shader(_EXPRESSION))
            reused = json.loads(session.render_shader(_EXPRESSION))
        self.render.assert_called_once()
        self.assertEqual(self.render.call_args.args[0], _BAD)
        self.assertEqual(original["candidate_id"], reused["candidate_id"])
        self.assertEqual(reused["compile_failure"]["diagnostics"][0]["source"], _BAD_LINE)
        self.assertEqual(Path(reused["code_path"]).read_text(encoding="utf-8"), _BAD)

    def test_replayed_scoped_patch_keeps_the_first_failure_candidate(self) -> None:
        path = planning_report(self.root / "planning")
        options = replace(self.options, scoped_refinements=True, max_attempts=3)
        run = _prepare_planning_generation(path, "S1", options=options)
        self.render.side_effect = lambda code, *_args: run.inputs.reference_bytes if code == _FIXED else self.render_code(code)
        region = PixelRegion(left=0, top=0, right=6, bottom=5)
        with RenderSession(run.state, "G1", options, self.root, run_dir=run.run_dir, inputs=run.inputs) as session:
            baseline = json.loads(session.render_shader(_FIXED))["candidate_id"]
            session.presented.add(baseline)
            edit = ("(fragCoord - 0.5*iResolution.xy)", _EXPRESSION)
            original = json.loads(session.patch_shader(baseline, "F8", region, *edit, "尝试修订色场"))
            reused = json.loads(session.patch_shader(baseline, "F8", region, *edit, "说明变化但结果仍为同一源码"))
            self.assertEqual(session.attempts, 2)
        self.assertTrue(reused["reused_compile_failure"])
        self.assertEqual(original["candidate_id"], reused["candidate_id"])
        self.assertEqual(original["local_edit"], reused["local_edit"])
        self.assertEqual([call.args[0] for call in self.render.call_args_list], [_FIXED, _BAD])
        ledger = json.loads((run.run_dir / "run.json").read_bytes())
        self.assertEqual(set(ledger["patch_history"]), {original["candidate_id"]})
