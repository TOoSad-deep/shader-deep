"""验证比较材料进入选稿请求, 保留局部退步及非像素目标取舍."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.imaging.generation_comparison import compare_frames, comparison_frame, region_errors
from shader_deep.workflows.generation import run_generation
from tests.unit_tests.agents.test_context import BASE_CODE
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, tool_results


def _png(image: Image.Image) -> bytes:
    with io.BytesIO() as out:
        image.save(out, "PNG")
        return out.getvalue()


class CandidateComparisonTests(GenerationFixture):
    def test_actual_requests_compare_versions_and_allow_selecting_earlier_render(self) -> None:
        with Image.new("RGBA", (9, 9), "white") as ref:
            reference = _png(ref)
            ref.paste("black", (6, 6, 9, 9))
            changed = _png(ref)
        (self.root / "reference.PNG").write_bytes(reference)
        for memory in (False, True):
            self.requests.clear()
            with self.subTest(memory=memory), patch("shader_deep.agents.generation.tools.render.WebGL2Renderer") as renderer:
                renderer.return_value.render.side_effect = (changed, reference)
                self.response = self._two_renders_then_select_earlier
                options = replace(self.options, width=9, height=9, visual_memory=memory)
                result = run_generation(self.state, "G1", asset_root=self.root, options=options)
                self.assertEqual(result.stop_reason, "completed")
                self.assertTrue(result.selected_candidate.id.endswith("c001"))
                comparison = next(
                    json.loads(msg["content"])["candidate_pixel_comparisons"]
                    for msg in self.requests[-1]["messages"]
                    if isinstance(msg["content"], str) and msg["content"].startswith('{"render_conditions"')
                )
                first, second = comparison.values()
                self.assertEqual(first["tile_white_rgb_mae"], [0.0] * 8 + [255.0])
                self.assertAlmostEqual(first["white_rgb_mae"], 255 / 9, places=2)
                self.assertEqual(second["white_rgb_mae"], 0.0)
                self.assertEqual(json.loads((result.run_dir / "run.json").read_text())["candidate_pixel_comparisons"], comparison)

    def _two_renders_then_select_earlier(self, request: dict[str, object]) -> dict[str, object]:
        done = [r for r in tool_results(request) if r.get("status") == "rendered"]
        if len(done) < 2:  # noqa: PLR2004  # 选稿用例需要两个渲染.
            return self.call("render_shader", {"glsl_code": BASE_CODE})
        return self.call("finish_shader", {"candidate_id": done[0]["candidate_id"], "assessment": "保留先前方案"})

    def test_independent_alpha_and_incompatible_canvas(self) -> None:
        with Image.new("RGBA", (1, 1), (0, 0, 0, 0)) as transparent, Image.new("RGBA", (1, 1), "white") as white:
            ref, cand = comparison_frame(_png(transparent)), comparison_frame(_png(white))
        self.assertEqual(compare_frames(ref, cand), {"sample_size": [1, 1], "white_rgb_mae": 0.0, "alpha_mae": 255.0})
        with Image.new("RGB", (3, 3)) as other:
            self.assertEqual(compare_frames(ref, comparison_frame(_png(other))), {})

    def test_full_resolution_patch_reports_target_and_unedited_area_separately(self) -> None:
        with Image.new("RGBA", (2, 1), "white") as image:
            reference = _png(image)
            image.putpixel((0, 0), (0, 0, 0, 255))
            image.putpixel((1, 0), (0, 0, 0, 0))
            candidate = _png(image)
        target = PixelRegion(left=0, top=0, right=1, bottom=1)
        self.assertEqual(
            region_errors(reference, candidate, target), {"inside": {"rgb_mae": 255, "alpha_mae": 0}, "outside": {"rgb_mae": 0, "alpha_mae": 255}}
        )
        whole = target.model_copy(update={"right": 2})
        self.assertEqual(region_errors(reference, candidate, whole), {"inside": {"rgb_mae": 127.5, "alpha_mae": 127.5}})
