"""使用真实 Chromium WebGL2 执行 Shader, 独立解码 PNG 验证像素."""

from __future__ import annotations

from io import BytesIO
from typing import ClassVar
from unittest import TestCase

from PIL import Image, ImageChops

from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.optimization import ProtectedRegion, optimize_uniforms
from shader_deep.rendering import RenderError, WebGL2Renderer

RED = "void mainImage(out vec4 c, in vec2 p) { c = vec4(1.0, 0.0, 0.0, 1.0); }"
PARAMETRIC_GRADIENT = """uniform float u_red;
void mainImage(out vec4 c, in vec2 p) { c = vec4(u_red, p.y / iResolution.y, iTime, 1.0); }
"""
PARAMETRIC_HIGHLIGHT = """uniform float u_gain;
void mainImage(out vec4 c, in vec2 p) {
    vec2 uv = vec2(p.x, iResolution.y - p.y) / iResolution.xy;
    float circle = step(distance(uv, vec2(0.5)), 0.4);
    float highlight = 1.0 - smoothstep(0.025, 0.10, distance(uv, vec2(0.35, 0.35)));
    float gray = 0.1 + 0.3 * circle + u_gain * highlight;
    // The 4K guard must reject a one-pixel regression that the sampled target misses.
    if (ivec2(p) == ivec2(3511, 2048) && u_gain < 0.05) gray += 0.4;
    c = vec4(vec3(gray), 1.0);
}
"""


class WebGL2RenderTests(TestCase):
    renderer: ClassVar[WebGL2Renderer]

    @classmethod
    def setUpClass(cls) -> None:
        cls.renderer = WebGL2Renderer()
        cls.renderer.__enter__()
        cls.addClassCleanup(cls.renderer.close)

    def image(self, code: str, width: int = 32, height: int = 24, time: float = 0.0) -> Image.Image:
        png = self.renderer.render(code, width, height, time)
        with Image.open(BytesIO(png)) as decoded:
            self.assertEqual(decoded.format, "PNG")
            image = decoded.convert("RGBA")
        self.addCleanup(image.close)
        return image

    def test_solid_color_and_exact_dimensions(self) -> None:
        image = self.image(RED, 73, 41)
        self.assertEqual(image.size, (73, 41))
        self.assertEqual(image.getextrema(), ((255, 255), (0, 0), (0, 0), (255, 255)))

    def test_gradient_has_correct_orientation_and_resolution(self) -> None:
        code = "void mainImage(out vec4 c, in vec2 p) { c = vec4(p / iResolution.xy, 0.0, 1.0); }"
        image = self.image(code, 80, 32)
        self.assertLess(image.getpixel((0, 0))[0], 5)
        self.assertGreater(image.getpixel((79, 0))[0], 250)
        self.assertGreater(image.getpixel((0, 0))[1], 245)
        self.assertLess(image.getpixel((0, 31))[1], 10)

    def test_time_is_explicit_and_repeated_time_is_stable(self) -> None:
        code = "void mainImage(out vec4 c, in vec2 p) { c = vec4(iTime / 2.0, 0.0, 0.0, 1.0); }"
        start = self.image(code, time=0.0)
        middle = self.image(code, time=1.0)
        end = self.image(code, time=2.0)
        repeated = self.image(code, time=1.0)
        self.assertEqual(start.getpixel((0, 0))[0], 0)
        self.assertAlmostEqual(middle.getpixel((0, 0))[0], 128, delta=1)
        self.assertEqual(end.getpixel((0, 0))[0], 255)
        self.assertEqual(middle.tobytes(), repeated.tobytes())

    def test_shader_alpha_is_preserved(self) -> None:
        code = "void mainImage(out vec4 c, in vec2 p) { c = vec4(0.0, 1.0, 0.0, 0.5); }"
        pixel = self.image(code).getpixel((4, 4))
        self.assertEqual(pixel[:3], (0, 255, 0))
        self.assertAlmostEqual(pixel[3], 128, delta=1)

    def test_compile_error_returns_driver_log_and_next_render_succeeds(self) -> None:
        code = "void mainImage(out vec4 c, in vec2 p) { c = vec4(unknown_symbol); }"
        with self.assertRaises(RenderError) as caught:
            self.renderer.render(code, 32, 24, 0.0)
        self.assertEqual(caught.exception.stage, "fragment_compile")
        self.assertIn("unknown_symbol", caught.exception.log)
        self.assertEqual(self.image(RED).getpixel((5, 5)), (255, 0, 0, 255))

    def test_link_error_and_next_render_succeeds(self) -> None:
        code = "in vec2 not_written; void mainImage(out vec4 c, in vec2 p) { c = vec4(not_written, 0.0, 1.0); }"
        with self.assertRaises(RenderError) as caught:
            self.renderer.render(code, 32, 24, 0.0)
        self.assertEqual(caught.exception.stage, "link")
        self.assertTrue(caught.exception.log)
        self.assertEqual(self.image(RED).getpixel((5, 5)), (255, 0, 0, 255))

    def test_discard_does_not_retain_pixels_from_previous_render(self) -> None:
        self.image(RED)
        code = "void mainImage(out vec4 c, in vec2 p) { if (p.x < iResolution.x / 2.0) discard; c = vec4(0.0, 1.0, 0.0, 1.0); }"
        image = self.image(code)
        self.assertEqual(image.getpixel((0, 0)), (0, 0, 0, 0))
        self.assertEqual(image.getpixel((31, 0)), (0, 255, 0, 255))

    def test_serial_renders_can_change_dimensions(self) -> None:
        for size in ((31, 67), (128, 16), (64, 64)):
            with self.subTest(size=size):
                image = self.image(RED, *size)
                self.assertEqual(image.size, size)
                self.assertEqual(image.getpixel((size[0] - 1, size[1] - 1)), (255, 0, 0, 255))

    def test_oversized_buffer_is_rejected_without_resizing_silently(self) -> None:
        with self.assertRaises(RenderError) as caught:
            self.renderer.render(RED, 2**31, 16, 0.0)
        self.assertEqual(caught.exception.stage, "size")
        self.assertEqual(self.image(RED, 7, 9).size, (7, 9))

    def test_uniform_scalar_and_all_vector_types_reach_the_shader(self) -> None:
        code = """uniform float u_r;
uniform vec2 u_g;
uniform vec3 u_b;
uniform vec4 u_a;
void mainImage(out vec4 c, in vec2 p) { c = vec4(u_r, u_g.y, u_b.z, u_a.w); }
"""
        uniforms = {"u_r": 1.0, "u_g": [1.0, 0.0], "u_b": [0.0, 0.0, 1.0], "u_a": [0.0, 0.0, 0.0, 1.0]}
        png = self.renderer.render(code, 5, 3, 0.0, uniforms=uniforms)
        with Image.open(BytesIO(png)) as image:
            self.assertEqual(image.getpixel((2, 1)), (255, 0, 255, 255))

    def test_only_active_linked_uniforms_of_the_matching_type_are_accepted(self) -> None:
        for uniforms, message in (({"u_typo": 0.0}, "inactive"), ({"u_red": [0.0, 0.0]}, "type")):
            with self.subTest(uniforms=uniforms), self.assertRaises(RenderError) as caught:
                self.renderer.render(PARAMETRIC_GRADIENT, 7, 5, 0.0, uniforms=uniforms)
            self.assertEqual(caught.exception.stage, "uniforms")
            self.assertIn(message, caught.exception.log)
        self.assertEqual(self.image(RED, 7, 5).getpixel((0, 0)), (255, 0, 0, 255))

    def test_optimization_roi_readback_matches_png_and_reuses_fixed_canvas(self) -> None:
        width, height = 9, 7
        with self.renderer.optimization_session(PARAMETRIC_GRADIENT, width, height, 1.0, uniforms={"u_red": 0}) as session:
            start = session.read_pixels({"u_red": 0})
            regions = [(2, 1, 7, 4), (0, 6, 2, 7)]
            samples = session.read_regions({"u_red": 1}, regions)
            with Image.open(BytesIO(session.render({"u_red": 1}))) as image:
                self.assertEqual(image.size, (width, height))
                for sample, region in zip(samples, regions, strict=True):
                    with image.crop(region) as crop:
                        self.assertEqual(sample, crop.tobytes())
            self.assertEqual(start[0], 0)
            self.assertEqual(samples[0][0], 255)
            self.assertGreater(start[1], start[-3])
        with self.assertRaisesRegex(RenderError, "session is closed"):
            session.read_pixels({"u_red": 0})

    def test_rejected_optimization_trials_leave_the_session_usable(self) -> None:
        with self.renderer.optimization_session(PARAMETRIC_GRADIENT, 7, 5, 0.0, uniforms={"u_red": 0}) as session:
            with self.assertRaisesRegex(ValueError, "names and component counts"):
                session.read_pixels({})
            with self.assertRaisesRegex(ValueError, "rectangle inside the canvas"):
                session.read_regions({"u_red": 1}, [(0, 0, 8, 5)])
            with self.assertRaisesRegex(RenderError, "active optimization session"):
                self.renderer.render(RED, 1, 1, 0.0)
            self.assertEqual(len(session.read_pixels({"u_red": 1})), 7 * 5 * 4)
        self.assertEqual(self.image(RED, 1, 1).getpixel((0, 0)), (255, 0, 0, 255))

    def test_large_downsampled_readback_restores_canvas(self) -> None:
        with self.renderer.optimization_session(PARAMETRIC_GRADIENT, 2560, 1440, 1.0, uniforms={"u_red": 0}) as session:
            for red in (0, 1, 0):
                scaled, exact = session.read_regions({"u_red": red}, [(0, 240, 2560, 1200), (0, 0, 1, 1)], output_sizes=[(128, 48), None])
                self.assertEqual(exact, bytes((255 * red, 255, 255, 255)))
                self.assertEqual(len(scaled), 128 * 48 * 4)
                for row in range(48):
                    start = row * 128 * 4
                    sample = scaled[start : start + 4]
                    self.assertEqual(sample[::2], bytes((red * 255, 255)))
                    self.assertEqual(sample[3], 255)
                    self.assertAlmostEqual(sample[1], 255 * (1 - (250 + row * 20) / 1440), delta=1)

    def test_area_readback_composites_each_pixel_before_averaging(self) -> None:
        code = "void mainImage(out vec4 c, in vec2 p) { c = vec4(0.0, 0.0, 0.0, p.x < 1.0 && p.y > 2.0 ? 1.0 : 0.0); }"
        with self.renderer.optimization_session(code, 5, 3, 0.0, uniforms={}) as session:
            scaled, exact = session.read_regions({}, [(0, 0, 5, 3), (0, 0, 2, 1)], output_sizes=[(2, 2), None], composite_scaled=True)
        # 首格覆盖 3 列与 2 行, 仅左上像素为不透明黑. 后续无缩放回读仍是原始 RGBA.
        self.assertEqual(scaled, bytes((213, 213, 213, 43, *(255, 255, 255, 0) * 3)))
        self.assertEqual(exact, bytes((0, 0, 0, 255, 0, 0, 0, 0)))

    def test_optimizer_recovers_single_pixel_highlight_after_downsampling(self) -> None:
        code = """uniform float u_gain;
void mainImage(out vec4 c, in vec2 p) { c = vec4(vec3(p.x < 1.0 ? u_gain : 0.0), 1.0); }"""
        reference = self.renderer.render(code, 512, 512, 0.0, uniforms={"u_gain": 1.0})
        result = optimize_uniforms(
            self.renderer,
            code,
            reference,
            512,
            512,
            0.0,
            specs=[ParameterSpec(name="u_gain", type="float", min=0.0, max=1.0, default=0.0)],
            max_evaluations=12,
        )
        self.assertEqual(result.status, "improved")
        self.assertGreater(result.start_error, 0.0)
        self.assertEqual(result.uniforms, {"u_gain": 1.0})

    def test_local_highlight_can_change_inside_matched_circle_without_outside_drift(self) -> None:
        span = 64
        target = PixelRegion(left=15, top=15, right=30, bottom=30)
        guard = ProtectedRegion(region=PixelRegion(left=6, top=6, right=58, bottom=58))
        reference = self.renderer.render(PARAMETRIC_HIGHLIGHT, span, span, 0, uniforms={"u_gain": 0.45})
        result = optimize_uniforms(
            self.renderer,
            PARAMETRIC_HIGHLIGHT,
            reference,
            span,
            span,
            0,
            specs=[ParameterSpec(name="u_gain", type="float", min=0.0, max=0.5, default=0.1)],
            regions=[target],
            protected_regions=[guard],
            max_evaluations=20,
        )
        self.assertEqual(result.status, "improved")
        self.assertAlmostEqual(result.uniforms["u_gain"], 0.45, delta=0.01)
        self.assertIsNotNone(result.best_render)
        with (
            Image.open(BytesIO(result.baseline_render)) as start,
            Image.open(BytesIO(result.best_render)) as end,
            ImageChops.difference(start, end) as changed,
        ):
            with changed.convert("RGB") as color_change:
                bounds = color_change.getbbox()
            self.assertIsNotNone(bounds)
            self.assertTrue(target.covers(PixelRegion(left=bounds[0], top=bounds[1], right=bounds[2], bottom=bounds[3])))

    def test_4k_optimization_uses_sampled_target_and_exact_guard(self) -> None:
        width, height = 3840, 2160
        reference = self.renderer.render(PARAMETRIC_HIGHLIGHT, width, height, 0, uniforms={"u_gain": 0.45})
        result = optimize_uniforms(
            self.renderer,
            PARAMETRIC_HIGHLIGHT,
            reference,
            width,
            height,
            0,
            specs=[ParameterSpec(name="u_gain", type="float", min=0.0, max=0.5, default=0.1)],
            protected_regions=[ProtectedRegion(region=PixelRegion(left=3500, top=100, right=3750, bottom=400))],
            max_evaluations=16,
        )
        self.assertEqual(result.status, "improved")
        self.assertAlmostEqual(result.uniforms["u_gain"], 0.45, delta=0.025)
        self.assertGreater(result.rejected_trials, 0)
        self.assertIsNotNone(result.best_render)
        with Image.open(BytesIO(result.best_render)) as end:
            self.assertEqual(end.size, (width, height))

        matching = optimize_uniforms(
            self.renderer,
            PARAMETRIC_HIGHLIGHT,
            reference,
            width,
            height,
            0,
            specs=[ParameterSpec(name="u_gain", type="float", min=0.0, max=0.5, default=0.45)],
        )
        self.assertEqual(matching.status, "baseline_satisfied")


class RendererLifecycleTests(TestCase):
    def test_draw_reports_all_queued_errors_then_recovers(self) -> None:
        with WebGL2Renderer() as renderer:
            # 两个确定性错误注入同一次检查; 取尽后恢复真实 WebGL2 API.
            renderer._open_page().evaluate(
                """() => {
                    const prototype = WebGL2RenderingContext.prototype;
                    const original = prototype.getError;
                    const pending = [prototype.INVALID_ENUM, prototype.INVALID_VALUE];
                    prototype.getError = function () {
                        if (pending.length) return pending.shift();
                        prototype.getError = original;
                        return original.call(this);
                    };
                }"""
            )
            with self.assertRaisesRegex(RenderError, "1280, 1281") as caught:
                renderer.render(RED, 1, 1, 0.0)
            self.assertEqual(caught.exception.stage, "draw")
            with Image.open(BytesIO(renderer.render(RED, 1, 1, 0.0))) as image:
                self.assertEqual(image.getpixel((0, 0)), (255, 0, 0, 255))

    def test_context_manager_closes_and_can_be_reopened(self) -> None:
        renderer = WebGL2Renderer()
        for _ in range(2):
            with renderer:
                png = renderer.render(RED, 3, 5, 0.0)
                with Image.open(BytesIO(png)) as image:
                    self.assertEqual(image.size, (3, 5))
            with self.assertRaises(RenderError) as caught:
                renderer.render(RED, 3, 5, 0.0)
            self.assertEqual(caught.exception.stage, "init")

    def test_escaping_compile_error_closes_renderer(self) -> None:
        renderer = WebGL2Renderer()
        with self.assertRaises(RenderError) as caught, renderer:
            renderer.render("invalid_glsl", 8, 8, 0.0)
        self.assertEqual(caught.exception.stage, "fragment_compile")
        with renderer:
            png = renderer.render(RED, 8, 8, 0.0)
            with Image.open(BytesIO(png)) as image:
                self.assertEqual(image.size, (8, 8))
