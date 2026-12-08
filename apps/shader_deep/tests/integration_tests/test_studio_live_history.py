"""在真实浏览器检验 Studio 的候选版本和审批材料绑定."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest import TestCase

from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright

from shader_deep.web.server import LocalServer
from tests.unit_tests.test_web import png_bytes

if TYPE_CHECKING:
    from pydantic import JsonValue


def _history() -> dict[str, JsonValue]:
    current = {"id": "C2", "scope": "scene", "verdict": "needs_revision", "preview_path": "C2.png", "review_path": "review/C2"}
    previous = {"id": "C1", "scope": "scene", "verdict": "inconclusive", "preview_path": "C1.png"}
    return {
        "id": "review",
        "mode": "workflow",
        "status": "gate_b",
        "name": "本轮与历史候选",
        "prompt": "检查当前帧",
        "directory": "/jobs/review",
        "details": {
            "directory": "/jobs/review/output/run",
            "reference_path": "reference.png",
            "revision": 5,
            "current_candidate": current,
            "candidates": [previous, current],
        },
        "workflow": {
            "allowed_actions": ["accept", "reroute", "rollback", "archive"],
            "rollback_candidate_ids": ["C1"],
            "acceptance": {"candidate_id": "C2", "effect": "deliver_scene", "reason_required": True},
        },
        "files": [{"name": f"output/run/{name}.png", "url": f"/files/review/{name}.png"} for name in ("reference", "C1", "C2")],
    }


class StudioHistoryTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        server = LocalServer(0, root)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = server.origin
        browser = self.enterContext(sync_playwright()).chromium.launch(channel="chromium", chromium_sandbox=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.page.route("**/api/jobs", lambda route: route.fulfill(json=[_history()]))
        self.page.route("**/files/review/*.png", lambda route: route.fulfill(content_type="image/png", body=png_bytes()))

    def test_archived_observation_failure_displays_its_actual_truncation_reason(self) -> None:
        job = _history()
        job["status"] = "blocked"
        job["details"].update(phase="blocked", reason="Analysis ended failed; see analysis/run-old", current_candidate=None, candidates=[])
        job["files"].append({"name": "output/run/analysis/run-old/result.json", "url": "/files/review/analysis/result.json"})
        self.page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        self.page.route(
            "**/files/review/analysis/result.json",
            lambda route: route.fulfill(json={"error": "ValueError: Analysis response reached output limit; no tools executed"}),
        )
        self.page.goto(self.origin)
        expect(self.page.locator("#studio-state-note")).to_contain_text("观察模型的单次回复达到输出上限")

    def test_truncated_review_shows_unknown_issue_count(self) -> None:
        job = _history()
        state = job["details"]
        state["current_candidate"].update(verdict=None, review_path=None, minor_issue_count=0)
        state["reason"] = "ValueError: Analysis response reached output limit; no tools executed"
        job["workflow"].pop("acceptance")
        job["workflow"]["allowed_actions"] = ["retry_review", "reroute", "archive"]
        self.page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        self.page.goto(self.origin)
        summary = self.page.locator("#gate-summary")
        expect(summary).to_contain_text("单次回复达到输出上限")
        expect(summary).to_contain_text("问题数量未知")
        expect(summary).not_to_contain_text("轻微问题 0 项")

    def test_approval_follows_visible_candidate_and_keeps_its_revision(self) -> None:
        page = self.page
        page.route("**/api/advance/review", lambda route: route.fulfill(json={"ok": True}))
        page.goto(self.origin)
        expect(page.locator("#studio-run-title")).to_have_text("本轮与历史候选")
        page.locator('[data-preview-id="C1"]').click()
        page.locator("#gate-submit").click()
        expect(page.locator("#gate-error")).to_contain_text("请切回本轮候选")
        page.locator('[data-preview-id="C2"]').click()
        expect(page.get_by_role("button", name="卷帘", exact=True)).to_be_enabled()
        expect(page.locator("#gate-reason")).to_have_attribute("required", "")
        page.locator("#gate-reason").fill("流程联调, 保留尚待修订的视觉问题")
        with page.expect_request("**/api/advance/review") as approval:
            page.locator("#gate-submit").click()
        self.assertEqual(
            approval.value.post_data_json,
            {"action": "accept", "candidate_id": "C2", "expected_revision": 5, "reason": "流程联调, 保留尚待修订的视觉问题"},
        )
        with self.assertRaisesRegex(PlaywrightError, "重新打开当前候选"):
            page.evaluate("""() => SDSTUDIO.prefillRevision({jobId:"review",candidateId:"C2",expectedRevision:4,route:"code_structure"})""")

    def test_unconfirmed_reservation_is_shown_separately_from_reported_output(self) -> None:
        job = _history()
        job["details"].update(
            max_output_tokens=1000,
            remaining_output_tokens=600,
            remaining_model_calls=4,
            reported_output_tokens=100,
            request_attempts=7,
            unconfirmed_requests=1,
        )
        self.page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        self.page.goto(self.origin)
        for selector in ("#studio-budget", "#gate-budget"):
            budget = self.page.locator(selector)
            budget.locator("summary").click()
            expect(budget).to_contain_text("可分配模型判断 4 次")
            expect(budget).to_contain_text("可分配输出 600 token")
            expect(budget).to_contain_text("回执确认输出 100 token")
            expect(budget).to_contain_text("传输尝试 7 次")
            expect(budget).to_contain_text("尚无有效回执 1 次 · 保留输出额度 300 token")

    def test_native_candidate_reopens_its_archived_shader_parameters_and_size(self) -> None:
        page = self.page
        root = "/jobs/review"
        preview, code, params = "output/run/optimized.png", "output/run/base.glsl", "output/run/applied.json"
        candidate = {"id": "C2", "code_path": f"{root}/{code}", "preview_path": f"{root}/{preview}", "render_record_path": f"{root}/{params}"}
        record = {
            "id": "review",
            "name": "带参数的优化结果",
            "mode": "generate",
            "status": "completed",
            "directory": root,
            "details": {"selected_candidate_id": "C2", "blackboard": {"candidates": {"C2": candidate}}},
            "workflow": {},
            "files": [{"name": name, "url": f"/files/review/{name}"} for name in ("reference.png", preview, code, params)],
        }
        source = "uniform float uGain;\nvoid mainImage(out vec4 c, in vec2 p){c=vec4(uGain,0.,0.,1.);}"
        page.route("**/api/jobs", lambda route: route.fulfill(json=[record]))
        page.route("**/optimized.png", lambda route: route.fulfill(content_type="image/png", body=png_bytes()))
        page.route("**/base.glsl", lambda route: route.fulfill(body=source))
        settings = {"glsl_sha256": hashlib.sha256(source.encode()).hexdigest(), "render": {"time": 3.5, "uniforms": {"uGain": 0.75}}}
        page.route("**/applied.json", lambda route: route.fulfill(json=settings))
        page.goto(self.origin)
        page.locator("#studio-films").get_by_role("button", name="GLSL 沙盒").click()
        expect(page.locator("#lab-code")).to_have_value(source)
        expect(page.locator("#lab-gl-canvas")).to_have_attribute("width", "8")
        expect(page.locator("#lab-gl-canvas")).to_have_attribute("height", "8")
        expect(page.locator("#lab-time-val")).to_have_text("3.50 s")
        expect(page.locator('[data-u-val="0"]')).to_have_text("0.750")

    def test_compact_workspace_preserves_controls_and_shortcuts(self) -> None:
        page = self.page
        page.set_viewport_size({"width": 980, "height": 800})
        page.goto(self.origin)
        sidebar_toggle = page.get_by_role("button", name="运行列表", exact=True)
        expect(sidebar_toggle).to_have_attribute("aria-expanded", "false")
        sidebar_toggle.click()
        expect(page.locator('[data-job-id="review"]')).to_be_visible()
        page.locator("#studio-search").fill("本轮")
        page.locator("#studio-search").press("d")
        expect(page.locator("#studio-drawer-size")).to_contain_text("标准")
        page.locator("#studio-search").blur()
        page.keyboard.press("d")
        expect(page.locator("#studio-drawer-size")).to_contain_text("展开")
        page.keyboard.press("[")
        expect(page.locator('#studio-stages [aria-current="step"]')).to_have_text("评审")
        wipe = page.get_by_role("button", name="卷帘", exact=True)
        expect(wipe).to_be_enabled()
        page.keyboard.press("2")
        expect(wipe).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("b")
        expect(page.get_by_role("button", name="暗房底板", exact=True)).to_have_attribute("aria-pressed", "true")
