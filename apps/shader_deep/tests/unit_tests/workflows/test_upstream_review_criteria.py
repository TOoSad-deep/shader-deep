"""参考标准整理、局部试验隔离和片段来源验证."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx2

from shader_deep.agents.generation.options import GenerationOptions
from shader_deep.api import run_generation_from_planning
from shader_deep.domain.local_probe import LocalProbeBinding, VerifiedSnippet, probe_dependency_digest
from shader_deep.domain.scene_planning import RiskProbe
from shader_deep.domain.visual_review import (
    DIMENSION_IDS,
    DimensionCriteria,
    PixelRegion,
    RequiredRegion,
    ReviewCoverage,
    ReviewRequest,
    ReviewSample,
    bind_review_criteria,
)
from shader_deep.infrastructure.llm.budget import RequestBudget, TokenBalance, meter_requests
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs, capture_planning_generation_inputs
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.workflows.planning.entry import run_planning
from shader_deep.workflows.planning.options import PlanningOptions
from shader_deep.workflows.planning.review_criteria import (
    NoLocalReviewChecksError,
    bind_local_probe,
    derive_local_review_request,
    draft_scene_review_criteria,
)
from tests.unit_tests.agents.test_native_analysis import NativeRoutingModel, call
from tests.unit_tests.agents.test_native_planning import PlanningModel, call as planning_call
from tests.unit_tests.fixtures._planning_fixture import planning_report, with_independent_gradient
from tests.unit_tests.infrastructure.test_config import OPENROUTER
from tests.unit_tests.infrastructure.test_openrouter_transport import _response


def scene_task(*, source: str = "F8") -> ReviewRequest:
    dimensions = {
        "color": DimensionCriteria(id="color", required_checks=("保留后圆的渐变", "保留前圆填充"), source_refs=(source, "F15")),
        "relations": DimensionCriteria(id="relations", required_checks=("核对交叠变化",), source_refs=("R9",)),
    }
    return ReviewRequest(
        scope="scene",
        protocol="visual_review_v2",
        target="整图",
        requirements="复现参考图",
        dimensions=tuple(
            dimensions.get(identity) or DimensionCriteria(id=identity, excluded_checks=("本次无其他要求",)) for identity in DIMENSION_IDS
        ),
    )


class UpstreamReviewCriteriaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.package = read_planning_package(planning_report(self.root))
        self.target = PixelRegion(left=1, top=1, right=7, bottom=7)

    def test_member_subrequirements_compile_to_separate_frozen_checks(self) -> None:
        result = {key: {"reason": "此维无适用检查"} for key in DIMENSION_IDS}
        result["shape"] = {
            "checks": [
                {
                    "check": "圆板直边",
                    "member_id": "E2",
                    "source_ref": "F8",
                    "additional_checks": ["圆板孔位", "圆板孔径"],
                    "region": self.target.model_dump(),
                    "tolerance": None,
                }
            ]
        }
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", result)])
        request = draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model, member_checks=True)
        criteria = bind_review_criteria(request, "rules", "profile")
        self.assertEqual({x.check for x in criteria.checks}, {"圆板直边", "圆板孔位", "圆板孔径"})
        self.assertEqual(len({x.stable_key for x in criteria.checks}), 3)
        self.assertEqual([x.region for x in request.coverage.required_regions], [self.target] * 3)

    def test_organizer_uses_reference_only_and_rejects_unknown_observations(self) -> None:
        draft = scene_task()
        result = {"dimensions": [item.model_dump(mode="json") for item in draft.dimensions]}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", result)])
        criteria = draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model)
        self.assertEqual(criteria, draft)
        self.assertEqual(len(model.requests), 1)
        message = model.requests[0][-1]
        self.assertEqual(set(json.loads(message.content[0]["text"])), {"observations", "context_notes", "user_request", "reference_size"})
        self.assertEqual(message.content[1]["image_url"]["url"], self.package.source.reference_url)
        invalid = scene_task(source="F99")
        model = NativeRoutingModel(
            responses=[call("SceneCriteriaDraft", {"dimensions": [item.model_dump(mode="json") for item in invalid.dimensions]})]
        )
        with self.assertRaisesRegex(ValueError, "本轮观察 ID"):
            draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model)

    def test_organizer_keeps_reference_comparisons_and_only_user_supplied_limits(self) -> None:
        region = self.target.model_dump()
        rows = [
            {"check": "三弧线宽一致约33px, 沿各自弧长无可见粗细变化", "source_ref": "R9", "region": region, "tolerance": "线宽±1.5px"},
            {"check": "开口端点与参考一致", "source_ref": "F8", "region": None, "tolerance": "允许误差3px"},
            {"check": "圆盘半径18px", "source_ref": "user_requirement", "region": None, "tolerance": "圆心允许误差2px"},
            {"check": "3D 轮廓对应 F8", "source_ref": "F8", "region": None, "tolerance": None},
        ]
        slots = {identity: {"reason": "本例核对形状"} for identity in DIMENSION_IDS if identity != "shape"}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", {**slots, "shape": {"checks": rows}})])
        result = draft_scene_review_criteria(self.package.source.observation_dir, "圆盘半径18px。圆心允许误差2px。不允许误差3px。", model=model)
        shape = next(item for item in result.dimensions if item.id == "shape")
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(shape.tolerances, ("圆心允许误差2px",))
        self.assertEqual(shape.source_refs, ("R9", "F8", "user_requirement", "F8"))
        self.assertIn("三弧线宽一致", shape.required_checks[0])
        self.assertIn("沿各自弧长无可见粗细变化", shape.required_checks[0])
        self.assertNotIn("33", shape.required_checks[0])
        self.assertEqual(shape.required_checks[2:], ("圆盘半径18px", "3D 轮廓对应 F8"))
        self.assertEqual(result.coverage.required_regions[0].check, shape.required_checks[0])
        self.assertEqual(result.coverage.required_regions[0].region, self.target)

    def test_numeric_comparisons_preserve_counts_and_distinct_region_bindings(self) -> None:
        checks = (
            "核对3条弧线的端点方向和边缘质量",
            "比较3条弧线在(约20,30)处的端点方向和边缘质量",
            "比较3条弧线在(约60,70)处的端点方向和边缘质量",
        )
        region2 = PixelRegion(left=0, top=1, right=6, bottom=8)
        rows = [
            {"check": check, "source_ref": "F8", "region": region.model_dump() if region else None, "tolerance": None}
            for check, region in zip(checks, (None, self.target, region2), strict=True)
        ]
        slots = {identity: {"reason": "本例核对形状"} for identity in DIMENSION_IDS if identity != "shape"}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", {**slots, "shape": {"checks": rows}})])
        result = draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model)
        shape = next(item for item in result.dimensions if item.id == "shape")
        self.assertEqual(shape.required_checks[0], checks[0])
        self.assertNotEqual(shape.required_checks[1], shape.required_checks[2])
        for restored, region, bound in zip(shape.required_checks[1:], (self.target, region2), result.coverage.required_regions, strict=True):
            self.assertIn("3条弧线", restored)
            self.assertIn("端点方向和边缘质量", restored)
            self.assertNotRegex(restored, "20|30|60|70")
            self.assertEqual((bound.check, bound.region), (restored, region))

    def test_strict_organizer_binds_check_source_and_region_in_one_row(self) -> None:
        check = {"check": "核对参考色", "source_ref": "F8", "region": self.target.model_dump(), "tolerance": "每通道相差小于 2"}
        arguments = {identity: {"reason": "本次仅核对颜色"} for identity in DIMENSION_IDS if identity != "color"}
        arguments["color"] = {"checks": [check]}

        failures = iter((False, True, False))

        def respond(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            if next(failures):
                msg = "临时断流"
                raise httpx2.RemoteProtocolError(msg)
            payload = json.loads(request.content)
            tool = payload["tools"][0]["function"]
            self.assertTrue(tool["strict"])
            self.assertEqual(set(tool["parameters"]["required"]), set(DIMENSION_IDS))
            choices = tool["parameters"]["properties"]["color"]["anyOf"]
            self.assertEqual({tuple(item["required"]) for item in choices}, {("checks",), ("reason",)})
            checks = next(item["properties"]["checks"] for item in choices if "checks" in item["properties"])
            self.assertEqual(checks["minItems"], 1)
            row = checks["items"]
            self.assertFalse(row["additionalProperties"])
            self.assertEqual(set(row["required"]), {"check", "source_ref", "region", "tolerance"})
            self.assertEqual(row["properties"]["check"]["minLength"], 1)
            self.assertNotIn("pattern", row["properties"]["check"])
            self.assertEqual(row["properties"]["source_ref"]["pattern"], r"^(?:[EFR][1-9][0-9]*|user_requirement)$")
            self.assertNotIn('"pattern": "\\\\S"', json.dumps(tool["parameters"]))
            fixture = _response(
                request,
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "organize", "type": "function", "function": {"name": "SceneCriteriaDraft", "arguments": json.dumps(arguments)}}
                    ],
                },
                streaming=False,
            )
            return httpx2.Response(
                200,
                request=request,
                json={**fixture.json(), "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
            )

        with patch.dict(os.environ, OPENROUTER, clear=True), patch("httpx2.Client.send", autospec=True, side_effect=respond) as transport:
            result = draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图。每通道相差小于 2。")
            meter = RequestBudget(TokenBalance(100_000, None, 0, 0, 0, 0), None, lambda _: None)
            with meter_requests(meter), patch("shader_deep.infrastructure.llm.transport.sleep"):
                self.assertEqual(draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图。每通道相差小于 2。"), result)
        self.assertEqual(transport.call_count, 3)
        self.assertEqual((meter.balance.attempts, meter.balance.unconfirmed, meter.balance.output_used), (2, 1, 2))
        color = next(row for row in result.dimensions if row.id == "color")
        self.assertEqual((color.required_checks, color.source_refs, color.tolerances), (("核对参考色",), ("F8",), ("每通道相差小于 2",)))
        self.assertEqual(result.coverage.required_regions[0].region, self.target)
        for invalid in (
            {"content": arguments["content"], "layout": arguments["layout"]},
            {**arguments, "color": {"checks": []}},
            {**arguments, "color": {"checks": [{**check, "source_ref": "F99"}]}},
            {**arguments, "color": {"checks": [{**check, "check": " \t"}]}},
            {**arguments, "color": {"checks": [check], "reason": "不应同时排除"}},
        ):
            model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", invalid)])
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model)

    def test_local_criteria_retains_exact_checks_and_drops_unrelated_sources(self) -> None:
        inside = PixelRegion(left=2, top=2, right=4, bottom=4)
        outside = PixelRegion(left=6, top=6, right=8, bottom=8)
        sample = ReviewSample(label="双侧可测", reference_region=self.target, rendered_region=inside)
        samples = (
            sample,
            ReviewSample(label="参考超出选区", reference_region=outside, rendered_region=inside),
            ReviewSample(label="候选超出选区", reference_region=inside, rendered_region=outside),
        )
        scene = bind_review_criteria(scene_task().model_copy(update={"samples": samples}), "rules", "scene")
        probe = RiskProbe(target_ids=("E2",), reason="核对后圆", context_mode="isolated_solid")
        canvas = PixelRegion(left=0, top=0, right=32, bottom=24)
        request = derive_local_review_request(scene, probe, self.package.source.observations, self.target, canvas=canvas)
        local = bind_review_criteria(request, "rules", "element")
        self.assertEqual(local.request.target_kind, "element")
        self.assertEqual(local.request.samples, (sample,))
        self.assertEqual(local.checks, scene.checks[:1])
        color = next(item for item in request.dimensions if item.id == "color")
        self.assertEqual(color.excluded_checks, ("保留前圆填充",))
        self.assertEqual((request.coverage.reference_window, request.coverage.rendered_window), (canvas, canvas))
        self.assertEqual(request.coverage.required_regions[0].region, self.target)
        replaced = bind_review_criteria(scene_task(source="E2").model_copy(update={"samples": samples}), "rules", "scene")
        self.assertNotEqual(replaced.criteria_sha256, scene.criteria_sha256)

    def test_revision_adds_applicable_checks_and_retains_unrelated_manual_criteria(self) -> None:
        original = scene_task()
        color = next(row for row in original.dimensions if row.id == "color")
        original_relations = DimensionCriteria(id="relations", excluded_checks=("原先没有可比的遮挡",))
        canvas = PixelRegion(left=0, top=0, right=32, bottom=24)
        retained_region = RequiredRegion(dimension="color", check=color.required_checks[1], region=self.target)
        previous = original.model_copy(
            update={
                "dimensions": tuple(
                    color.model_copy(update={"tolerances": ("原人工容差", "共同容差")})
                    if row.id == "color"
                    else original_relations
                    if row.id == "relations"
                    else row
                    for row in original.dimensions
                ),
                "coverage": ReviewCoverage(reference_window=canvas, rendered_window=canvas, required_regions=(retained_region,)),
            }
        )
        proposed: dict[str, object] = {identity: {"reason": "本次未涉及"} for identity in DIMENSION_IDS}
        proposed["color"] = {"checks": [{"check": "核对后圆颜色", "source_ref": "F8", "region": None, "tolerance": "新颜色容差"}]}
        proposed["relations"] = {"checks": [{"check": "核对遮挡", "source_ref": "R9", "region": None, "tolerance": None}]}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", proposed)])
        result = draft_scene_review_criteria(
            self.package.source.observation_dir, previous.requirements, model=model, previous=previous, affected_sources=("F8", "R9")
        )
        dimensions = {row.id: row for row in result.dimensions}
        self.assertEqual(dimensions["color"].required_checks, ("保留前圆填充", "核对后圆颜色"))
        self.assertEqual(dimensions["color"].tolerances, ("原人工容差", "共同容差"))
        self.assertEqual(dimensions["relations"].required_checks, ("核对遮挡",))
        self.assertEqual(dimensions["relations"].excluded_checks, ())
        self.assertEqual(result.coverage.required_regions, (retained_region,))
        self.assertEqual(dimensions["layout"], next(row for row in previous.dimensions if row.id == "layout"))

    def test_organizer_validates_coverage_and_local_probe_keeps_required_context(self) -> None:
        scene = scene_task()
        required = {"dimension": "relations", "check": "核对交叠变化", "region": {"left": 0, "top": 0, "right": 12, "bottom": 8}}
        response = {"dimensions": [item.model_dump(mode="json") for item in scene.dimensions], "required_regions": [required]}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", response)])
        actual = draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model)
        frozen = bind_review_criteria(actual, "rules", "scene")
        probe = RiskProbe(target_ids=("R9",), reason="检验交互", context_mode="proxy_context")
        local = derive_local_review_request(frozen, probe, self.package.source.observations, self.target, canvas=actual.coverage.reference_window)
        self.assertEqual(local.coverage.required_regions, actual.coverage.required_regions)
        self.assertFalse(self.target.covers(local.coverage.required_regions[0].region))
        invalid = {**required, "region": {**required["region"], "right": 33}}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", {**response, "required_regions": [invalid]})])
        with self.assertRaisesRegex(ValueError, "位于固定参考 PNG 内"):
            draft_scene_review_criteria(self.package.source.observation_dir, "复现参考图", model=model)

    def test_context_binding_and_verified_snippet_require_specific_sources(self) -> None:
        scene = bind_review_criteria(scene_task(), "rules", "scene")
        plan = self.package
        for mode, context in (
            ("isolated_solid", {"solid_rgba": (0.0, 0.0, 0.0, 1.0)}),
            ("proxy_context", {"proxy_context": "后圆作为代理底色"}),
            ("scene_baseline_patch", {"baseline_glsl": "head; fragment; tail", "patch_source": "fragment"}),
        ):
            with self.subTest(mode=mode):
                probe = RiskProbe(target_ids=("R9",), reason="核对交叠", context_mode=mode)
                binding = bind_local_probe(plan, "S1", probe, scene, self.target, **context)
                self.assertEqual(binding.planning_sha256, plan.content_sha256)
                self.assertEqual((binding.width, binding.height, binding.time), (32, 24, 1.5))
                self.assertEqual(binding.mechanism_ids, ("M3",))
                self.assertEqual(binding.criteria.checks[0].source_ref, "R9")
                mutable = {"u_gain": 0.25}
                snippet = VerifiedSnippet(
                    binding=binding,
                    glsl_code="void mainImage(...) {}",
                    uniforms=mutable,
                    preview_png=plan.source.reference_bytes,
                    review_criteria_sha256=binding.criteria.criteria_sha256,
                    review_report_sha256="a" * 64,
                )
                mutable["u_gain"] = 0.75
                self.assertEqual(snippet.metadata()["uniforms"], {"u_gain": 0.25})
        with self.assertRaisesRegex(ValueError, "精确出现一次"):
            LocalProbeBinding.model_validate({**binding.model_dump(), "baseline_glsl": "fragment; fragment"})

    def test_removing_all_checks_from_one_target_marks_its_probe_obsolete(self) -> None:
        scene = bind_review_criteria(scene_task(source="F3"), "rules", "scene")
        probe = RiskProbe(target_ids=("F8",), reason="检验渐变", context_mode="proxy_context")
        with self.assertRaises(NoLocalReviewChecksError):
            derive_local_review_request(
                scene, probe, self.package.source.observations, self.target, canvas=PixelRegion(left=0, top=0, right=32, bottom=24)
            )

    def _verified(self, *, proxy_context: str | None = None) -> VerifiedSnippet:
        scene = bind_review_criteria(scene_task(), "rules", "scene")
        probe = RiskProbe(target_ids=("F8",), reason="检验渐变", context_mode="isolated_solid" if proxy_context is None else "proxy_context")
        binding = bind_local_probe(
            self.package,
            "S1",
            probe,
            scene,
            self.target,
            solid_rgba=(0.0, 0.0, 0.0, 1.0) if proxy_context is None else None,
            proxy_context=proxy_context,
        )
        return VerifiedSnippet(
            binding=binding,
            glsl_code="void mainImage(out vec4 c, in vec2 p) { c = vec4(1.0); }",
            uniforms={},
            preview_png=self.package.source.reference_bytes,
            review_criteria_sha256=binding.criteria.criteria_sha256,
            review_report_sha256="a" * 64,
        )

    def _scene(self, directory: Path, snippet: VerifiedSnippet, *, time: float = 1.5, alternative_index: int | None = None) -> CapturedPlanningInputs:
        run = Path(tempfile.mkdtemp(dir=self.root))
        return capture_planning_generation_inputs(
            directory,
            run,
            "S1",
            alternative_index=alternative_index,
            options=GenerationOptions(width=32, height=24, time=time),
            verified_snippets=(snippet,),
        )

    def test_public_capture_rejects_foreign_reference_and_wrong_frame(self) -> None:
        snippet = self._verified()
        foreign = planning_report(self.root / "foreign", color=(0, 0, 0, 255))
        with self.assertRaisesRegex(ValueError, "参考图、目标方法依赖或渲染条件"):
            self._scene(foreign, snippet)
        with self.assertRaisesRegex(ValueError, "参考图、目标方法依赖或渲染条件"):
            self._scene(self.package.directory, snippet, time=0.5)
        legacy = replace(snippet, binding=snippet.binding.model_copy(update={"dependency_sha256": None}))
        self.assertEqual(self._scene(self.package.directory, legacy).verified_snippets[0].code, snippet.glsl_code)

    def test_pilot_probe_cannot_cross_composition_or_alternative_changes(self) -> None:
        baseline, baseline_snippet = self.package, self._verified()
        self.package = read_planning_package(planning_report(self.root / "pilot", probe_reuse_scope="selected_plan"))
        report = self.package.report
        sketch = report.sketches[0]
        changes = (
            ("order", "先画 [[E7]], 再于其前方画 [[E2]]。沿用原方法计算交叠。"),
            ("angle", sketch.composition + "将渐变方向顺时针旋转 6°。"),
        )
        directories = tuple(
            write_planning_package(
                self.root / name,
                self.package.source,
                report.model_copy(update={"sketches": (sketch.model_copy(update={"composition": composition}),)}),
            )
            for name, composition in changes
        )
        for proxy in (None, "分别求值后层渐变及暴露的边缘, 保留前圆颜色"):
            snippet = self._verified(proxy_context=proxy)
            for (name, _), directory in zip(changes, directories, strict=True):
                with self.subTest(proxy=proxy, change=name), self.assertRaisesRegex(ValueError, "目标方法依赖"):
                    self._scene(directory, snippet)
            with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                self._scene(self.package.directory, snippet, alternative_index=0)
            with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                self._scene(baseline.directory, snippet)
            with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                self._scene(self.package.directory, snippet, time=0.5)
            data = snippet.binding.model_dump(exclude={"dependency_sha256", "probe_reuse_scope"})
            legacy = replace(snippet, binding=LocalProbeBinding.model_validate(data))
            self.assertEqual(self._scene(self.package.directory, legacy).verified_snippets[0].code, snippet.glsl_code)
            with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                self._scene(self.package.directory, legacy, alternative_index=0)
        with self.assertRaisesRegex(ValueError, "目标方法依赖"):
            self._scene(self.package.directory, baseline_snippet)

    def _confirm_gradient(self) -> None:
        report = self.package.report
        sketch = with_independent_gradient(report.sketches[0])
        path = write_planning_package(self.root / "independent", self.package.source, report.model_copy(update={"sketches": (sketch,)}))
        self.package = read_planning_package(path)

    def _legacy_probe(self, snippet: VerifiedSnippet) -> VerifiedSnippet:
        source = self.package.source
        digest = probe_dependency_digest(
            source.observations,
            self.package.select("S1"),
            snippet.binding.target_ids,
            reference_sha256=source.observation_manifest.reference.sha256,
            request=source.request,
        )
        return replace(snippet, binding=snippet.binding.model_copy(update={"composition_version": None, "dependency_sha256": digest}))

    def test_proxy_v2_rechecks_layer_order_while_solid_remains_independent(self) -> None:
        self._confirm_gradient()
        report = self.package.report
        sketch = report.sketches[0]
        reordered = with_independent_gradient(sketch.model_copy(update={"composition": "先画 [[E7]], 再画 [[E2]]。"}))
        other = write_planning_package(self.root / "reordered", self.package.source, report.model_copy(update={"sketches": (reordered,)}))
        proxy = self._verified(proxy_context="读取后圆色场")
        solid = self._verified()
        self.assertEqual(self._scene(other, solid).verified_snippets[0].code, solid.glsl_code)
        altered = replace(solid, binding=solid.binding.model_copy(update={"solid_rgba": (1.0, 1.0, 1.0, 1.0)}))
        with self.assertRaisesRegex(ValueError, "目标方法依赖"):
            self._scene(other, altered)
        self.assertEqual(self._scene(self.package.directory, proxy).verified_snippets[0].code, proxy.glsl_code)
        stale = replace(proxy, binding=proxy.binding.model_copy(update={"proxy_context": "改为读取前圆色场"}))
        with self.assertRaisesRegex(ValueError, "目标方法依赖"):
            self._scene(self.package.directory, stale)
        # v1 只有目标指纹, 不具备组合依据.
        legacy = self._legacy_probe(proxy)
        self.assertEqual(self._scene(self.package.directory, legacy).verified_snippets[0].code, legacy.glsl_code)
        for probe in (legacy, proxy):
            with self.subTest(version=probe.binding.composition_version), self.assertRaisesRegex(ValueError, "目标方法依赖"):
                self._scene(other, probe)

    def test_public_entry_rejects_solid_when_composition_or_isolation_inputs_change(self) -> None:
        self._confirm_gradient()
        solid = self._verified()
        report = self.package.report
        sketch = report.sketches[0]
        proof = sketch.solid_isolation
        self.assertIsNotNone(proof)
        changed = sketch.model_copy(update={"composition": "[[F8]] 每像素读取 [[E7]] 的实际底色, 禁止常量替代。"})
        changed_inputs = proof.model_copy(update={"features": {"F8": "仅按圆心的固定颜色填充"}})
        variants = {
            "stale": changed,
            "unknown": changed.model_copy(update={"solid_isolation": None}),
            "different": sketch.model_copy(update={"solid_isolation": changed_inputs}),
        }
        options = GenerationOptions(width=32, height=24, time=1.5, output_dir=self.root / "attempts")
        with patch("shader_deep.workflows.generation_from_planning._run_session") as session:
            for name, updated in variants.items():
                path = write_planning_package(self.root / name, self.package.source, report.model_copy(update={"sketches": (updated,)}))
                with self.subTest(variant=name), self.assertRaisesRegex(ValueError, "目标方法依赖"):
                    run_generation_from_planning(path, sketch_id="S1", options=options, verified_snippets=(solid,))
            session.assert_not_called()

    def test_legacy_and_unproven_solid_stay_on_the_original_selection(self) -> None:
        package = self.package
        unproven = self._verified()
        legacy = self._legacy_probe(unproven)
        no_digest = replace(legacy, binding=legacy.binding.model_copy(update={"dependency_sha256": None}))
        self._confirm_gradient()
        for snippet in (unproven, legacy, no_digest):
            self.assertEqual(self._scene(package.directory, snippet).verified_snippets[0].code, snippet.glsl_code)
            for directory, index in ((package.directory, 0), (self.package.directory, None)):
                with self.subTest(version=snippet.binding.composition_version, index=index), self.assertRaisesRegex(ValueError, "目标方法依赖"):
                    self._scene(directory, snippet, alternative_index=index)
        self.assertEqual(read_planning_package(package.directory, expected_planning_sha256=package.content_sha256).report, package.report)
        verified = self._verified()
        self.assertEqual(self._scene(self.package.directory, verified, alternative_index=0).verified_snippets[0].code, verified.glsl_code)
        for binding in (self._legacy_probe(verified).binding, verified.binding.model_copy(update={"dependency_sha256": None})):
            with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                self._scene(self.package.directory, replace(verified, binding=binding), alternative_index=0)

    def test_public_pilot_planning_persists_scope_when_source_is_old(self) -> None:
        legacy = self.package
        old_observation = legacy.source.observation
        old_constraints = (legacy.directory / "generation_constraints.json").read_bytes()
        baseline_snippet = self._verified(proxy_context="固定底层颜色")
        report = legacy.report
        sketch = report.sketches[0]
        reordered = sketch.model_copy(update={"composition": "先画 [[E7]], 再画 [[E2]]。现场仍用原方法。"})
        reports = (report, report.model_copy(update={"sketches": (reordered,)}))
        packages = []
        with patch.dict(os.environ, {"SHADER_DEEP_TEMPLATE_REUSE_PILOT": "1"}):
            for submission in reports:
                model = PlanningModel(responses=[planning_call("save_planning_draft", {"report": submission.model_dump(mode="json")})])
                outcome = run_planning(
                    legacy.source.observation_dir,
                    legacy.source.request,
                    options=PlanningOptions(output_dir=self.root / "pilot-runs"),
                    generation_options=GenerationOptions(width=40, height=30, time=1.5),
                    model=model,
                    expected_observation_sha256=old_observation.content_sha256,
                )
                self.assertIsNotNone(outcome.report_dir)
                packages.append(outcome.report_dir)
        with patch.dict(os.environ, {"SHADER_DEEP_TEMPLATE_REUSE_PILOT": "0"}):
            first, second = (read_planning_package(path) for path in packages)
            self.assertEqual((first.source.probe_reuse_scope, second.source.probe_reuse_scope), ("selected_plan", "selected_plan"))
            self.assertEqual(first.source.observation.files, old_observation.files)
            self.assertEqual(first.report, legacy.report)
            self.assertNotEqual(first.content_sha256, legacy.content_sha256)
            self.package = first
            snippet = self._verified(proxy_context="固定底层颜色")
            self.assertEqual(self._scene(first.directory, snippet).verified_snippets[0].code, snippet.glsl_code)
            for directory, rejected in ((second.directory, snippet), (legacy.directory, snippet), (first.directory, baseline_snippet)):
                with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, "目标方法依赖"):
                    self._scene(directory, rejected)
        self.assertEqual((legacy.directory / "generation_constraints.json").read_bytes(), old_constraints)
        self.assertIsNone(read_planning_package(legacy.directory, expected_planning_sha256=legacy.content_sha256).source.probe_reuse_scope)

    def test_public_capture_reuses_only_unchanged_target_methods(self) -> None:
        self._confirm_gradient()
        snippet = self._verified()
        report = self.package.report
        for method_id in ("M2", "M3"):
            changed = tuple(item.model_copy(update={"method": "改用分段插值。"}) if item.id == method_id else item for item in report.mechanisms)
            directory = write_planning_package(self.root / method_id, self.package.source, report.model_copy(update={"mechanisms": changed}))
            if method_id == "M2":
                with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                    self._scene(directory, snippet)
            else:
                self.assertEqual(self._scene(directory, snippet).verified_snippets[0].code, snippet.glsl_code)
                patch_probe = RiskProbe(target_ids=("F8",), reason="在整图内检验", context_mode="scene_baseline_patch")
                patch_binding = bind_local_probe(
                    self.package,
                    "S1",
                    patch_probe,
                    bind_review_criteria(scene_task(), "rules", "scene"),
                    self.target,
                    baseline_glsl=snippet.glsl_code,
                    patch_source="vec4(1.0)",
                )
                patch_snippet = replace(snippet, binding=patch_binding, review_criteria_sha256=patch_binding.criteria.criteria_sha256)
                with self.assertRaisesRegex(ValueError, "目标方法依赖"):
                    self._scene(directory, patch_snippet)
        sketch = report.sketches[0]
        changed_sketch = sketch.model_copy(update={"default": {**sketch.default, "F8": ("M1",)}})
        directory = write_planning_package(
            self.root / "change-method", self.package.source, report.model_copy(update={"sketches": (changed_sketch,)})
        )
        with self.assertRaisesRegex(ValueError, "目标方法依赖"):
            self._scene(directory, snippet)
