"""通过生成闭环验证材料发现、临时回看、错误归档及完成资格."""

from __future__ import annotations

import base64
import io
import json
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from langchain_core.exceptions import ModelConnectionError
from PIL import Image

from shader_deep.agents.generation.agent import _execute
from shader_deep.agents.generation.middleware import GenerationContextMiddleware
from shader_deep.domain.blackboard import add_result, add_target, add_task
from shader_deep.domain.local_probe import VerifiedSnippet
from shader_deep.domain.scene_planning import RiskProbe
from shader_deep.domain.tasks import CandidateRecord, ResultRecord, TargetRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.optimization import OptimizationResult
from shader_deep.optimization.uniforms import TurningPoint
from shader_deep.workflows.generation import run_generation
from shader_deep.workflows.generation_from_planning import _prepare_planning_generation, run_generation_from_planning
from shader_deep.workflows.generation_from_report import run_generation_from_report
from shader_deep.workflows.planning.review_criteria import bind_local_probe
from shader_deep.workflows.review import freeze_workflow_review
from tests.unit_tests.agents.test_context import BASE_CODE, PNG
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, generation_report, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

if TYPE_CHECKING:
    from langchain.agents.middleware import ModelRequest

    from shader_deep.agents.generation.tools.session import RenderSession

CODE_A = BASE_CODE + "\n// memory-candidate-a"
CODE_B = BASE_CODE + "\n// memory-candidate-b"
BAD_CODE = "void mainImage(out vec4 c, in vec2 p) { c = vec4(unknown_symbol); } // memory-failed-code"
ERROR_TEXT = "unknown_symbol is not declared"


class _ParameterRenderer(ThreadBoundRenderer):
    def render(self, code: str, width: int, height: int, time: float, **_kwargs: object) -> bytes:
        return super().render(code, width, height, time)


def _preview(color: str) -> bytes:
    with io.BytesIO() as output, Image.new("RGB", (32, 24), color) as image:
        image.save(output, format="PNG")
        return output.getvalue()


def _image_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()


def memory_receipts(request: dict[str, object]) -> list[dict[str, object]]:
    """读取普通或多模态工具响应的首个 JSON 回执."""
    result = []
    for message in cast("list[dict[str, object]]", request["messages"]):
        if message["role"] != "tool":
            continue
        content = message["content"]
        if isinstance(content, list):
            content = next((block.get("text") for block in content if isinstance(block, dict) and block.get("type") == "text"), "")
        if not isinstance(content, str):
            continue
        try:
            payload = json.loads(content)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            result.append(payload)
    return result


def memory_images(request: dict[str, object]) -> list[str]:
    """收集实际序列化请求中的图像 data URL."""
    images = []
    for message in cast("list[dict[str, object]]", request["messages"]):
        if isinstance(message["content"], list):
            images.extend(block["image_url"]["url"] for block in message["content"] if isinstance(block, dict) and block.get("type") == "image_url")
    return images


def finishable(request: dict[str, object]) -> list[str]:
    """读取模型当前实际获知的可选候选清单."""
    for message in cast("list[dict[str, object]]", request["messages"]):
        if message["role"] == "user" and isinstance(message["content"], str):
            try:
                payload = json.loads(message["content"])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and "finishable_candidates" in payload:
                return payload["finishable_candidates"]
    return []


def material_entries(receipt: dict[str, object]) -> list[dict[str, object]]:
    """取得目录或读取回执中的材料项."""
    return cast("list[dict[str, object]]", receipt["materials"])


def memory_metadata(request: dict[str, object]) -> dict[str, object]:
    """取得生成上下文中的记忆入口."""
    return cast("dict[str, object]", task_payloads(request)[0]["memory"])


def _default_json(request: dict[str, object], identity: str) -> dict[str, object]:
    marker = f'"material_id": "{identity}"'
    context = next(message["content"] for message in request["messages"] if isinstance(message["content"], list))
    return next(json.loads(body["text"]) for label, body in pairwise(context) if marker in label.get("text", ""))


class GenerationMemoryTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.options = replace(self.options, visual_memory=True, max_attempts=3, max_model_calls=12)
        renderer = patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", ThreadBoundRenderer)
        renderer.start()
        self.addCleanup(renderer.stop)
        self.references: dict[str, dict[str, object]] = {}

    def calls(self, *specifications: tuple[str, dict[str, object]]) -> dict[str, object]:
        messages = [self.call(name, arguments) for name, arguments in specifications]
        calls = [cast("list[dict[str, object]]", message["tool_calls"])[0] for message in messages]
        for index, call in enumerate(calls):
            call["id"] = f"call-{len(self.requests)}-{index}"
        return {"role": "assistant", "content": "", "tool_calls": calls}

    def remember(self, name: str, request: dict[str, object]) -> dict[str, object]:
        self.references[name] = next(
            receipt for receipt in reversed(memory_receipts(request)) if receipt.get("status") in {"rendered", "render_error"}
        )
        return self.references[name]

    def finish(self, reference: dict[str, object]) -> dict[str, object]:
        return self.call("finish_shader", {"candidate_id": reference["candidate_id"], "assessment": "回看后选择已呈现版本"})

    def test_failed_and_old_candidates_are_recalled_then_removed_from_requests(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            step = ("initial", "failed", "a_ready", "b_ready", "listed", "recalled", "finish")[len(self.requests) - 1]
            if step == "initial":
                response = self.call("render_shader", {"glsl_code": BAD_CODE})
            elif step == "failed":
                self.remember("failed", request)
                self.assertEqual(json.dumps(request).count(ERROR_TEXT), 1)
                response = self.call("render_shader", {"glsl_code": CODE_A})
            elif step == "a_ready":
                self.remember("a", request)
                self.assertNotIn(ERROR_TEXT, json.dumps(request))
                self.assertNotIn("memory-failed-code", json.dumps(request))
                response = self.call("render_shader", {"glsl_code": CODE_B})
            elif step == "b_ready":
                self.remember("b", request)
                self.assertNotIn("memory-candidate-a", json.dumps(request))
                self.assertEqual(json.dumps(request).count("memory-candidate-b"), 1)
                response = self.call("list_materials", {"limit": 50})
            elif step == "listed":
                entries = material_entries(memory_receipts(request)[-1])
                self.assertTrue(any(entry["id"] == self.references["failed"]["result_material_id"] for entry in entries))
                response = self.call("read_materials", {"items": self.recall_items()})
            elif step == "recalled":
                self.assertEqual(json.dumps(request).count("memory-candidate-a"), 1)
                self.assertEqual(json.dumps(request).count(ERROR_TEXT), 1)
                self.assertTrue(all(item["status"] == "read" for item in material_entries(memory_receipts(request)[-1])))
                response = self.call("list_materials", {"kind": "code"})
            else:
                self.assertNotIn("memory-candidate-a", json.dumps(request))
                self.assertNotIn(ERROR_TEXT, json.dumps(request))
                response = self.finish(self.references["a"])
            return response

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "completed")
        if outcome.selected_candidate is None:
            self.fail("成功运行必须交付所选候选")
        self.assertEqual(outcome.selected_candidate.id, self.references["a"]["candidate_id"])
        self.assertEqual(Path(outcome.selected_candidate.code_path).read_text(), CODE_A)
        index = json.loads((outcome.run_dir / "memory" / "index.json").read_text())
        failed = index["materials"][self.references["failed"]["result_material_id"]]
        self.assertIn(ERROR_TEXT, (outcome.run_dir / failed["path"]).read_text())
        self.assertTrue(any(item.get("derived_from") for item in index["materials"].values()))

    def recall_items(self) -> list[dict[str, object]]:
        return [
            {"id": self.references["a"]["code_material_id"]},
            {"id": self.references["a"]["preview_material_id"], "region": {"x": 0, "y": 0, "width": 1, "height": 1}},
            {"id": self.references["failed"]["result_material_id"]},
        ]

    def test_png_input_is_fixed_before_the_first_model_call(self) -> None:
        expected = "data:image/png;base64," + base64.b64encode(PNG).decode()

        def respond(request: dict[str, object]) -> dict[str, object]:
            self.assertEqual(memory_images(request)[0], expected)
            if len(self.requests) == 1:
                (self.root / "reference.PNG").write_bytes(b"replaced external source")
                return self.call("render_shader", {"glsl_code": CODE_A})
            reference = self.remember("a", request)
            if not any("materials" in receipt for receipt in memory_receipts(request)):
                return self.call("read_materials", {"items": [{"id": memory_metadata(request)["reference_id"]}]})
            return self.finish(reference)

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "completed")
        self.assertEqual((self.root / "reference.PNG").read_bytes(), b"replaced external source")

    def test_report_scheme_remains_fixed_while_history_is_compact(self) -> None:
        report = generation_report(self.root)

        def respond(request: dict[str, object]) -> dict[str, object]:
            scheme = cast("dict[str, object]", task_payloads(request)[0]["generation_scheme"])
            self.assertEqual(cast("dict[str, object]", scheme["selected"])["choices"], {"F1": ["M2"]})
            if len(self.requests) == 1:
                return self.call("render_shader", {"glsl_code": CODE_A})
            reference = self.remember("a", request)
            if not any("materials" in receipt for receipt in memory_receipts(request)):
                return self.call("list_materials", {"kind": "json"})
            return self.finish(reference)

        self.response = respond
        outcome = run_generation_from_report(
            report,
            "S1",
            "保持已选方案",
            background="透明",
            alternative=0,
            visual_memory=True,
            max_model_calls=6,
            output_dir=self.options.output_dir,
        )
        self.assertEqual(outcome.stop_reason, "completed")

    def test_optimizer_turning_point_can_be_recalled_and_then_selected(self) -> None:
        self.options = replace(self.options, optimize_parameters=True)
        turning_png = _preview("gray")
        winner_png = _preview("pink")
        result = OptimizationResult(
            status="improved",
            uniforms={"uX": 0.8},
            start_error=0.7,
            end_error=0.1,
            best_observed_error=0.1,
            evaluations=75,
            boundary_parameters=(),
            rejected_trials=0,
            baseline_render=PNG,
            best_render=winner_png,
            turning_points=(TurningPoint(evaluation=3, error=0.25, uniforms={"uX": 0.5}, png=turning_png),),
        )

        def respond(request: dict[str, object]) -> dict[str, object]:
            step = ("render", "optimize", "recall", "finish")[len(self.requests) - 1]
            if step == "render":
                return self.call(
                    "render_shader",
                    {
                        "glsl_code": "uniform float uX;\nvoid mainImage(out vec4 c, in vec2 p) {c=vec4(uX);}",
                        "parameter_specs": [{"name": "uX", "type": "float", "default": 0.2, "min": 0.1, "max": 0.9}],
                    },
                )
            if step == "optimize":
                baseline = self.remember("baseline", request)
                return self.call("optimize_uniforms", {"baseline_id": baseline["candidate_id"], "anchors": [], "max_evaluations": 75})
            if step == "recall":
                winner = self.remember("winner", request)
                self.assertIn("data:image/png;base64," + base64.b64encode(winner_png).decode(), memory_images(request))
                effective = _default_json(request, winner["render_record_material_id"])
                self.assertEqual(effective["render"]["uniforms"], {"uX": 0.8})
                self.assertEqual(winner["optimization"]["anchors"], [])
                point = self.references["point"] = winner["optimization"]["turning_points"][0]
                self.assertNotIn(point["candidate_id"], finishable(request))
                return self.call("read_materials", {"items": [{"id": point["preview_material_id"]}]})
            self.assertIn("data:image/png;base64," + base64.b64encode(turning_png).decode(), memory_images(request))
            recalled = _default_json(request, self.references["point"]["render_record_material_id"])
            self.assertEqual(recalled["render"]["uniforms"], {"uX": 0.5})
            self.assertIn(self.references["point"]["candidate_id"], finishable(request))
            return self.finish(self.references["point"])

        def set_anchors(session: RenderSession) -> None:
            session.reference_anchors = (PixelRegion(left=0, top=0, right=1, bottom=1),)
            _execute(session)

        self.response = respond
        with (
            patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", _ParameterRenderer),
            patch("shader_deep.agents.generation.tools.optimize.optimize_uniforms", return_value=result) as optimize,
            patch("shader_deep.workflows.generation._execute", side_effect=set_anchors),
        ):
            outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "completed")
        self.assertEqual(optimize.call_args.kwargs["anchors"], ())
        self.assertEqual(optimize.call_args.kwargs["max_evaluations"], 75)
        index = json.loads((outcome.run_dir / "memory" / "index.json").read_text())["materials"]
        self.assertEqual(index[self.references["baseline"]["code_material_id"]]["source"]["operation"], "render_shader")
        for name in ("point", "winner"):
            material = self.references[name]
            for key in ("code_material_id", "preview_material_id", "result_material_id", "render_record_material_id"):
                self.assertEqual(index[material[key]]["source"]["operation"], "optimize_uniforms")
        for field in ("preview_material_id", "render_record_material_id"):
            with self.subTest(field=field):
                self._assert_recalled_point_requires(result, field)

    def _assert_recalled_point_requires(self, result: OptimizationResult, field: str) -> None:
        self.requests.clear()
        self.references.clear()
        original = GenerationContextMiddleware._prepare

        def strip(middleware: GenerationContextMiddleware, request: ModelRequest) -> ModelRequest:
            prepared = original(middleware, request)
            if "point" not in self.references:
                return prepared
            marker = f'"material_id": "{self.references["point"][field]}"'
            for message in prepared.messages:
                if not isinstance(message.content, list):
                    continue
                for i, block in enumerate(message.content):
                    if isinstance(block, dict) and block.get("text", "").startswith("{" + marker):
                        message.content.pop(i + 1)
                        return prepared
            msg = "预期的拐点材料未进入请求"
            raise AssertionError(msg)

        with (
            patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", _ParameterRenderer),
            patch("shader_deep.agents.generation.tools.optimize.optimize_uniforms", return_value=result),
            patch("shader_deep.workflows.generation._execute", wraps=_execute) as executed,
            patch.object(GenerationContextMiddleware, "_prepare", strip),
            self.assertRaisesRegex(ValueError, "生成请求"),
        ):
            run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        session = executed.call_args.args[0]
        self.assertIn(self.references["winner"]["candidate_id"], session.presented)
        self.assertNotIn(self.references["point"]["candidate_id"], session.presented)
        self.assertIsNone(session.selected)
        self.assertEqual(len(self.requests), 3)

    def test_planning_memory_rejects_reference_changed_after_capture(self) -> None:
        report = planning_report(self.root)
        prepared = _prepare_planning_generation(report, "S1", options=self.options)
        Path(prepared.inputs.reference_path).write_bytes(_preview("magenta"))
        with (
            patch("shader_deep.workflows.generation_from_planning._prepare_planning_generation", return_value=prepared),
            self.assertRaisesRegex(ValueError, "固定规划参考图与捕获时的字节不一致"),
        ):
            run_generation_from_planning(report, sketch_id="S1", options=self.options)
        self.assertEqual(self.requests, [])

    def test_planning_materials_and_optimizer_history_keep_image_feedback_bounded(self) -> None:
        report = planning_report(self.root)
        package = read_planning_package(report)
        snippet, revision = self._planning_materials(report)
        reference = _image_url(package.source.reference_bytes)
        point, other, winner = (_preview(color) for color in ("gray", "yellow", "pink"))
        optimization = OptimizationResult(
            status="improved",
            uniforms={"uX": 0.8},
            start_error=0.7,
            end_error=0.1,
            best_observed_error=0.1,
            evaluations=8,
            boundary_parameters=(),
            rejected_trials=0,
            baseline_render=PNG,
            best_render=winner,
            turning_points=(
                TurningPoint(evaluation=3, error=0.25, uniforms={"uX": 0.5}, png=point),
                TurningPoint(evaluation=5, error=0.18, uniforms={"uX": 0.7}, png=other),
            ),
        )

        def respond(request: dict[str, object]) -> dict[str, object]:
            images = memory_images(request)
            self.assertEqual(task_payloads(request)[0]["planning_scheme"]["selected"]["sketch_id"], "S1")
            step = ("render", "optimize", "read", "finish")[len(self.requests) - 1]
            if step == "render":
                self.assertEqual(images, [reference, _image_url(snippet.preview_png), _image_url(Path(revision.preview_path).read_bytes())])
                return self.call(
                    "render_shader",
                    {
                        "glsl_code": "uniform float uX;\nvoid mainImage(out vec4 c, in vec2 p) {c=vec4(uX);}",
                        "parameter_specs": [{"name": "uX", "type": "float", "default": 0.2, "min": 0.1, "max": 0.9}],
                    },
                )
            if step == "optimize":
                self.assertEqual(images, [reference, _image_url(PNG)])
                return self.call("optimize_uniforms", {"baseline_id": self.remember("baseline", request)["candidate_id"]})
            if step == "read":
                self.assertEqual(images, [reference, _image_url(winner)])
                receipt = self.remember("winner", request)
                first, second = receipt["optimization"]["turning_points"]
                self.references["point"] = first
                self.assertNotIn(first["candidate_id"], finishable(request))
                self.assertNotIn(second["candidate_id"], finishable(request))
                return self.calls(
                    ("read_materials", {"items": [{"id": first["preview_material_id"]}]}),
                    ("finish_shader", {"candidate_id": first["candidate_id"], "assessment": "回看尚未进入请求"}),
                )
            self.assertEqual(images, [reference, _image_url(winner), _image_url(point)])
            self.assertTrue(any(receipt["status"] == "invalid_selection" for receipt in memory_receipts(request) if "status" in receipt))
            archived = next(receipt for receipt in memory_receipts(request) if "optimization_material_id" in receipt)
            self.assertNotIn("optimization", archived)
            self.assertIn(self.references["point"]["candidate_id"], finishable(request))
            return self.finish(self.references["point"])

        self.response = respond
        with (
            patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", _ParameterRenderer),
            patch("shader_deep.agents.generation.tools.optimize.optimize_uniforms", return_value=optimization),
        ):
            outcome = run_generation_from_planning(
                report,
                sketch_id="S1",
                options=replace(self.options, time=1.5, optimize_parameters=True),
                verified_snippets=(snippet,),
                revision_candidate=revision,
                revision_guidance="局部调整颜色",
            )
        self.assertEqual(outcome.stop_reason, "completed")
        self.assertIsNotNone(outcome.selected_candidate)
        self.assertEqual(outcome.selected_candidate.id, self.references["point"]["candidate_id"])
        self.assertEqual(outcome.model_calls, 4)

    def _planning_materials(self, report: Path) -> tuple[VerifiedSnippet, CandidateRecord]:
        package = read_planning_package(report)
        probe = RiskProbe(target_ids=("F8",), reason="验证局部方法", context_mode="isolated_solid")
        binding = bind_local_probe(
            package,
            "S1",
            probe,
            freeze_workflow_review(scene_task()),
            PixelRegion(left=1, top=1, right=7, bottom=7),
            solid_rgba=(0.0, 0.0, 0.0, 1.0),
        )
        snippet = VerifiedSnippet(
            binding=binding,
            glsl_code=BASE_CODE,
            uniforms={},
            preview_png=_preview("white"),
            review_criteria_sha256=binding.criteria.criteria_sha256,
            review_report_sha256="a" * 64,
        )
        code, preview = self.root / "revision.glsl", self.root / "revision.png"
        code.write_text(BASE_CODE, encoding="utf-8")
        preview.write_bytes(_preview("orange"))
        return snippet, CandidateRecord(id="old", task_id="old", code_path=str(code), preview_path=str(preview))

    def test_read_allowance_is_shared_between_tools_in_the_same_batch(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                identity = memory_metadata(request)["reference_id"]
                items = [{"id": identity}] * 3
                return self.calls(("read_materials", {"items": items}), ("read_materials", {"items": items}))
            reads = [receipt for receipt in memory_receipts(request) if "materials" in receipt]
            statuses = [item["status"] for receipt in reads for item in material_entries(receipt)]
            self.assertEqual(statuses, ["read"] * 4 + ["error"] * 2)
            self.assertEqual(material_entries(reads[-1])[-1]["error"], "read_limit")
            return self.call("stop_generation", {"reason": "额度验证结束", "next_action": "provide_input"})

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.attempts, 0)
        self.assertEqual(outcome.stop_reason, "blocked")

    def test_finish_rejects_later_read_crop_and_render_in_the_same_batch(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                return self.call("render_shader", {"glsl_code": CODE_A})
            reference = self.remember("a", request)
            self.assertIn(reference["candidate_id"], finishable(request))
            return self.calls(
                ("finish_shader", {"candidate_id": reference["candidate_id"], "assessment": "已看完整预览"}),
                ("read_materials", {"items": [{"id": reference["preview_material_id"], "region": {"x": 0, "y": 0, "width": 1, "height": 1}}]}),
                ("render_shader", {"glsl_code": CODE_B}),
            )

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "completed")
        self.assertEqual(outcome.attempts, 1)
        index = json.loads((outcome.run_dir / "memory" / "index.json").read_text())
        self.assertFalse(any(item.get("derived_from") for item in index["materials"].values()))
        self.assertFalse((outcome.run_dir / "candidate-002.glsl").exists())

    def test_directory_and_crop_do_not_qualify_an_unpresented_candidate(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            step = ("render", "list", "crop", "full", "finish")[len(self.requests) - 1]
            if step == "render":
                return self.calls(("render_shader", {"glsl_code": CODE_A}), ("render_shader", {"glsl_code": CODE_B}))
            if step == "list":
                rendered = [receipt for receipt in memory_receipts(request) if receipt.get("status") == "rendered"]
                self.references.update(a=rendered[0], b=rendered[1])
                self.assertNotIn(rendered[0]["candidate_id"], finishable(request))
                self.assertIn(rendered[1]["candidate_id"], finishable(request))
                return self.call("list_materials", {"kind": "image"})
            reference = self.references["a"]
            if step in {"crop", "full"}:
                self.assertNotIn(reference["candidate_id"], finishable(request))
                item = {"id": reference["preview_material_id"]}
                if step == "crop":
                    item["region"] = {"x": 0, "y": 0, "width": 1, "height": 1}
                else:
                    self.assertTrue(any(receipt.get("status") == "invalid_selection" for receipt in memory_receipts(request)))
                return self.calls(
                    ("read_materials", {"items": [item]}),
                    ("finish_shader", {"candidate_id": reference["candidate_id"], "assessment": "不能在回看进入请求前选择"}),
                )
            self.assertIn(reference["candidate_id"], finishable(request))
            return self.finish(reference)

        self.response = respond
        outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "completed")
        if outcome.selected_candidate is None:
            self.fail("旧整图实际呈现后应可选择")
        self.assertEqual(outcome.selected_candidate.id, self.references["a"]["candidate_id"])

    def test_failed_model_request_does_not_commit_new_preview_qualification(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                return self.call("render_shader", {"glsl_code": CODE_A})
            reference = self.remember("a", request)
            self.assertIn(reference["candidate_id"], finishable(request))
            msg = "fixture model failed after preview request"
            raise RuntimeError(msg)

        self.response = respond
        with (
            patch("shader_deep.workflows.generation._execute", wraps=_execute) as executed,
            self.assertRaises(ModelConnectionError),
        ):
            run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        session = cast("RenderSession", executed.call_args.args[0])
        self.assertEqual(session.presented, set())
        self.assertIn(self.references["a"]["candidate_id"], session.successful)
        self.assertEqual(session.stop_reason, "error")

    def test_explicit_historical_result_preserves_source_and_judgment_on_readback(self) -> None:
        result = ResultRecord(
            id="old-result",
            task_id="G0",
            status="partial",
            summary="旧版局部检查",
            candidate_ids=("B7",),
            observations=("旧版倒影宽度过大",),
            hypotheses=("可能是坐标映射范围过宽",),
            recommendation="对照旧版局部再判断",
        )
        state = add_result(self.state, result)
        state = add_target(state, TargetRecord(version="T2", request="新一轮修正", reference_path="reference.PNG"))
        state = add_task(state, replace(state["tasks"]["G1"], id="G-related", target_version="T2", related_result_ids=(result.id,)))

        def respond(request: dict[str, object]) -> dict[str, object]:
            metadata = task_payloads(request)[0]
            refs = cast("list[dict[str, str]]", metadata["related_results"])
            self.assertEqual(refs[0]["result_id"], result.id)
            if len(self.requests) == 1:
                self.assertNotIn(result.observations[0], json.dumps(request, ensure_ascii=False))
                return self.call("read_materials", {"items": [{"id": refs[0]["material_id"]}]})
            self.check_historical_result(request, result.id)
            return self.call("stop_generation", {"reason": "已核对历史材料来源", "next_action": "provide_input"})

        self.response = respond
        outcome = run_generation(state, "G-related", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "blocked")
        self.assertEqual(outcome.attempts, 0)

    def check_historical_result(self, request: dict[str, object], result_id: str) -> None:
        objects = []
        for message in cast("list[dict[str, object]]", request["messages"]):
            if message["role"] == "tool" and isinstance(message["content"], list):
                objects.extend(json.loads(block["text"]) for block in message["content"] if isinstance(block, dict) and block.get("type") == "text")
        payload = next(item for item in objects if item.get("id") == result_id)
        self.assertEqual(payload["source_target_version"], "T1")
        self.assertEqual(payload["source_role"], "generation")
        self.assertEqual(payload["observations"], ["旧版倒影宽度过大"])
        self.assertEqual(payload["hypotheses"], ["可能是坐标映射范围过宽"])
