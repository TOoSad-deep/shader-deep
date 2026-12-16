"""模拟生成模型, 通过真实 WebGL2 核对跨轮参数、局部差分和硬保护."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy, RevisionTarget
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.rendering import WebGL2Renderer
from shader_deep.workflows.generation_from_planning import run_generation_from_planning
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads, tool_results
from tests.unit_tests.fixtures._planning_fixture import planning_report

_SOURCE = """uniform float uLevel;
void mainImage(out vec4 color, in vec2 p) {
    float factor = p.x < 16.0 ? 0.25 : 1.0;
    color = vec4(uLevel * factor, 0.0, 0.0, 1.0);
}
"""
_LEVEL = {"uLevel": 0.75}
_TARGET = PixelRegion(left=0, top=0, right=16, bottom=24)


class VisualRevisionTests(GenerationFixture):
    def test_patch_reuses_real_frame_and_uniform_without_redrawing_parent(self) -> None:
        report = planning_report(self.root)
        package = read_planning_package(report)
        previous = self.root / "run-previous"
        previous.mkdir()
        code, preview, settings = previous / "old.glsl", previous / "old.png", previous / "old.json"
        code.write_text(_SOURCE)
        with WebGL2Renderer() as renderer:
            png = renderer.render(_SOURCE, 32, 24, 1.5, uniforms=_LEVEL)
        preview.write_bytes(png)
        spec = ParameterSpec(name="uLevel", type="float", default=0.2, min=0.0, max=1.0, target_ref="R9")
        CandidateParameters(specs=(spec,), uniforms=_LEVEL).save(settings, code, preview, time=1.5)
        parent = CandidateRecord(id="C1", task_id="G1", code_path=str(code), preview_path=str(preview), render_record_path=str(settings))
        lock = RevisionLock(
            region=PixelRegion(left=16, top=0, right=32, bottom=24),
            candidate_id="run-previous:C1",
            preview_sha256=hashlib.sha256(png).hexdigest(),
            preview_path=str(preview),
        )
        policy = RevisionPolicy(
            baseline_id=lock.candidate_id,
            native_id=parent.id,
            editable=True,
            width=32,
            height=24,
            time=1.5,
            code_sha256=hashlib.sha256(code.read_bytes()).hexdigest(),
            preview_sha256=lock.preview_sha256,
            render_record_sha256=hashlib.sha256(settings.read_bytes()).hexdigest(),
            planning_sha256=package.content_sha256,
            observation_sha256=package.source.observation_sha256,
            sketch_id="S1",
            targets=(RevisionTarget(key="R9", regions=(_TARGET,), reliable=True),),
            locks=(lock,),
        )

        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                approved = task_payloads(request)[0]["approved_revision"]
                self.assertEqual(approved["baseline_glsl"], _SOURCE)
                self.assertEqual(approved["parameterized_render"]["render"]["uniforms"], _LEVEL)
                self.assertIn(base64.b64encode(png).decode(), json.dumps(request))
                return self.call(
                    "patch_shader",
                    {
                        "baseline_id": approved["baseline_candidate_id"],
                        "target_ref": "R9",
                        "region": _TARGET.model_dump(),
                        "old_text": "0.25",
                        "new_text": "0.5",
                        "expected_change": "仅提亮左半幅",
                    },
                )
            receipt = tool_results(request)[-1]
            self.assertEqual(receipt["status"], "rendered", receipt)
            self.assertIn(base64.b64encode(Path(receipt["preview_path"]).read_bytes()).decode(), json.dumps(request))
            return self.call("finish_shader", {"candidate_id": receipt["candidate_id"], "assessment": "右半幅保持不变", "remaining_targets": []})

        self.response = respond
        options = replace(self.options, time=1.5, visual_memory=True, optimize_parameters=True, scoped_refinements=True, max_attempts=1)
        # 转发至真实渲染器, 单独统计第二轮实际绘制次数, 避免仅靠尝试计数漏掉起点重绘.
        with patch.object(WebGL2Renderer, "render", autospec=True, side_effect=WebGL2Renderer.render) as draw:
            outcome = run_generation_from_planning(report, sketch_id="S1", options=options, revision_candidate=parent, revision_policy=policy)
        self.assertEqual((outcome.stop_reason, outcome.attempts, draw.call_count), ("completed", 1, 1))
        self.assertEqual(draw.call_args.kwargs["uniforms"], _LEVEL)
        selected = outcome.selected_candidate
        self.assertIsNotNone(selected)
        self.assertEqual(json.loads(Path(selected.render_record_path).read_bytes())["render"]["uniforms"], _LEVEL)
        self.assertEqual(Path(selected.code_path).read_text(), _SOURCE.replace("0.25", "0.5"))
        with Image.open(preview) as before, Image.open(selected.preview_path) as after:
            self.assertAlmostEqual(after.getpixel((1, 1))[0], 96, delta=1)
            self.assertAlmostEqual(after.getpixel((31, 1))[0], 191, delta=1)
            self.assertEqual(before.getpixel((31, 1)), after.getpixel((31, 1)))
        snapshot = json.loads((outcome.run_dir / "run.json").read_bytes())
        self.assertEqual(snapshot["revision_presented_at"], 1)
        evidence = snapshot["revision_evidence"][selected.id]
        self.assertEqual((evidence["parent_id"], evidence["baseline_id"]), (policy.baseline_id, policy.baseline_id))
        self.assertEqual(evidence["direct"], evidence["cumulative"])
        self.assertEqual(evidence["direct"]["target_changed_pixels"], {"R9": 16 * 24})
        self.assertEqual(evidence["direct"]["outside_target_changed_pixels"], 0)
        self.assertEqual(evidence["locks"][0]["result"], "passed")
