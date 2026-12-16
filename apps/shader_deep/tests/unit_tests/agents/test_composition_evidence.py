"""核对候选、层序和参考测量的真实请求边界."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from shader_deep.api import run_generation_from_planning, run_planning_generation_comparison
from shader_deep.cli.generation import main
from shader_deep.domain.evidence import ImageRegion
from shader_deep.domain.generation_comparison import GenerationPlan
from shader_deep.domain.scene_observations import ReferenceMeasurement
from shader_deep.domain.scene_planning import CompositionConfirmation, CompositionDependencies
from shader_deep.infrastructure.storage.generation_planning_inputs import capture_planning_generation_inputs
from shader_deep.infrastructure.storage.observation_package import write_observation_package
from shader_deep.infrastructure.storage.planning_inputs import capture_planning_source
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads, tool_results
from tests.unit_tests.fixtures._planning_fixture import planning_report


class CompositionEvidenceTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", ThreadBoundRenderer))
        self.package = read_planning_package(planning_report(self.root, gaps=True))

    def test_replacement_keeps_same_method_but_requires_source_and_sampling_evidence(self) -> None:
        sketch = self.package.report.sketches[0]
        option = sketch.alternatives[0].model_copy(
            update={"dependencies": None, "choices": {"R9": ("M3",)}, "composition": "在前后两层交叠处重复取样。"}
        )
        old = sketch.model_copy(update={"alternatives": (option,)})
        path = write_planning_package(self.root / "legacy", self.package.source, self.package.report.model_copy(update={"sketches": (old,)}))
        package = read_planning_package(path)
        confirmation = CompositionConfirmation(
            planning_sha256=package.content_sha256,
            sketch_id="S1",
            alternative_index=0,
            dependencies=CompositionDependencies(layers=("E2", "E7"), sampling="绘制前圆前, 只读取后圆", basis="R9 仅关联两个圆"),
            interpretation="先算底色再绘制前圆, 禁止前圆自取样",
        )
        plans = (GenerationPlan(name="默认", sketch_id="S1"), GenerationPlan(name="替换", sketch_id="S1", alternative=0))
        with self.assertRaisesRegex(ValueError, "底层取样阶段"):
            run_planning_generation_comparison(path, plans, options=self.options)
        for invalid in (
            None,
            confirmation.model_copy(update={"planning_sha256": self.package.content_sha256}),
            confirmation.model_copy(update={"dependencies": confirmation.dependencies.model_copy(update={"layers": ("E7", "E7")})}),
        ):
            with self.assertRaises(ValueError):
                run_generation_from_planning(path, sketch_id="S1", alternative_index=0, options=self.options, composition_confirmation=invalid)
        self.assertEqual(self.requests, [])
        for memory in (False, True):
            self.requests.clear()
            result = run_generation_from_planning(
                path, sketch_id="S1", alternative_index=0, options=replace(self.options, visual_memory=memory), composition_confirmation=confirmation
            )
            self.assertIsNotNone(result.selected_candidate)
            for request in self.requests:
                view = task_payloads(request)[0]["planning_scheme"]
                if not isinstance(view, dict):
                    self.fail("缺少实际生效方案")
                self.assertEqual(view["selected"]["choices"]["R9"], ["M3"])
                evidence = view["composition_evidence"]
                self.assertEqual(evidence["default_read_only"], sketch.composition)
                self.assertEqual(evidence["effective"], option.composition)
                self.assertEqual(evidence["interpretation"], confirmation.interpretation)
                self.assertEqual(evidence["dependencies"]["layers"], ["E2", "E7"])
                self.assertEqual(view["selected"]["gaps"][0]["refs"], ["R9"])
                self.assertTrue(view["selected"]["observation_gaps"])
                self.assertEqual(view["method_sources"]["M3"]["R9"], {"participants": ["E7", "E2", "F8"], "participant_elements": ["E7", "E2"]})

        receipt = self.root / "confirmation.json"
        receipt.write_text(confirmation.model_dump_json(), encoding="utf-8")
        args = ["shader-deep", "--planning-report", str(path), "--sketch", "S1", "--alternative", "0", "--output-dir", str(self.root / "cli")]
        self.requests.clear()
        with patch.object(sys, "argv", args), contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 2)
            self.assertEqual(self.requests, [])
            args.extend(["--composition-confirmation", str(receipt)])
            self.assertEqual(main(), 0)
            self.assertTrue(self.requests)

    def test_implementation_evidence_belongs_to_the_actual_candidate_without_geometry_inference(self) -> None:
        # 离线替身只提供实际选中的代码和预览材料, 不评价其视觉正确性.
        variants = (
            "circle(p, 1.) + circle(p - 3., 2.)",
            "circle(p, 1.) + circle(p - 3., 1.)",
            "circle(p, 1.) + circle(p - 3., 2.) + circle(p - 8., 2.) + circle(p - 9., 3.)",
            "length(p) + sin(p.x)",
        )
        for expr in variants:
            self.requests.clear()
            code = "float circle(vec2 p,float r){return length(p)-r;} void mainImage(out vec4 c,in vec2 p){ c=vec4(" + expr + "); }"

            def reply(request: dict[str, object], shader: str = code) -> dict[str, object]:
                if not tool_results(request):
                    return self.call("render_shader", {"glsl_code": shader})
                return self.render_then_finish(request)

            self.response = reply
            result = run_generation_from_planning(self.package.directory, sketch_id="S1", options=self.options)
            facts = json.loads((result.run_dir / "run.json").read_bytes())["inputs"]["planning"]
            implementation = facts["implementation"]
            if result.selected_candidate is None:
                self.fail("没有选中预览")
            self.assertEqual(implementation["candidate_id"], result.selected_candidate.id)
            self.assertTrue(Path(implementation["code_path"]).is_relative_to(result.run_dir))
            self.assertEqual(Path(implementation["code_path"]).read_text().strip(), code)
            self.assertEqual(implementation["shared_geometry"], "unknown")
            sources = facts["method_sources"]
            self.assertEqual(set(sources), {"M1", "M2", "M3"})
            self.assertEqual((sources["M1"]["F3"]["owner"], sources["M1"]["F15"]["owner"]), (["E2"], ["E7"]))

    def test_measurements_keep_full_identity_and_no_implicit_member_or_optimization(self) -> None:
        seen = set()
        for number, rgb in enumerate(((160, 180, 210), (20, 40, 120))):
            root = self.root / f"image-{number}"
            package = read_planning_package(planning_report(root, color=(*rgb, 255)))
            manifest = package.source.observation_manifest
            window = ImageRegion(left=2, top=3, right=8, bottom=9)
            crop = ReferenceMeasurement(id="e002", kind="crop", region=window, question="局部小人", image_sha256=manifest.reference.sha256)
            stats = ReferenceMeasurement(
                id="e003",
                kind="region_stats",
                region=window,
                question="检测底色",
                image_sha256=manifest.reference.sha256,
                mean_rgb=rgb,
                mean_luma=round(0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2], 3),
            )
            updated = manifest.model_copy(update={"reference_measurements": (crop, stats)})
            observation = write_observation_package(root / "measured", package.source.observations, updated, package.source.reference_bytes)
            source = capture_planning_source(observation, root / "capture", "保留测量")
            plan = write_planning_package(root / "record", source, package.report)
            captured = capture_planning_generation_inputs(plan, root / "prepare", "S1")
            self.assertEqual(captured.reference_anchors, ())
            self.requests.clear()
            run_generation_from_planning(plan, sketch_id="S1", options=replace(self.options, visual_memory=bool(number)))
            for request in self.requests:
                view = task_payloads(request)[0]["planning_scheme"]
                if not isinstance(view, dict):
                    self.fail("缺少实际生效方案")
                location, numeric = view["reference_measurements"]
                self.assertIsNone(location["member_id"])
                self.assertNotIn("mean_rgb", location)
                self.assertEqual(numeric["mean_rgb"], list(rgb))
                self.assertEqual(numeric["observation_sha256"], source.observation_sha256)
                self.assertEqual(numeric["image_sha256"], manifest.reference.sha256)
                seen.add((numeric["image_sha256"], numeric["id"]))
        self.assertEqual(len(seen), 2)
