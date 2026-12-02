"""验证同一制品目录只有一个服务可以接管, 配置状态只暴露显示字段."""

import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from shader_deep.web.server import LocalServer
from tests.unit_tests.fixtures._planning_fixture import planning_report


class StudioServerTests(TestCase):
    def test_expired_page_keeps_report_files_until_explicit_resubmission(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        planning_report(root)
        server = self.enterContext(LocalServer(0, root / "jobs"))
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        chromium = self.enterContext(sync_playwright()).chromium
        browser = self.enterContext(chromium.launch(channel="chromium", chromium_sandbox=True))
        page = browser.new_page()
        page.goto(server.origin)
        page.locator("#open-new-run").click()
        page.locator("#nr-mode").select_option("import")
        page.locator("#nr-import-dir").set_input_files(root / "observations")
        page.locator("#nr-name").fill("重启前的导入")
        server.token += "-new-session"
        page.locator("#nr-submit").click()
        expect(page.locator("#nr-error")).to_contain_text("再次提交")
        expect(page.locator("#nr-name")).to_have_value("重启前的导入")
        self.assertFalse(server.jobs.items)
        page.locator("#nr-submit").click()
        expect(page.locator("#studio-run-title")).to_have_text("重启前的导入")
        self.assertEqual(len(server.jobs.items), 1)

    def test_output_root_can_be_reopened_only_after_owner_closes(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with LocalServer(0, root), self.assertRaisesRegex(OSError, "另一个工作台"), LocalServer(0, root):
                pass
            with LocalServer(0, root) as restarted:
                self.assertEqual(restarted.jobs.root, root.resolve())

    def test_environment_reports_incomplete_selected_group_without_exposing_credentials(self) -> None:
        with TemporaryDirectory() as directory, LocalServer(0, Path(directory)) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            settings = {"OPENROUTER_MODEL": "selected", "DS_MICU_MODEL": "other", "DS_MICU_API_KEY": "private-fixture-value"}
            try:
                with patch.dict("os.environ", settings, clear=True):
                    connection.request("GET", "/api/environment")
                    response = connection.getresponse()
                    data = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual(data["model"], {"model": "selected", "group": "OPENROUTER", "ready": False})
                self.assertEqual(set(data), {"model", "tracing", "output"})
            finally:
                connection.close()
                server.shutdown()
                worker.join()
