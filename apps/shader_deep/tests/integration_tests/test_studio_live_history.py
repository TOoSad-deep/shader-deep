"""在真实浏览器检验 Studio 的候选版本和审批材料绑定."""

from __future__ import annotations

import hashlib
import json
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
            {"action": "accept", "candidate_id": "C2", "run_id": "run", "expected_revision": 5, "reason": "流程联调, 保留尚待修订的视觉问题"},
        )
        with self.assertRaisesRegex(PlaywrightError, "重新打开当前候选"):
            page.evaluate("""() => SDSTUDIO.prefillRevision({jobId:"review",candidateId:"C2",expectedRevision:4,route:"code_structure"})""")

    def test_pending_revision_previews_retries_and_retains_the_right_versions(self) -> None:
        job = _history()
        baseline, candidate = job["details"]["candidates"]
        candidate.update(verdict=None, review_path=None)
        job["details"].update(current_candidate=baseline, revision_baseline_id="C1", revision_candidate_id="C2", pending_review_candidate_id="C2")
        job["workflow"] = {
            "allowed_actions": ["archive", "keep_baseline", "retry_review"],
            "retry_review_candidate_id": "C2",
            "gate_b_status": "review",
            "revision_pair": {"baseline": baseline, "candidate": candidate, "status": "pending", "mode": "observe"},
        }
        page = self.page
        page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        page.route("**/api/advance/review", lambda route: route.fulfill(json={"ok": True}))
        page.goto(self.origin)
        expect(page.locator("#gate-pair button[aria-pressed=true]")).to_have_text("待评新稿 C")
        expect(page.locator("#gate-action option[value=accept]")).to_have_count(0)
        with page.expect_request("**/api/advance/review") as retry:
            page.locator("#gate-submit").click()
        self.assertEqual(retry.value.post_data_json, {"action": "retry_review", "candidate_id": "C2", "run_id": "run", "expected_revision": 5})
        page.locator("#gate-pair button").first.click()
        expect(page.locator("#gate-summary")).to_contain_text("修订起点 B")
        page.locator("#gate-action").select_option("keep_baseline")
        expect(page.locator("#gate-reason")).to_have_attribute("required", "")
        page.locator("#gate-reason").fill("保留现有轮廓")
        with page.expect_request("**/api/advance/review") as keep:
            page.locator("#gate-submit").click()
        self.assertEqual(
            keep.value.post_data_json,
            {
                "action": "keep_baseline",
                "candidate_id": "C1",
                "pending_review_candidate_id": "C2",
                "run_id": "run",
                "expected_revision": 5,
                "reason": "保留现有轮廓",
            },
        )

    def test_reviewed_pair_switches_adoption_identity_and_displays_program_evidence(self) -> None:
        job = _history()
        baseline, candidate = job["details"]["candidates"]
        baseline.update(verdict="no_major_issue_observed", review_path="review/C1")
        job["details"].update(revision_baseline_id="C1", revision_candidate_id="C2", remaining_model_calls=0)
        job["workflow"].update(
            allowed_actions=["accept", "archive"],
            acceptances=[job["workflow"]["acceptance"], {"candidate_id": "C1", "effect": "deliver_scene", "reason_required": False}],
            revision_pair={
                "baseline": baseline,
                "candidate": candidate,
                "status": "reviewed",
                "mode": "observe",
                "visual_decision": {"recommendation": "baseline", "reason": "新稿缺少圆弧"},
                "evidence": {"direct": {"changed_pixels": 3}, "cumulative": {"changed_pixels": 17}},
            },
        )
        page = self.page
        page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        page.route("**/api/advance/review", lambda route: route.fulfill(json={"ok": True}))
        page.goto(self.origin)
        expect(page.locator("#gate-pair")).to_contain_text("本次变化 3 像素 · 整轮变化 17 像素")
        expect(page.locator("#gate-pair")).to_contain_text("观察模式 · 仅记录建议 · 保留起点 B")
        expect(page.locator("#gate-reason")).to_have_attribute("required", "")
        page.locator("#gate-reason").fill("仅用于第二稿的说明")
        page.locator("#gate-pair button").first.click()
        expect(page.locator("#gate-reason")).to_have_value("")
        expect(page.locator("#gate-reason")).not_to_have_attribute("required", "")
        expect(page.locator("#gate-action option:checked")).to_have_text("验收并交付 · 修订起点 B")
        inspector = page.locator(".studio-stage shader-inspector-v2")
        expect(inspector.locator('[data-cap="1"]')).to_contain_text("修订起点 B")
        with page.expect_request("**/api/advance/review") as acceptance:
            page.locator("#gate-submit").click()
        self.assertEqual(acceptance.value.post_data_json, {"action": "accept", "candidate_id": "C1", "run_id": "run", "expected_revision": 5})

    def test_revision_request_can_bind_hard_protection_without_a_local_probe(self) -> None:
        job = _history()
        job["details"]["revision_mode"] = "observe"
        job["workflow"].update(lock_digest="b" * 64, scope_digest="a" * 64, active_locks=[])
        self.page.once("dialog", lambda dialog: dialog.accept())
        page = self.page
        page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        page.route("**/api/advance/review", lambda route: route.fulfill(json={"ok": True}))
        page.goto(self.origin)
        page.locator("#gate-action").select_option("reroute")
        page.locator("#gate-route").select_option("code_structure")
        page.locator("#gate-request-field summary").click()
        request = {"hard_locks": [{"region": {"left": 0, "top": 0, "right": 1, "bottom": 1}, "tolerance": 0}]}
        page.locator("#gate-request").fill(json.dumps(request))
        page.locator("#gate-reason").fill("保护左上角")
        with page.expect_request("**/api/advance/review") as routed:
            page.locator("#gate-submit").click()
        self.assertEqual(
            routed.value.post_data_json,
            {
                "action": "reroute",
                "candidate_id": "C2",
                "run_id": "run",
                "expected_revision": 5,
                "reason": "保护左上角",
                "route": "code_structure",
                "revision_request": request,
                "expected_lock_digest": "b" * 64,
                "expected_scope_digest": "a" * 64,
            },
        )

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

    def test_protected_gate_previews_submitted_criteria_and_can_restore_its_original(self) -> None:
        job = _history()
        job["status"] = "gate_a"
        job["details"].update(phase="gate_a", current_candidate=None, protection_fallback_id="C2")
        job["workflow"] = {
            "run_id": "run",
            "allowed_actions": ["generate_scene", "restore_protected"],
            "sketches": [{"id": "S1", "name": "重选方案"}],
            "criteria": {"target": "旧标准"},
            "active_locks": [{"candidate_id": "C2"}],
            "lock_digest": "b" * 64,
            "scope_digest": "a" * 64,
            "protection_targets": [{"sketch_id": "S1", "scope_digest": "a" * 64}],
        }
        page = self.page
        page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        page.route("**/api/advance/review", lambda route: route.fulfill(json={"ok": True}))
        preview = {
            "run_id": "run",
            "revision": 5,
            "lock_digest": "b" * 64,
            "scope_digest": "a" * 64,
            "criteria_sha256": "d" * 64,
            "target_scope_digests": ["c" * 64],
        }
        page.route("**/api/protection-preview/review", lambda route: route.fulfill(json=preview))
        page.goto(self.origin)
        page.locator("#gate-action").select_option("generate_scene")
        page.locator("#gate-sketch").select_option("S1")
        page.get_by_text("核对和微调冻结前的评审标准", exact=True).click()
        page.locator("#gate-criteria").fill(json.dumps({"target": "编辑后的标准"}))
        page.locator("#gate-reason").fill("保留原锁")
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_request("**/api/protection-preview/review") as checked, page.expect_request("**/api/advance/review") as submitted:
            page.locator("#gate-submit").click()
        self.assertEqual(checked.value.post_data_json["criteria"], {"target": "编辑后的标准"})
        self.assertEqual(submitted.value.post_data_json["protection_transfer"]["target_scope_digests"], ["c" * 64])
        page.locator("#gate-action").select_option("restore_protected")
        page.locator("#gate-reason").fill("放弃改动")
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_request("**/api/advance/review") as restored:
            page.locator("#gate-submit").click()
        self.assertEqual(
            restored.value.post_data_json,
            {"action": "restore_protected", "run_id": "run", "candidate_id": "C2", "expected_revision": 5, "reason": "放弃改动"},
        )

    def test_interrupted_exploration_offers_only_explicit_return(self) -> None:
        job = _history()
        job["status"] = "interrupted"
        job["details"].update(phase="gate_a", inflight="planning", protection_fallback_id="C2")
        job["workflow"] = {"run_id": "run", "allowed_actions": ["restore_protected"]}
        page = self.page
        page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
        page.route("**/api/advance/review", lambda route: route.fulfill(json={"ok": True}))
        page.goto(self.origin)
        expect(page.locator("#gate-title")).to_contain_text("探索中断")
        expect(page.locator("#gate-action option")).to_have_count(1)
        expect(page.locator("#gate-action")).to_have_value("restore_protected")
        page.locator("#gate-reason").fill("回看原稿")
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_request("**/api/advance/review") as restored:
            page.locator("#gate-submit").click()
        self.assertEqual(
            restored.value.post_data_json,
            {"action": "restore_protected", "candidate_id": "C2", "expected_revision": 5, "run_id": "run", "reason": "回看原稿"},
        )
