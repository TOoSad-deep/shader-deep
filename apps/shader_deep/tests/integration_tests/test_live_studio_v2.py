"""经本机 HTTP、真实任务子进程与 Chromium 验证 Studio v2 的页面入口."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import Locator, Route, expect, sync_playwright

from shader_deep.rendering import WebGL2Renderer
from shader_deep.web.jobs import ArchivedProcess, _launch
from shader_deep.web.server import LocalServer
from tests.integration_tests._benchmark_fixture import benchmark_fixture
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.test_web import png_bytes

WAIT_FOR_CLI = 60_000


def _local_workflow(root: Path, args: list[str], *, variant: str | None = None) -> subprocess.Popen[bytes]:
    if args[3] not in {"shader_deep.cli.generation", "shader_deep.cli.planning", "shader_deep.cli.workflow", "shader_deep.cli.review"}:
        msg = f"未配置本地模型替身的命令: {args[3]}"
        raise ValueError(msg)
    model_args = [variant] if variant else []
    return _launch(root, [sys.executable, "-u", "-m", "tests.integration_tests._studio_model", *model_args, *args[3:]])


def _rerender(code: str, size: tuple[int, int], time: float) -> bytes:
    # 渲染器的同步 Playwright 独占其工作线程, 不进入测试页面的事件循环.
    with WebGL2Renderer() as renderer:
        return renderer.render(code, *size, time)


class LiveStudioTests(TestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("shader_deep.web.jobs._launch", side_effect=_local_workflow))
        self.server = self.enterContext(LocalServer(0, directory / "jobs"))
        self.server.bench.data = benchmark_fixture(directory / "catalog")
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        chromium = self.enterContext(sync_playwright()).chromium
        browser = self.enterContext(chromium.launch(channel="chromium", chromium_sandbox=True))
        context = self.enterContext(browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce"))
        self.page = context.new_page()
        self.errors: list[str] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.addCleanup(self.assertEqual, self.errors, [])
        self.page.goto(self.server.origin)

    def open_workflow(self, prompt: str) -> None:
        self.page.locator("#open-new-run").click()
        self.page.locator("#nr-mode").select_option("workflow")
        self.page.locator("#nr-file-input").set_input_files({"name": "input.png", "mimeType": "image/png", "buffer": png_bytes()})
        self.page.locator("#nr-prompt").fill(prompt)

    def submit_decision(self, action: str, identity: str) -> dict:
        self.page.locator("#gate-action").select_option(action)
        return self.post_gate(identity)

    def post_gate(self, identity: str) -> dict:
        job = self.server.jobs.items[identity]
        expected = job.workflow_directory().name, job.details()["revision"]
        with self.page.expect_response(f"**/api/advance/{identity}") as sent:
            self.page.locator("#gate-submit").click()
        self.assertEqual(sent.value.status, 202, sent.value.text())
        decision = sent.value.request.post_data_json
        self.assertEqual((decision["run_id"], decision["expected_revision"]), expected)
        return decision

    def branch_workflow(self, variant: str, *, scene_attempts: int | None = None) -> str:
        self.enterContext(patch("shader_deep.web.jobs._launch", side_effect=partial(_local_workflow, variant=variant)))
        self.open_workflow("从网页核验候选交付")
        if scene_attempts is not None:
            self.page.get_by_text("渲染条件与预算", exact=True).click()
            self.page.get_by_label("每轮整图最多渲染次数").fill(str(scene_attempts))
        identity = self.submit_drawer()
        expect(self.page.locator("#gate-sketch")).to_be_visible(timeout=WAIT_FOR_CLI)
        return identity

    def assert_download_matches_candidate(self, identity: str, candidate_id: str) -> None:
        expect(self.page.locator("#studio-run-status")).to_contain_text("完成", timeout=WAIT_FOR_CLI)
        job = self.server.jobs.items[identity]
        state = job.details()
        self.assertEqual(state["current_candidate"]["id"], candidate_id)
        with self.page.expect_download() as download:
            self.page.locator('#studio-delivery a[download="preview.png"]').click()
        path = job.workflow_directory() / state["current_candidate"]["preview_path"]
        png = download.value.path().read_bytes()
        self.assertEqual(png, path.read_bytes())
        with self.page.expect_download() as code:
            self.page.locator('#studio-delivery a[download="shader.baked.glsl"]').click()
        with Image.open(BytesIO(png)) as archived, ThreadPoolExecutor(max_workers=1) as worker:
            reproduced = worker.submit(_rerender, code.value.path().read_text(), archived.size, state["current_candidate"]["time"]).result()
            with Image.open(BytesIO(reproduced)) as rendered:
                self.assertEqual(rendered.convert("RGBA").tobytes(), archived.convert("RGBA").tobytes())

    def test_compare_selects_reviewed_branch_and_downloads_it(self) -> None:
        self.open_workflow("比较两套方案")
        # 七次上游应答加六次对照应答正好用尽额度, 后续人工决定不能再调用模型.
        self.page.get_by_text("渲染条件与预算", exact=True).click()
        self.page.locator("#nr-tokens").fill("13")
        identity = self.submit_drawer()
        page = self.page
        expect(page.locator("#gate-sketch")).to_be_visible(timeout=WAIT_FOR_CLI)
        page.locator("#gate-action").select_option("compare_plans")
        page.locator("#gate-sketch").select_option("S1")
        page.locator("#gate-rival").select_option('{"sketch_id":"S1","alternative_index":0}')
        self.post_gate(identity)
        expect(page.locator('#gate-action option[value="select_comparison"]')).to_be_attached(timeout=WAIT_FOR_CLI)
        expect(page.locator("#gate-comparison figure img")).to_have_count(2)
        expect(page.locator("#gate-comparison figure a")).to_have_count(2)
        page.reload()
        page.locator("#gate-action").select_option("select_comparison")
        self.assertEqual(self.server.jobs.items[identity].details()["remaining_output_tokens"], 0)
        self.assertEqual(page.locator("#gate-action option").count(), 2)
        candidate = page.locator("#gate-selection option").last.get_attribute("value")
        self.assertTrue(candidate)
        page.locator("#gate-selection").select_option(candidate)
        self.post_gate(identity)
        expect(page.locator('#gate-action option[value="accept"]')).to_be_attached(timeout=WAIT_FOR_CLI)
        self.submit_decision("accept", identity)
        self.assert_download_matches_candidate(identity, candidate)
        self.assertEqual(self.server.jobs.items[identity].details()["request_attempts"], 13)

    def test_box_before_plan_survives_probe_promotion_and_download(self) -> None:
        identity = self.branch_workflow("--probe-plan")
        page = self.page
        page.locator("#view-studio [data-box]").click()
        bounds = page.locator('#view-studio [data-side="0"]').bounding_box()
        x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2
        page.mouse.move(x - 14, y - 14)
        page.mouse.down()
        page.mouse.move(x + 24, y + 24, steps=5)
        page.mouse.up()
        expect(page.locator("#gate-action")).to_have_value("run_probe")
        context = page.locator("#gate-probe-context")
        selected = context.input_value()
        self.assertIn("target_region", selected)
        page.locator("#gate-sketch").select_option("S1")
        expect(context).to_have_value(selected)
        page.locator("#gate-probe").select_option("0")
        self.post_gate(identity)
        expect(page.locator("#gate-action option:checked")).to_have_text("晋升局部片段", timeout=WAIT_FOR_CLI)
        local_id = self.server.jobs.items[identity].details()["current_candidate"]["id"]
        self.submit_decision("accept", identity)
        expect(page.locator("#gate-action option:checked")).to_have_text("验收并交付", timeout=WAIT_FOR_CLI)
        state = self.server.jobs.items[identity].details()
        self.assertEqual(state["verified_probes"][0]["candidate_id"], local_id)
        self.assertEqual(state["current_candidate"]["scope"], "scene")
        self.submit_decision("accept", identity)
        self.assert_download_matches_candidate(identity, state["current_candidate"]["id"])

    def test_single_plan_without_risks_disables_inapplicable_actions(self) -> None:
        self.branch_workflow("--single-plan")
        for action in ("run_probe", "compare_plans"):
            expect(self.page.locator(f'#gate-action option[value="{action}"]')).to_be_disabled()
        expect(self.page.locator('#gate-action option[value="generate_scene"]')).to_be_enabled()

    def test_strict_adoption_with_autonomy_waits_for_reason_and_preserves_review(self) -> None:
        self.enterContext(patch("shader_deep.web.jobs._launch", side_effect=partial(_local_workflow, variant="--autonomous-minor-review")))
        page = self.page
        self.open_workflow("核对自主推进后的人工采用")
        page.get_by_text(re.compile("^门禁设置")).click()
        for policy in ("strict-adoption", "autonomous"):
            toggle = page.locator(f"#nr-{policy}")
            expect(toggle).not_to_be_checked()
            toggle.check()
        identity = self.submit_drawer()
        expect(page.locator("#autonomy-status")).to_contain_text("请人工决定采用或修订", timeout=WAIT_FOR_CLI)
        expect(page.locator("#studio-run-status")).to_contain_text("门禁 B")
        expect(page.locator("#strict-adoption-status")).to_be_visible()
        expect(page.locator("#gate-assessment")).to_contain_text("轻微色相差异")
        job = self.server.jobs.items[identity]
        current = job.details()["current_candidate"]
        self.assertEqual((current["sketch_id"], current["minor_issue_count"]), ("S1", 1))
        self.assertIsNone(job.details()["delivery_path"])

        report_url = page.get_by_role("link", name="评审与像素测量").get_attribute("href")
        report = page.request.get(self.server.origin + report_url)
        self.assertTrue(report.ok, report.text())
        reason = self.accept_minor_difference(identity)
        self.assert_strict_delivery(identity, current, reason)

        page.reload()
        page.get_by_role("button", name="全部制品").click()
        report_row = page.locator(".live-file").filter(has=page.locator(f'a[href="{report_url}"]'))
        with page.expect_response(f"**{report_url}") as reopened:
            report_row.get_by_role("button").click()
        expect(page.locator("#studio-file-content")).to_contain_text("轻微色相差异")
        self.assertEqual(reopened.value.body(), report.body())

    def accept_minor_difference(self, identity: str) -> str:
        page = self.page
        page.locator("#gate-action").select_option("accept")
        reason_input = page.locator("#gate-reason")
        expect(reason_input).to_have_attribute("required", "")
        reason_input.fill("  ")
        page.locator("#gate-submit").click()
        expect(page.locator("#gate-error")).to_contain_text("请填写")
        expect(page.locator("#studio-run-status")).to_contain_text("门禁 B")
        expect(page.locator('#studio-delivery a[download="preview.png"]')).to_have_count(0)
        reason = "样品允许这一处轻微色相差异"
        reason_input.fill(reason)
        self.assertEqual(self.post_gate(identity)["reason"], reason)
        return reason

    def assert_strict_delivery(self, identity: str, candidate: dict, reason: str) -> None:
        page = self.page
        expect(page.locator("#studio-run-status")).to_contain_text("完成", timeout=WAIT_FOR_CLI)
        job = self.server.jobs.items[identity]
        run = job.workflow_directory()
        with page.expect_download() as download:
            page.locator('#studio-delivery a[download="acceptance.json"]').click()
        acceptance = json.loads(download.value.path().read_bytes())
        self.assertEqual(acceptance["reason"], reason)
        self.assertEqual(acceptance["candidate_id"], candidate["id"])
        self.assertEqual(acceptance["review_sha256"], candidate["review_sha256"])
        with page.expect_download() as download:
            page.locator('#studio-delivery a[download="preview.png"]').click()
        preview = download.value.path()
        self.assertEqual(preview.read_bytes(), (run / candidate["review_path"] / "rendered.png").read_bytes())
        with Image.open(preview) as image:
            self.assertEqual(image.convert("RGB").getpixel((4, 4)), (128, 0, 134))

    def assert_stable_history_switch(self, panel: Locator, inspector: Locator, reviewed_error: str) -> None:
        stage_height = inspector.evaluate("el => el.getBoundingClientRect().height")
        pending: list[Route] = []

        def hold_preview(route: Route) -> None:
            if route.request.resource_type == "fetch":
                pending.append(route)
            else:
                route.continue_()

        self.page.route("**/candidate-012.png", hold_preview)
        try:
            with self.page.expect_request(lambda req: req.resource_type == "fetch" and req.url.endswith("/candidate-012.png")):
                panel.locator(".gen-frame").last.click()
            expect(panel.locator(".gen-frame-detail strong")).to_contain_text("012 · 内部试稿")
            expect(inspector.locator("figure").nth(1)).to_be_visible()
            expect(inspector.locator('[data-cap="1"]')).to_contain_text("002 · 已独立评审")
            expect(inspector.locator("[data-pixel-metrics]")).to_have_text(reviewed_error)
            self.assertEqual(inspector.evaluate("el => el.getBoundingClientRect().height"), stage_height)
        finally:
            for route in pending:
                route.continue_()
            self.page.unroute("**/candidate-012.png", hold_preview)

    def test_internal_frames_show_failed_render_patch_and_independent_review_selection(self) -> None:
        identity = self.branch_workflow("--patch-history", scene_attempts=12)
        self.page.locator("#gate-sketch").select_option("S1")
        self.submit_decision("generate_scene", identity)
        expect(self.page.locator('#gate-action option[value="accept"]')).to_be_attached(timeout=WAIT_FOR_CLI)
        self.page.get_by_role("button", name="生成 · 已记录").click()
        panel = self.page.locator(".gen-history")
        expect(panel.locator(".gen-frame")).to_have_count(12)
        expect(panel.locator(".gen-frame img")).to_have_count(11)
        expect(panel.locator(".gen-budget")).to_contain_text("渲染尝试 12 / 12")
        expect(panel.locator(".gen-frame-detail strong")).to_contain_text("002 · 已独立评审")
        inspector = self.page.locator(".studio-stage shader-inspector-v2")
        metrics = inspector.locator("[data-pixel-metrics]")
        expect(metrics).to_contain_text("RGB MAE")
        reviewed_error = metrics.inner_text()
        self.assert_stable_history_switch(panel, inspector, reviewed_error)
        expect(inspector.locator('[data-cap="1"]')).to_contain_text("012 · 内部试稿")
        expect(metrics).to_contain_text("RGB MAE")
        self.assertNotEqual(metrics.inner_text(), reviewed_error)
        self.assertEqual(inspector.evaluate("el => el.images[1].src"), panel.locator(".gen-frame img").last.get_attribute("src"))
        expect(panel.locator(".gen-frame-detail strong")).to_contain_text("012 · 内部试稿")
        expect(panel.locator(".gen-frame-detail")).to_contain_text("基线 002 → F8 · M2")
        expect(panel.get_by_label("查看生成依据的观察目标")).to_have_value("F8")
        panel.get_by_role("button", name="与参考图对照").click()
        expect(self.page.get_by_role("dialog").locator("[data-pixel-metrics]")).to_contain_text("RGB MAE")
        self.page.get_by_role("button", name="关闭", exact=True).click()
        panel.locator(".gen-frame").first.click()
        expect(self.page.locator("#studio-films")).to_contain_text("无渲染图")
        expect(inspector.locator("figure").nth(1)).to_be_hidden()
        expect(metrics).to_be_hidden()
        self.page.locator("#gate-submit").click()
        expect(self.page.locator("#gate-error")).to_contain_text("请切回本轮候选")
        self.page.locator("#studio-films .film-btn").first.click()
        expect(panel.locator('.gen-frame[aria-pressed="true"]')).to_contain_text("002")
        expect(inspector.locator('[data-cap="1"]')).to_contain_text("002 · 已独立评审")
        expect(metrics).to_have_text(reviewed_error)
        self.assertTrue(self.server.jobs.items[identity].details()["current_candidate"]["native_id"].endswith("c002"))

    def test_stage_graph_opens_from_collapsed_drawer_and_follows_observation_into_plan(self) -> None:
        self.open_workflow("检查两圆交叠关系")
        identity = self.submit_drawer()
        expect(self.page.locator("#gate-sketch")).to_be_visible(timeout=WAIT_FOR_CLI)
        drawer = self.page.locator("#studio-drawer")
        self.page.get_by_role("button", name="抽屉 · 标准").click()
        self.page.get_by_role("button", name="抽屉 · 展开").click()
        expect(drawer).to_be_hidden()
        self.page.get_by_role("button", name="观察 · 已记录").click()
        graph = drawer.locator("sd-stage-graph")
        expect(graph.get_by_role("heading", name="阶段全图")).to_be_visible()
        graph.locator('[data-id="R9"]').click()
        graph.get_by_role("button", name="在规划全图中查看 R9").click()
        expect(graph.locator('[data-id="R9"]')).to_have_attribute("aria-pressed", "true")
        expect(graph.locator(".sg-node.linked")).to_have_attribute("data-id", "M3")
        graph.locator('[data-id="M3"]').click()
        graph.get_by_text("查看报告原文 · M3").click()
        expect(graph.locator("pre")).to_contain_text("多点求值底层颜色")
        self.assertEqual(self.server.jobs.items[identity].status(), "gate_a")

    def test_workflow_drawer_defaults_blank_requirements_and_preserves_custom_text(self) -> None:
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)):
            for prompt, expected in (("", "按参考图复刻整张图"), ("  \n ", "按参考图复刻整张图"), ("优先还原高光", "优先还原高光")):
                with self.subTest(prompt=prompt):
                    self.open_workflow(prompt)
                    job = self.server.jobs.items[self.submit_drawer()]
                    self.assertEqual(job.request.prompt, expected)
                    self.assertEqual((job.root / "reference.png").read_bytes(), png_bytes())

    def assert_minor_review_allows_acceptance_without_reason(self, identity: str, candidate_id: str) -> None:
        response = self.page.request.get(f"{self.server.origin}/api/jobs/{identity}/candidates/{candidate_id}/assessment")
        self.assertTrue(response.ok, response.text())
        assessment = response.json()
        self.assertEqual(assessment["status"], "differences_observed")
        self.assertEqual([row["severity"] for row in assessment["differences"]], ["minor"])
        panel = self.page.locator("#gate-assessment")
        expect(panel).to_contain_text("轻微色相差异")
        expect(panel).to_be_visible()
        expect(panel).not_to_contain_text("全部匹配")
        expect(self.page.locator("#gate-reason")).not_to_have_attribute("required", "")

    def test_upload_retry_then_approve_and_download(self) -> None:
        self.enterContext(patch("shader_deep.web.jobs._launch", side_effect=partial(_local_workflow, variant="--minor-review")))
        self.open_workflow("验证上传的紫色参考图")
        with (
            patch("shader_deep.web.jobs._launch", side_effect=OSError("fixture")),
            self.page.expect_response(lambda res: res.url.endswith("/api/jobs") and res.request.method == "POST") as rejected,
        ):
            self.page.locator("#nr-submit").click()
        self.assertEqual(rejected.value.status, 500)
        expect(self.page.locator("#nr-error")).to_be_visible()
        expect(self.page.locator("#nr-prompt")).to_have_value("验证上传的紫色参考图")
        with self.page.expect_response(lambda res: res.url.endswith("/api/jobs") and res.request.method == "POST") as created:
            self.page.locator("#nr-submit").click()
        self.assertEqual(created.value.status, 201, created.value.text())
        identity = created.value.json()["id"]
        job = self.server.jobs.items[identity]
        self.assertEqual((job.root / "reference.png").read_bytes(), png_bytes())
        self.assertIsInstance(job.process, subprocess.Popen, "重试已确认未启动的任务应派发新进程")
        job.process.wait(timeout=60)
        self.assertEqual(job.status(), "gate_a", job.snapshot()["log"])
        expect(self.page.locator("#gate-sketch")).to_be_visible(timeout=WAIT_FOR_CLI)
        self.page.reload()
        self.page.locator("#gate-sketch").select_option("S1")
        approved = self.submit_decision("generate_scene", identity)
        self.assertEqual(approved["sketch_id"], "S1")
        job.process.wait(timeout=60)
        self.assertEqual(job.status(), "gate_b", job.snapshot()["log"])
        expect(self.page.locator("#gate-action option[value=accept]")).to_be_attached(timeout=WAIT_FOR_CLI)
        self.assert_minor_review_allows_acceptance_without_reason(identity, job.details()["current_candidate"]["id"])
        accepted = self.submit_decision("accept", identity)
        self.assertNotIn("reason", accepted)
        self.assertGreater(accepted["expected_revision"], approved["expected_revision"])
        expect(self.page.locator("#studio-run-status")).to_contain_text("完成", timeout=WAIT_FOR_CLI)
        self.page.reload()
        expect(self.page.locator("#studio-run-status")).to_contain_text("完成")
        state = job.details()
        run = job.workflow_directory()
        self.assertIsNotNone(run)
        candidates = state["candidates"]
        self.assertEqual(accepted["candidate_id"], candidates[-1]["id"])
        delivery = run / state["delivery_path"] / "preview.png"
        with self.page.expect_download() as downloaded:
            self.page.locator(f'#studio-delivery a[download][href="{job.url(delivery)}"]').click()
        preview = downloaded.value.path()
        self.assertEqual(preview.read_bytes(), (run / candidates[-1]["preview_path"]).read_bytes())
        with Image.open(preview) as image:
            self.assertEqual(image.convert("RGB").getpixel((4, 4)), (128, 0, 134))

    def test_import_continue_from_observation_and_restore_selected_job(self) -> None:
        material = Path(self.enterContext(TemporaryDirectory()))
        planning_report(material)
        self.page.locator("#open-new-run").click()
        self.page.locator("#nr-mode").select_option("import")
        self.page.locator("#nr-import-dir").set_input_files(material / "observations")
        self.page.locator("#nr-name").fill("导入我已有的观察")
        archive = self.submit_drawer()
        self.page.get_by_role("button", name="用这份观察继续规划").click()
        self.page.locator("#nr-prompt").fill("按照已核对的观察复刻整图")
        self.page.locator("#nr-name").fill("从历史观察继续规划")
        plan = self.submit_drawer()
        planned_job = self.server.jobs.items[plan]
        self.assertEqual(planned_job.request.source, archive)
        planned_job.process.wait(timeout=60)
        self.assertEqual(planned_job.status(), "completed", planned_job.snapshot()["log"])
        self.page.get_by_role("button", name="用这份方案继续生成").click()
        self.page.locator("#nr-sketch").select_option("S1")
        generated = self.submit_drawer()
        result = self.server.jobs.items[generated]
        self.assertEqual(result.request.source, plan)
        result.process.wait(timeout=60)
        self.assertIn(result.status(), {"completed", "presented"}, result.snapshot()["log"])
        self.assertTrue(any((result.root / "output").rglob("*.glsl")))
        self.page.locator(f'[data-job-id="{archive}"]').click()
        self.page.reload()
        expect(self.page.locator("#studio-run-title")).to_have_text("导入我已有的观察")
        expect(self.page.get_by_role("button", name="用这份观察继续规划")).to_be_visible()

    def submit_drawer(self) -> str:
        with self.page.expect_response(lambda res: res.url.endswith("/api/jobs") and res.request.method == "POST") as sent:
            self.page.locator("#nr-submit").click()
        self.assertEqual(sent.value.status, 201, sent.value.text())
        return sent.value.json()["id"]

    def test_shader_compile_failure_then_download_rendered_color(self) -> None:
        self.page.locator('[data-nav="lab"]').click()
        editor = self.page.locator("#lab-code")
        editor.fill("void mainImage(out vec4 c, in vec2 p) { c = missing; }")
        self.page.locator("#lab-compile").click()
        expect(self.page.locator("#lab-compile-msg")).to_contain_text("missing")
        editor.fill("void mainImage(out vec4 c, in vec2 p) { c = vec4(1., 0., 0., 1.); }")
        self.page.locator("#lab-compile").click()
        expect(self.page.locator("#lab-compile-msg")).to_contain_text("编译通过")
        with self.page.expect_download() as downloaded:
            self.page.locator("#lab-download-png").click()
        with Image.open(downloaded.value.path()) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.convert("RGBA").getextrema(), ((255, 255), (0, 0), (0, 0), (255, 255)))

    def test_canvas_crop_publishes_real_pixels(self) -> None:
        self.page.locator('[data-nav="canvas"]').click()
        expect(self.page.locator("#flow-template-select")).to_be_enabled()
        self.page.locator("#fn-upload-png").set_input_files({"name": "purple.png", "mimeType": "image/png", "buffer": png_bytes()})
        expect(self.page.locator("#view-canvas")).to_contain_text("purple.png")
        self.page.reload()
        expect(self.page.locator("#view-canvas")).to_contain_text("purple.png")
        self.page.locator("#flow-run-all").click()
        expect(self.page.locator("#flow-stats-text")).to_contain_text("已完成", timeout=WAIT_FOR_CLI)
        self.page.locator('[data-node-id="crop"] .flow-node-title').click()
        crop = self.page.locator('a[data-artifact="crop"]')
        response = self.page.request.get(crop.evaluate("a => a.href"))
        self.assertEqual(response.status, 200)
        with Image.open(BytesIO(response.body())) as image:
            self.assertEqual(image.convert("RGB").getextrema(), ((128, 128), (0, 0), (128, 128)))
            self.assertEqual(image.size, (1, 1))
        self.page.locator('button[data-review-node="crop"]').click()
        expect(self.page.locator("#nr-mode")).to_have_value("review")
        expect(self.page.locator("#nr-rendered-source")).to_have_value(re.compile(r"/canvas-files/.+/crop/crop$"))
        self.assertFalse(self.server.jobs.items)

    def canvas_template(self, template: str) -> dict:
        self.page.locator('[data-nav="canvas"]').click()
        self.page.locator("#flow-template-select").select_option(template)
        self.page.locator("#fn-upload-png").set_input_files({"name": "purple.png", "mimeType": "image/png", "buffer": png_bytes()})
        expect(self.page.locator("#view-canvas")).to_contain_text("purple.png")

        def launch(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            self.assertEqual(args[:3], [sys.executable, "-m", "shader_deep.web.canvas_worker"])
            command = [*args[:2], "tests.integration_tests._studio_model", *args[2:]]
            return subprocess.Popen(command, **kwargs)  # noqa: S603  # 子进程只允许测试用本地模型模块与服务端分配的工作目录.

        with (
            patch("shader_deep.web.canvas.subprocess", wraps=subprocess, DEVNULL=subprocess.DEVNULL, Popen=launch),
            self.page.expect_response(lambda res: res.url.endswith("/api/canvas/runs") and res.request.method == "POST") as submitted,
        ):
            self.page.locator("#flow-run-all").click()
        self.assertEqual(submitted.value.status, 201, submitted.value.text())
        identity = submitted.value.json()["id"]
        status = self.page.locator("#flow-stats-text")
        expect(status).to_contain_text(re.compile("已完成|失败"), timeout=WAIT_FOR_CLI)
        state = self.page.request.get(f"{self.server.origin}/api/canvas/runs/{identity}").json()
        self.assertEqual(state["status"], "completed", state)
        return state["nodes"]

    def test_canvas_parallel_reviews_both_routes(self) -> None:
        nodes = self.canvas_template("parallel")
        for role in ("default", "alt"):
            self.assertEqual(nodes[role]["status"], "completed")
            self.assertEqual(nodes[role]["outputs"]["glsl"]["type"], "glsl")
        for role in ("reviewA", "reviewB"):
            response = self.page.request.get(self.server.origin + nodes[role]["outputs"]["report"]["url"])
            self.assertEqual(response.json()["verdict"], "needs_revision")

    def test_canvas_composes_crops_back_to_full_size(self) -> None:
        nodes = self.canvas_template("compose")
        for name, dimensions in (("cropA", (4, 8)), ("cropB", (4, 8)), ("preview", (8, 8))):
            artifact = next(iter(nodes[name]["outputs"].values()))
            response = self.page.request.get(self.server.origin + artifact["url"])
            with Image.open(BytesIO(response.body())) as image:
                self.assertEqual(image.size, dimensions)

    def test_canvas_diagnoses_review_of_tuned_candidate(self) -> None:
        nodes = self.canvas_template("closedloop")
        self.assertEqual(nodes["opt"]["status"], "completed")
        response = self.page.request.get(self.server.origin + nodes["diagnose"]["outputs"]["advice"]["url"])
        suggestion = response.json()
        self.assertEqual(suggestion["items"][0]["route"], "code_structure")
        self.assertEqual(suggestion["model_calls"], 1)

    def test_benchmark_single_task_opens_its_actual_job(self) -> None:
        self.page.locator('[data-nav="bench"]').click()
        self.page.get_by_label("每题模型调用上限").fill("40")
        self.page.get_by_label("每题输出 token 上限").fill("100000")
        with self.page.expect_response(lambda res: res.url.endswith("/api/bench/batches") and res.request.method == "POST") as started:
            self.page.locator("[data-quick-single]").first.click()
        self.assertTrue(started.value.ok, started.value.text())
        request = started.value.request.post_data_json
        self.assertEqual(len(request["task_ids"]), 1)
        self.assertEqual((request["max_model_calls"], request["max_output_tokens"]), (40, 100_000))
        queue = self.page.locator("[data-enter-queue]")
        expect(queue).to_be_enabled(timeout=WAIT_FOR_CLI)
        queue.click()
        expect(self.page.locator("#gate-title")).to_contain_text(re.compile("门禁|方案"))
        identity = next(iter(self.server.jobs.items))
        expect(self.page.locator(f'[data-job-id="{identity}"]')).to_be_visible()
        self.assertEqual(self.server.jobs.items[identity].status(), "gate_a")
        state = self.server.jobs.items[identity].workflow_state()
        self.assertIsNotNone(state)
        self.assertEqual((state.max_model_calls, state.max_output_tokens), (40, 100_000))

    def _assert_changed_reference_blocks_grade(self, grade: Locator) -> None:
        asset = self.server.bench.data.loaded.asset_root / "media" / "c1.png"
        saved = asset.read_bytes()
        try:
            asset.write_bytes(png_bytes())
            with self.page.expect_response(lambda res: res.url.endswith("/grade/check")) as check:
                grade.click()
            self.assertEqual(check.value.status, 400)
            expect(self.page.locator("[data-bench-message]")).to_contain_text("摘要不一致")
            expect(self.page.locator("dialog[open] form[data-grade-form]")).to_have_count(0)
        finally:
            asset.write_bytes(saved)

    def test_benchmark_grading_rerun_and_comparable_matrix(self) -> None:
        task = "T-C7-R01"
        self.page.locator('[data-nav="bench"]').click()

        def archive_and_grade(verdict: str) -> str:
            queue = self.page.locator("[data-enter-queue]")
            expect(queue).to_be_enabled(timeout=WAIT_FOR_CLI)
            queue.click()
            self.page.reload()
            expect(self.page.locator("[data-queue-exit]")).to_be_visible()
            expect(self.page.locator("#gate-action option[value=archive]")).to_be_attached(timeout=WAIT_FOR_CLI)
            identity = self.page.evaluate("window.SDLive.selectedId")
            self.submit_decision("archive", identity)
            self.page.locator("[data-queue-exit]").click()
            grade = self.page.locator(f'[data-grade="{task}"]')
            expect(grade).to_be_enabled(timeout=WAIT_FOR_CLI)
            if verdict == "fail":
                self._assert_changed_reference_blocks_grade(grade)
            grade.click()
            form = self.page.locator("form[data-grade-form]")
            form.locator("select").select_option(verdict)
            form.locator("textarea").fill(f"核对边界题的受阻记录与人工标准, 登记 {verdict}")
            with self.page.expect_response(lambda res: res.url.endswith("/grade")) as graded:
                form.locator("button[type=submit]").click()
            self.assertTrue(graded.value.ok, graded.value.text())
            self.assertEqual(graded.value.json()["items"][0]["grade"], verdict)
            return graded.value.json()["id"]

        self.page.locator(f'[data-quick-single="{task}"]').click()
        first = archive_and_grade("fail")
        self.page.reload()
        expect(self.page.locator(".bench-content tbody")).to_contain_text("未通过")
        self.page.locator('[data-bench-tab="report"]').click()
        with self.page.expect_response(lambda res: res.url.endswith("/api/bench/batches") and res.request.method == "POST") as rerun:
            self.page.locator("[data-rerun-failed]").click()
        self.assertEqual(rerun.value.request.post_data_json["task_ids"], [task])
        second = archive_and_grade("pass")
        self.assertNotEqual(first, second)
        self.page.locator('[data-bench-tab="report"]').click()
        self.page.locator("#bench-baseline").select_option(first)
        expect(self.page.locator(".kpi-box").filter(has_text="从未通过到通过")).to_contain_text("1 题")
        self.page.locator('[data-drill^="C7:"]').click()
        detail = self.page.locator(".drilldown-panel tbody tr")
        expect(detail.locator("td").nth(1)).to_have_text("未通过")
        expect(detail.locator("td").nth(2)).to_have_text("通过")
        expect(self.page.locator("[data-rerun-failed]")).to_be_disabled()
