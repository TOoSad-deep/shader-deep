"""使用真实报告包和题库验证新建运行抽屉与评测草稿的生命周期."""

from __future__ import annotations

import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from playwright.sync_api import expect, sync_playwright

from shader_deep.web.server import LocalServer
from tests.integration_tests._benchmark_fixture import benchmark_fixture
from tests.unit_tests.fixtures._planning_fixture import planning_report


class StudioDraftTests(TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.server = self.enterContext(LocalServer(0, self.temp / "jobs"))
        self.server.bench.data = benchmark_fixture(self.temp / "catalog")
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        browser = self.enterContext(sync_playwright()).chromium.launch(channel="chromium", chromium_sandbox=True)
        self.addCleanup(browser.close)
        self.context = browser.new_context()
        self.page = self.context.new_page()
        self.page.goto(self.server.origin)

    def test_open_planning_form_receives_newly_imported_package(self) -> None:
        planning_report(self.temp / "example")
        peer = self.context.new_page()
        peer.goto(self.server.origin)
        self.page.locator("#open-new-run").click()
        self.page.locator("#nr-mode").select_option("plan")
        self.page.locator("#nr-prompt").fill("保留已输入的要求")
        expect(self.page.locator("#nr-submit")).to_be_disabled()
        peer.locator("#open-new-run").click()
        peer.locator("#nr-mode").select_option("import")
        peer.locator("#nr-import-dir").set_input_files(self.temp / "example" / "observations")
        peer.locator("#nr-name").fill("新观察")
        with peer.expect_response(lambda r: r.url.endswith("/api/jobs") and r.request.method == "POST") as response:
            peer.locator("#nr-submit").click()
        self.assertEqual(response.value.status, 201)
        self.page.bring_to_front()
        expect(self.page.locator("#nr-source option:checked")).to_contain_text("新观察", timeout=15000)
        expect(self.page.locator("#nr-submit")).to_be_enabled()
        expect(self.page.locator("#nr-prompt")).to_have_value("保留已输入的要求")
        self.assertEqual(len(self.server.jobs.items), 1)

    def test_long_run_name_keeps_status_and_approval_controls_visible(self) -> None:
        report = planning_report(self.temp / "long-title")
        title = "使用单次整图生成复刻主元素的渐变、边缘和相对位置。" * 5
        job = self.server.jobs.import_directory(report, name=title)
        self.page.goto(f"{self.server.origin}/?run={job.identity}")
        expect(self.page.locator("#studio-run-title")).to_have_text(title)
        for width in (1440, 1120, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                expect(self.page.locator("#studio-run-status")).to_be_in_viewport(ratio=1)
                expect(self.page.locator("#studio-toggle-gate")).to_be_in_viewport(ratio=1)

    def test_unsubmitted_batch_draft_survives_reload(self) -> None:
        self.page.locator('[data-nav="bench"]').click()
        self.page.get_by_role("button", name="C6 时序动效").click()
        self.page.locator("#bench-search").fill("T-C6-13")
        self.page.locator('[data-pick-task="T-C6-13"]').check()
        self.page.reload()
        expect(self.page.locator("#bench-search")).to_have_value("T-C6-13")
        expect(self.page.locator(".task-card")).to_have_count(1)
        expect(self.page.locator('[data-pick-task="T-C6-13"]')).to_be_checked()
        self.assertEqual(self.server.bench.batches(), [])
