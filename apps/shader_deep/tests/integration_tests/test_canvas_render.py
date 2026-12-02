"""从真实画布进程编译、优化并重新渲染交付文件, 逐像素核对最终输出."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from shader_deep.web.canvas import CanvasRuns
from shader_deep.web.canvas_graph import CanvasState


class CanvasRenderTests(unittest.TestCase):
    def test_baked_uniforms_reproduce_selected_png(self) -> None:
        with io.BytesIO() as buffer, Image.new("RGBA", (8, 8), (255, 0, 0, 255)) as reference:
            reference.save(buffer, format="PNG")
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        source = {
            "code": "uniform float uRed;\nvoid mainImage(out vec4 c, in vec2 p) {c=vec4(uRed,0.,0.,1.);}",
            "specs": [{"name": "uRed", "type": "float", "min": 0, "max": 1, "default": 0}],
            "width": 8,
            "height": 8,
        }
        graph = {
            "nodes": [
                {"id": "ref", "type": "ref_png", "config": {"image": encoded}},
                {"id": "shader", "type": "glsl_source", "config": source},
                {"id": "opt", "type": "uniform_opt", "config": {"whitelist": "uRed", "maxEvaluations": 24}},
                {"id": "render", "type": "live_webgl", "config": {"time": 0}},
            ],
            "edges": [
                {"from": "shader", "fromPort": "glsl", "to": "opt", "toPort": "glsl"},
                {"from": "ref", "fromPort": "image", "to": "opt", "toPort": "ref"},
                {"from": "opt", "fromPort": "glsl", "to": "render", "toPort": "glsl"},
            ],
        }
        with tempfile.TemporaryDirectory() as temp:
            canvas = CanvasRuns(Path(temp))
            try:
                state = CanvasState.model_validate(canvas.start(json.dumps(graph).encode()))
                until = time.monotonic() + 60
                while state.status == "running" and time.monotonic() < until:
                    time.sleep(0.1)
                    state = CanvasState.model_validate(canvas.snapshot(state.id))
                self.assertEqual(state.status, "completed", state.error)
                self.assertIn("const float uRed", canvas.file(state.id, "opt", "glsl").read_text())
                with (
                    Image.open(canvas.file(state.id, "opt", "preview")) as optimized,
                    Image.open(canvas.file(state.id, "render", "preview")) as result,
                ):
                    self.assertEqual(optimized.tobytes(), result.tobytes())
                    self.assertEqual(result.size, (8, 8))
                    self.assertGreater(result.getpixel((4, 4))[0], 220)
            finally:
                canvas.close()
