"""离线 Studio 检验台的画布读数和历史回放行为."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from unittest import TestCase

from PIL import Image
from playwright.sync_api import expect, sync_playwright

WORKBENCH = Path(__file__).resolve().parents[2] / "docs/prototypes/workbench.html"


def png(color: tuple[int, int, int, int], size: tuple[int, int] = (32, 16)) -> str:
    """生成像素差已知的测试输入."""
    with Image.new("RGBA", size, color) as image, io.BytesIO() as stream:
        image.save(stream, format="PNG")
        return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()


class StudioInspectorTests(TestCase):
    def setUp(self) -> None:
        browser = self.enterContext(sync_playwright()).chromium.launch(chromium_sandbox=True)
        self.addCleanup(browser.close)
        context = browser.new_context(offline=True)
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.goto(WORKBENCH.as_uri())
        self.inspector = self.page.locator("shader-inspector")
        expect(self.inspector.locator('[data-mode="3"]')).to_be_enabled()

    def load_pair(self, left: str, right: str) -> None:
        self.inspector.evaluate("""(el,[a,b])=>el.load([{src:a,label:'参考'},{src:b,label:'候选'}],a+b)""", [left, right])

    def test_difference_and_signed_sample_use_decoded_pixels(self) -> None:
        self.load_pair(png((10, 30, 50, 255)), png((25, 20, 54, 255)))
        self.inspector.locator('[data-mode="3"]').click()
        canvas = self.inspector.locator("canvas").first
        actual = canvas.evaluate("c=>Array.from(c.getContext('2d').getImageData(c.width>>1,c.height>>1,1,1).data)")
        self.assertEqual(actual, [60, 40, 16, 255])
        canvas.hover()
        expect(self.inspector.locator(".pixel-read")).to_contain_text("ΔRGB 15,-10,4")
        self.load_pair(png((0, 0, 0, 180)), png((0, 0, 0, 200)))
        self.inspector.locator('[data-mode="2"]').click()
        self.assertEqual(canvas.evaluate("c=>Array.from(c.getContext('2d').getImageData(c.width>>1,c.height>>1,1,1).data)"), [20, 20, 20, 255])
        self.load_pair(png((0, 0, 0, 255)), png((1, 1, 1, 255), (16, 16)))
        expect(self.inspector.locator('[data-mode="2"]')).to_be_disabled()

    def test_measured_region_survives_drawer_and_sidebar_switch(self) -> None:
        self.page.locator(".anchor-row").first.click()
        region = self.inspector.locator(".region-read code").inner_text()
        self.assertTrue(region.startswith('{"target_region":'))
        self.page.locator('[data-drawer="events"]').click()
        expect(self.page.locator(".ledger-layout tbody tr")).to_have_count(50)
        expect(self.inspector.locator(".region-read code")).to_have_text(region)
        self.page.locator("[data-toggle-nav]").click()
        expect(self.inspector.locator(".region-read code")).to_have_text(region)
        self.page.locator(".next-decision").click()
        expect(self.page.locator(".as-of")).to_contain_text("只读回放")
        expect(self.page.locator(".evidence-panel")).to_contain_text("修订 GLSL 结构")
        expect(self.page.locator("[data-decision]")).to_have_count(0)
