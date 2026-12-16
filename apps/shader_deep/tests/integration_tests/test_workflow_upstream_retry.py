"""工作流前置阶段失败后, 通过真实工作台门禁恢复同一个任务."""

from __future__ import annotations

import hashlib
import sys
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from playwright.sync_api import expect

from shader_deep.infrastructure.storage.observation_package import read_observation_package
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.web.jobs import _launch
from tests.integration_tests import test_live_studio_v2 as studio

if TYPE_CHECKING:
    import subprocess
    from pathlib import Path


class UpstreamRetryTests(TestCase):
    def setUp(self) -> None:
        self.ui = studio.LiveStudioTests()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()

    def start_failure(self, action: str, *, output_budget: int | None = None) -> str:
        def launch(root: Path, args: list[str]) -> subprocess.Popen[bytes]:
            return _launch(root, [sys.executable, "-u", "-m", "tests.integration_tests._upstream_retry_model", action, *args[3:]])

        self.enterContext(patch("shader_deep.web.jobs._launch", side_effect=launch))
        self.ui.open_workflow("通过已有运行的预算和输入恢复观察与规划")
        if output_budget is not None:
            self.ui.page.locator("#nr-form details:has(#nr-tokens) summary").click()
            self.ui.page.locator("#nr-tokens").fill(str(output_budget))
        identity = self.ui.submit_drawer()
        self.ui.page.reload()
        return identity

    def failed_gate(self, action: str) -> str:
        identity = self.start_failure(action)
        expect(self.ui.page.locator(f'#gate-action option[value="{action}"]')).to_be_attached(timeout=studio.WAIT_FOR_CLI)
        job = self.ui.server.jobs.items[identity]
        self.assertEqual(job.status(), "gate_a")
        self.assertIsNone(job.details()["planning_path"])
        self.assertGreater(job.details()["remaining_output_tokens"], 0)
        return identity

    def assert_restored(self, identity: str, action: str) -> None:
        job = self.ui.server.jobs.items[identity]
        before = job.details()
        decision = self.ui.submit_decision(action, identity)
        self.assertEqual(decision["expected_revision"], before["revision"])
        expect(self.ui.page.locator("#gate-sketch")).to_be_visible(timeout=studio.WAIT_FOR_CLI)
        state = job.details()
        self.assertEqual(list(self.ui.server.jobs.items), [identity])
        self.assertEqual(job.status(), "gate_a")
        self.assertLess(state["remaining_model_calls"], before["remaining_model_calls"])
        self.assertLess(state["remaining_output_tokens"], before["remaining_output_tokens"])
        self.assertGreater(state["revision"], before["revision"])
        self.assertFalse(state["observation_retry_available"])
        directory = job.workflow_directory()
        self.assertTrue((directory / state["criteria_path"]).is_file())
        read_observation_package(directory / state["observation_path"])
        read_planning_package(directory / state["planning_path"])

    def test_retry_observation_after_connection_failure(self) -> None:
        identity = self.failed_gate("retry_observation")
        state = self.ui.server.jobs.items[identity].details()
        self.assertTrue(state["observation_retry_available"])
        self.assertIsNone(state["observation_path"])
        self.assertEqual(state["unconfirmed_requests"], 1)
        self.assert_restored(identity, "retry_observation")

    def test_no_observation_retry_when_connection_failure_exhausted_budget(self) -> None:
        identity = self.start_failure("retry_observation", output_budget=2048)
        expect(self.ui.page.locator("#studio-run-status")).to_contain_text("受阻", timeout=studio.WAIT_FOR_CLI)
        state = self.ui.server.jobs.items[identity].details()
        self.assertEqual(state["phase"], "blocked")
        self.assertEqual(state["remaining_output_tokens"], 0)
        (receipt,) = state["unconfirmed_request_details"]
        self.assertEqual((receipt["stage"], receipt["reserved_output_tokens"], receipt["receipt_status"]), ("analysis", 2048, "unconfirmed"))
        self.assertFalse(state["observation_retry_available"])
        expect(self.ui.page.locator('#gate-action option[value="retry_observation"]')).to_have_count(0)

    def test_replan_after_call_limit_reuses_observation_package(self) -> None:
        identity = self.failed_gate("replan")
        job = self.ui.server.jobs.items[identity]
        before = job.details()
        self.assertIn("model_call_limit", before["reason"])
        directory = job.workflow_directory()
        report = directory / before["observation_path"] / "manifest.json"
        digest = hashlib.sha256(report.read_bytes()).digest()
        self.assert_restored(identity, "replan")
        self.assertEqual(job.details()["observation_path"], before["observation_path"])
        self.assertEqual(hashlib.sha256(report.read_bytes()).digest(), digest)
        self.assertEqual(len(list((directory / "analysis").glob("run-*"))), 1)
