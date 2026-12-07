"""使用真实报告包和题库验证新建运行抽屉与评测草稿的生命周期."""

from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from shader_deep.web.jobs import ArchivedProcess, Job, Submission
from shader_deep.web.server import LocalServer
from tests.integration_tests._benchmark_fixture import benchmark_fixture
from tests.unit_tests.fixtures._legacy_report_fixture import FIVE_LIBRARY_REPORT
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

    def test_archived_five_library_job_reaches_report_generation_from_studio(self) -> None:
        for identity, name in (("web-history", "旧报告"), ("web-other", "另一份报告")):
            root = self.server.directory / identity
            report = shutil.copytree(FIVE_LIBRARY_REPORT, root / "output/run-fixture/report")
            (root / "stdout.txt").write_text(json.dumps({"status": "completed", "report_dir": str(report)}))
            archived = Job(identity, root, Submission(mode="analyze", name=name, prompt="旧要求"), ArchivedProcess(0))
            with self.server.jobs.lock:
                self.server.jobs.items[identity] = archived

        self.page.goto(f"{self.server.origin}/?run=web-history")
        self.page.get_by_role("button", name="用这份历史报告生成").click()
        expect(self.page.locator("#nr-mode")).to_have_value("report")
        expect(self.page.locator("#nr-source option:checked")).to_have_text("旧报告")
        self.page.locator("#nr-sketch").select_option("S1")
        self.page.locator("#nr-alt").select_option("0")
        self.page.locator("#nr-prompt").fill("按旧报告实现亮斑")
        self.page.locator("#nr-background").fill("深灰")
        with (
            patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch,
            self.page.expect_response(lambda r: r.url.endswith("/api/jobs") and r.request.method == "POST") as response,
        ):
            self.page.locator("#nr-submit").click()
        self.assertEqual(response.value.status, 201, response.value.text())
        generated = self.server.jobs.items[response.value.json()["id"]]
        request = generated.request
        self.assertEqual((request.mode, request.source, request.sketch, request.alternative), ("report", "web-history", "S1", 0))
        self.assertEqual((request.prompt, request.background), ("按旧报告实现亮斑", "深灰"))
        self.assertEqual((generated.root / "reference.png").read_bytes(), (FIVE_LIBRARY_REPORT / "reference.png").read_bytes())
        self.assertIn("--report", launch.call_args.args[1])
        self.assertIn(str(self.server.jobs.items["web-history"].report()), launch.call_args.args[1])

        expect(self.page.locator("#new-run-dialog")).to_be_hidden()
        self.page.locator("#open-new-run").click()
        self.page.locator("#nr-mode").select_option("report")
        expect(self.page.locator("#nr-submit")).to_be_disabled()
        self.page.locator("#nr-source").select_option(label="另一份报告")
        expect(self.page.locator("#nr-submit")).to_be_enabled()
        with self.server.jobs.lock:
            del self.server.jobs.items["web-other"]
        self.page.evaluate("window.SDLive.refresh()")
        expect(self.page.locator("#nr-source")).to_have_value("")
        expect(self.page.locator("#nr-submit")).to_be_disabled()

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
