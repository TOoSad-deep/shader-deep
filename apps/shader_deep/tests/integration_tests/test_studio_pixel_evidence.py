"""用已知 PNG 的直通与预乘像素比较工作台的原图误差证据."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from shader_deep.web.server import LocalServer


def _png(color: tuple[int, int, int, int], size: tuple[int, int] = (8, 4), *, animated: bool = False) -> bytes:
    with io.BytesIO() as stream, Image.new("RGBA", size, color) as image, Image.new("RGBA", size, "white") as other:
        image.save(stream, "PNG", save_all=animated, append_images=[other] if animated else [])
        return stream.getvalue()


def _job(root: Path, name: str, reference: bytes, preview: bytes) -> None:
    job = root / name
    run = job / "output" / "run-frames"
    run.mkdir(parents=True)
    title = "核对原始 RGBA 像素"
    (job / ".studio-job").write_text(json.dumps({"request": {"mode": "workflow", "prompt": title}, "digest": name, "code": 0, "cancelled": False}))
    (run / "reference.png").write_bytes(reference)
    (run / "preview.png").write_bytes(preview)
    candidate = {"id": "test-frame", "scope": "scene", "preview_path": "preview.png", "verdict": "inconclusive"}
    record = {
        "directory": str(run),
        "phase": "gate_b",
        "revision": 1,
        "reference_path": "reference.png",
        "current_candidate": candidate,
        "candidates": [candidate],
    }
    (run / "workflow.json").write_text(json.dumps(record))


class StudioPixelEvidenceTests(TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        original = _png((73, 109, 126, 0))
        _job(self.directory, "web-alpha", original, _png((73, 109, 126, 127)))
        _job(self.directory, "web-hidden", original, _png((174, 79, 36, 0)))
        _job(self.directory, "web-size", original, _png((1, 2, 3, 255), (4, 8)))
        _job(self.directory, "web-animation", original, _png((1, 2, 3, 255), animated=True))
        server = self.enterContext(LocalServer(0, self.directory))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        browser = self.enterContext(sync_playwright()).chromium.launch(channel="chromium", chromium_sandbox=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": 1440, "height": 900})
        self.origin = server.origin

    def test_alpha_and_hidden_rgb_preserve_original_values(self) -> None:
        self.page.goto(self.origin + "/?run=web-alpha")
        evidence = self.page.locator("[data-pixel-metrics]")
        expect(evidence).to_contain_text("原图 RGBA8")
        expect(evidence).to_contain_text("RGB MAE 0.00/255")
        expect(evidence).to_contain_text("平均 |Δα| 127.00/255")
        self.page.locator('shader-inspector-v2 [data-mode="2"]').click()
        self.assertEqual(self._center(), [127, 127, 127, 255])
        self.page.locator('[data-job-id="web-hidden"]').click()
        expect(evidence).to_contain_text("RGB MAE 73.67/255")
        expect(evidence).to_contain_text("平均 |Δα| 0.00/255")
        self.assertEqual(self._center(), [101, 30, 90, 255])

    def _center(self) -> list[int]:
        return self.page.locator("shader-inspector-v2 canvas").first.evaluate(
            "c=>Array.from(c.getContext('2d').getImageData(Math.floor(c.width/2),Math.floor(c.height/2),1,1).data)"
        )

    def test_dimensions_and_animated_png_keep_independent_previews(self) -> None:
        for identity, why in (("web-size", "尺寸不同"), ("web-animation", "多帧 PNG")):
            with self.subTest(identity=identity):
                self.page.goto(self.origin + "/?run=" + identity)
                expect(self.page.locator("[data-pixel-metrics]")).to_contain_text(why)
                expect(self.page.locator("[data-pixel-metrics]")).not_to_contain_text("MAE")
                expect(self.page.locator('shader-inspector-v2 [data-mode="2"]')).to_be_disabled()
                expect(self.page.locator("shader-inspector-v2 figure").nth(1)).to_be_visible()

    def test_unavailable_native_decoder_labels_canvas_measurement(self) -> None:
        self.page.add_init_script("Object.defineProperty(window,'ImageDecoder',{value:undefined})")
        self.page.goto(self.origin + "/?run=web-alpha")
        expect(self.page.locator("[data-pixel-metrics]")).to_contain_text("画布取样")
        expect(self.page.locator('shader-inspector-v2 [data-mode="2"]')).to_be_enabled()
