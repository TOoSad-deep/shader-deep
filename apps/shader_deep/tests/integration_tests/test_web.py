"""本机 HTTP 路由和上传任务联通检查, 子进程替身不访问模型服务."""

from __future__ import annotations

import base64
import http.client
import json
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from shader_deep.domain.review_assessment import ReviewAssessment
from shader_deep.domain.review_items import CheckAnswer, CheckFinding, summarize_checks
from shader_deep.domain.scene_planning import RiskProbe
from shader_deep.domain.visual_review import PixelRegion, ReviewSample
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.infrastructure.storage.review_package import capture_review_source, read_review_package, write_review_package
from shader_deep.web.jobs import ArchivedProcess, Job, Submission
from shader_deep.web.server import LocalServer
from shader_deep.workflows.optimization_workflow import WorkflowCandidate, WorkflowState
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.fixtures._review_fixture import review_request
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.test_web import png_bytes

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from pydantic import JsonValue


class WebHTTPTests(TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.server = LocalServer(0, Path(self.temporary.name))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)

    def tearDown(self) -> None:
        self.connection.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary.cleanup()

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        self.connection.request(method, path, body, headers or {})
        response = self.connection.getresponse()
        return response.status, response.read()

    def headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "Origin": self.server.origin, "X-Shader-Token": self.server.token}

    def archived_review_package(self) -> Path:
        root = Path(self.temporary.name)
        reference, candidate = root / "reference.png", root / "candidate.png"
        for path, value in ((reference, 100), (candidate, 90)):
            with Image.new("RGB", (8, 8), (value, value, value)) as image:
                image.save(path)
        region = PixelRegion(left=0, top=0, right=8, bottom=8)
        request = review_request(required=("shape", "layout", "color")).model_copy(
            update={"protocol": "visual_review_v2", "samples": (ReviewSample(label="前圆", reference_region=region, rendered_region=region),)}
        )
        source = capture_review_source(reference, candidate, root / "review-run", request)
        keys = {item.dimension: item.check_id for item in source.criteria.checks}
        major = CheckFinding(
            region="中央", reference_observation="圆环开口可见", rendered_observation="开口被填平", impact="必要开口缺失", severity="major"
        )
        minor = CheckFinding(region="中央", reference_observation="浅灰", rendered_observation="略深", impact="只影响亮度", severity="minor")
        answers = (
            CheckAnswer(check_id=keys["shape"], rationale="开口不同", findings=(major,)),
            CheckAnswer(check_id=keys["layout"], rationale="动态位置无法判断", unassessed_reason="当前帧没有完整动作"),
            CheckAnswer(check_id=keys["color"], rationale="稍暗", findings=(minor,)),
        )
        submission = summarize_checks(source.criteria, source.coverage, answers, summary="整图核对")
        return write_review_package(root / "review", source, submission, check_answers=answers)

    def test_home_static_assets_and_empty_session(self) -> None:
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.server.token.encode(), page)
        for path in ("/studio-v2.html", "/studio-app.js", "/studio.css", "/studio-gates.js", "/api/jobs"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 200)
        self.assertEqual(self.request("GET", "/.env")[0], 404)

    def test_classic_bookmark_redirects_and_old_assets_are_gone(self) -> None:
        self.connection.request("GET", "/classic")
        response = self.connection.getresponse()
        self.assertEqual(response.status, 302)
        self.assertEqual(response.getheader("Location"), "/")
        self.assertEqual(response.read(), b"")
        for path in ("/index.html", "/app.js", "/style.css"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 404)

    def test_cross_origin_token_and_host_checks_block_submission(self) -> None:
        for headers in ({}, {**self.headers(), "Origin": "https://example.com"}, {**self.headers(), "X-Shader-Token": "wrong"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("POST", "/api/jobs", b"{}", headers)[0], 403)
        self.assertEqual(self.request("GET", "/", headers={"Host": "attacker.example"})[0], 403)
        self.assertFalse(self.server.jobs.items)

    def assert_numeric_reroute(self, page: Page, state: dict[str, JsonValue], diagnosis: dict[str, JsonValue]) -> None:
        diagnosis["items"] = [{"route": "numeric_tuning", "parameter_names": ["u_radius"], "evidence": []}]
        state["revision"] = 8
        expect(page.locator("#gate-route-numeric")).to_be_enabled()
        page.locator("#gate-action").select_option("reroute")
        page.locator("#gate-route").select_option("numeric_tuning")
        page.locator("#gate-reason").fill("检查半径")
        with page.expect_request("**/api/advance/archived") as tuned:
            page.locator("#gate-submit").click()
        self.assertEqual(
            tuned.value.post_data_json,
            {
                "action": "reroute",
                "route": "numeric_tuning",
                "reason": "检查半径",
                "run_id": "run-A",
                "expected_revision": 8,
                "candidate_id": "current",
            },
        )

    def assert_explicit_numeric_reroute(self, page: Page) -> None:
        expect(page.locator("#gate-diagnosis")).to_contain_text("code_structure")
        page.locator("#gate-action").select_option("reroute")
        expect(page.locator("#gate-route-numeric")).to_be_enabled()
        page.locator("#gate-route").select_option("numeric_tuning")
        expect(page.locator("#gate-parameter-hint")).to_contain_text("uRed、uRadius")
        page.locator("#gate-parameters").fill("uRed\uff0cuRadius uRed")
        page.locator("#gate-reason").fill("检查外置参数")
        with page.expect_request("**/api/advance/archived") as manual_tuning:
            page.locator("#gate-submit").click()
        self.assertEqual(
            manual_tuning.value.post_data_json,
            {
                "action": "reroute",
                "route": "numeric_tuning",
                "reason": "检查外置参数",
                "run_id": "run-A",
                "expected_revision": 9,
                "candidate_id": "current",
                "parameter_names": ["uRed", "uRadius"],
            },
        )

    def assert_historical_rollback(self, page: Page) -> None:
        page.locator('[data-preview-id="earlier"]').click()
        self.assert_preview_sources(page, "/files/archived/reference.png", "/files/archived/earlier.png")
        expect(page.locator("#gate-summary")).to_contain_text("inconclusive")
        expect(page.locator("#gate-regressions")).to_contain_text("光照")
        expect(page.locator("#gate-assessment")).to_contain_text("评审依据未知")
        expect(page.locator("#gate-assessment")).not_to_contain_text("圆环开口可见")
        expect(page.locator("#gate-diagnosis")).to_be_hidden()
        expect(page.get_by_role("link", name="评审与像素测量")).to_have_attribute("href", "/files/archived/earlier-review/review.json")
        page.locator("#gate-action").select_option("rollback")
        expect(page.locator("#gate-rollback")).to_have_value("earlier")
        page.locator("#gate-rollback").select_option("best")
        page.locator("#gate-reason").clear()
        with page.expect_request("**/api/advance/archived") as rollback:
            page.locator("#gate-submit").click()
        self.assertEqual(rollback.value.post_data_json, {"action": "rollback", "candidate_id": "best", "run_id": "run-A", "expected_revision": 9})

    def assert_preview_sources(self, page: Page, *sources: str) -> None:
        page.wait_for_function(
            """expected => {
                const inspector = document.querySelector(".studio-stage shader-inspector-v2");
                return !inspector.hasAttribute("aria-busy") && JSON.stringify(inspector.images.map(image => image.src)) === JSON.stringify(expected);
            }""",
            arg=list(sources),
        )

    def assert_archived_acceptance(self, page: Page, png: bytes) -> None:
        expect(page.locator("#gate-evidence")).to_contain_text("Δ -10.0")
        assessment = page.locator("#gate-assessment")
        expect(assessment).to_contain_text("圆环开口可见 → 开口被填平")
        expect(assessment).to_contain_text("当前帧没有完整动作")
        expect(assessment).to_contain_text("只影响亮度")
        page.locator("#open-new-run").click()
        page.locator("#nr-file-input").set_input_files({"name": "next-job.png", "mimeType": "image/png", "buffer": png})
        expect(page.locator("#nr-reference-thumb")).to_be_visible()
        page.locator("#nr-reference-thumb").evaluate("(image) => image.decode()")
        self.assert_preview_sources(page, "/files/archived/reference.png", "/files/archived/current.png")
        page.get_by_role("button", name="取消", exact=True).click()
        with page.expect_response("**/candidates/best/assessment"):
            page.locator('[data-preview-id="best"]').click()
        self.assert_preview_sources(page, "/files/archived/reference.png", "/files/archived/current.png")
        expect(page.locator("#gate-summary")).to_contain_text("no_major_issue_observed")
        expect(assessment).to_contain_text("评审依据未知")
        expect(assessment).not_to_contain_text("全部匹配")
        expect(page.locator("#gate-diagnosis")).to_contain_text("evidence_gap")
        expect(page.get_by_role("link", name="诊断建议")).to_have_attribute("href", "/files/archived/best-card.json")
        submissions = []
        page.on("request", lambda request: submissions.append(request.post_data_json) if "/api/advance/" in request.url else None)
        for action in ("accept", "revise", "reroute"):
            page.locator("#gate-action").select_option(action)
            page.locator("#gate-submit").click()
            expect(page.locator("#gate-error")).to_contain_text("请切回本轮候选")
        self.assertEqual(submissions, [])
        page.locator('[data-preview-id="current"]').click()
        self.assert_preview_sources(page, "/files/archived/reference.png", "/files/archived/current.png")
        page.locator("#gate-action").select_option("accept")
        page.locator("#gate-reason").fill("接受当前差异")
        with page.expect_request("**/api/advance/archived") as accepted:
            page.locator("#gate-submit").click()
        self.assertEqual(
            accepted.value.post_data_json,
            {"action": "accept", "candidate_id": "current", "reason": "接受当前差异", "run_id": "run-A", "expected_revision": 7},
        )

    def test_gate_uses_archived_pair_while_another_image_is_staged(self) -> None:
        job_id = "archived"
        directory, run = "/jobs/archived", "output/run-A"
        current = {
            "id": "current",
            "preview_path": "current.png",
            "scope": "scene",
            "verdict": "needs_revision",
            "diagnosis_path": "card.json",
            "review_path": "review",
        }
        best = {
            "id": "best",
            "preview_path": "current.png",
            "review_path": "best-review",
            "diagnosis_path": "best-card.json",
            "verdict": "no_major_issue_observed",
        }
        earlier = {
            "id": "earlier",
            "preview_path": "earlier.png",
            "review_path": "earlier-review",
            "verdict": "inconclusive",
            "regressions": ["光照"],
        }
        files = [
            {"name": f"{run}/{name}", "url": f"/files/{job_id}/{name}"}
            for name in (
                "reference.png",
                "current.png",
                "earlier.png",
                "card.json",
                "best-card.json",
                "review/review.json",
                "best-review/review.json",
                "earlier-review/review.json",
            )
        ]
        state: dict[str, JsonValue] = {
            "revision": 7,
            "directory": f"{directory}/{run}",
            "reference_path": "reference.png",
            "current_candidate": current,
            "best_candidate": best,
            "candidates": [current, best, earlier],
        }
        workflow: dict[str, JsonValue] = {
            "allowed_actions": ["accept", "archive", "reroute", "revise", "rollback"],
            "rollback_candidate_ids": ["best", "earlier"],
            "acceptance": {"candidate_id": "current", "effect": "deliver_scene", "reason_required": True},
        }
        job = {
            "id": job_id,
            "mode": "workflow",
            "status": "gate_b",
            "directory": directory,
            "details": state,
            "files": files,
            "workflow": workflow,
            "sketches": [],
        }
        png = png_bytes()
        folder = self.archived_review_package()
        review = (folder / "review.json").read_bytes()
        package = read_review_package(folder)
        evidence = package.report.evidence
        self.assertIsNotNone(evidence)
        samples = [sample.model_dump(mode="json") for sample in evidence.samples]
        assessment = {**package.assessment_summary.model_dump(mode="json"), "samples": samples}
        unknown = {**ReviewAssessment().model_dump(mode="json"), "samples": []}
        diagnosis: dict[str, JsonValue] = {"items": [{"route": "code_structure", "evidence": []}]}
        self.assertNotIn("action_summary", json.loads(review))
        with sync_playwright() as playwright, playwright.chromium.launch(channel="chromium", headless=True, chromium_sandbox=True) as browser:
            page = browser.new_page()
            page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
            page.route("**/api/jobs/archived/candidates/*/assessment", lambda route: route.fulfill(json=unknown))
            page.route("**/api/jobs/archived/candidates/current/assessment", lambda route: route.fulfill(json=assessment))
            page.route("**/files/archived/*.png", lambda route: route.fulfill(content_type="image/png", body=png))
            page.route("**/files/archived/card.json", lambda route: route.fulfill(json=diagnosis))
            page.route("**/files/archived/best-card.json", lambda route: route.fulfill(json={"items": [{"route": "evidence_gap"}]}))
            page.route("**/review/review.json", lambda route: route.fulfill(content_type="application/json", body=review))
            page.route("**/best-review/review.json", lambda route: route.fulfill(content_type="application/json", body=review))
            page.route("**/earlier-review/review.json", lambda route: route.fulfill(content_type="application/json", body=review))
            page.route("**/api/advance/archived", lambda route: route.fulfill(json={"ok": True}))
            page.goto(self.server.origin)
            self.assert_archived_acceptance(page, png)
            page.locator("#gate-reason").clear()
            page.locator("#gate-action").select_option("reroute")
            expect(page.locator("#gate-route-numeric")).to_be_disabled()
            page.locator("#gate-route").select_option("code_structure")
            page.locator("#gate-action").select_option("revise")
            with page.expect_request("**/api/advance/archived") as revised:
                page.locator("#gate-submit").click()
            self.assertEqual(revised.value.post_data_json, {"action": "revise", "run_id": "run-A", "expected_revision": 7, "candidate_id": "current"})
            self.assert_numeric_reroute(page, state, diagnosis)

            current["render_record_path"] = "parameters.json"
            workflow["parameter_names"] = ["uRed", "uRadius"]
            diagnosis["items"] = [{"route": "code_structure"}]
            state["revision"] = 9
            self.assert_explicit_numeric_reroute(page)
            self.assert_historical_rollback(page)

    def test_retry_current_frame_and_supply_ids_for_an_older_diagnosis(self) -> None:
        current = {"id": "C1", "preview_path": "candidate.png"}
        workflow: dict[str, JsonValue] = {"allowed_actions": ["archive", "reroute", "retry_review"], "gate_b_status": "review"}
        state = {
            "directory": "/jobs/fixed",
            "reference_path": "reference.png",
            "revision": 4,
            "round": 1,
            "max_rounds": 1,
            "current_candidate": current,
        }
        job = {
            "id": "fixed",
            "mode": "workflow",
            "status": "gate_b",
            "directory": "/jobs/fixed",
            "details": state,
            "files": [{"name": name, "url": f"/files/fixed/{name}"} for name in ("reference.png", "candidate.png", "card.json")],
            "workflow": workflow,
            "sketches": [],
        }
        old_card = {"items": [{"route": "observation_error", "source_ref": "user_requirement"}]}
        with sync_playwright() as playwright, playwright.chromium.launch(channel="chromium", headless=True, chromium_sandbox=True) as browser:
            page = browser.new_page()
            page.route("**/api/jobs", lambda route: route.fulfill(json=[job]))
            page.route("**/files/fixed/card.json", lambda route: route.fulfill(json=old_card))
            page.route("**/files/fixed/*.png", lambda route: route.fulfill(content_type="image/png", body=png_bytes()))
            page.route("**/api/advance/fixed", lambda route: route.fulfill(json={"ok": True}))
            page.goto(self.server.origin)
            self.assert_gate_b_status(page, "候选待评审")
            expect(page.locator("#gate-action")).to_have_value("retry_review")
            with page.expect_request("**/api/advance/fixed") as retry:
                page.locator("#gate-submit").click()
            self.assertEqual(retry.value.post_data_json, {"action": "retry_review", "candidate_id": "C1", "run_id": "fixed", "expected_revision": 4})

            current.update(review_path="review", verdict="needs_revision", diagnosis_path="card.json")
            workflow["acceptance"] = {"candidate_id": "C1", "effect": "deliver_scene", "reason_required": True}
            workflow["allowed_actions"] = ["accept", "archive", "reroute", "revise"]
            workflow["gate_b_status"] = "acceptance"
            state["revision"] = 5
            self.assert_gate_b_status(page, "待验收")
            expect(page.locator("#gate-action")).to_have_value("accept")
            self.assertEqual(page.locator('#gate-action option[value="retry_review"]').count(), 0)
            page.locator("#gate-action").select_option("revise")
            page.locator("#gate-disputed").fill("F2, R1")
            with page.expect_request("**/api/advance/fixed") as revise:
                page.locator("#gate-submit").click()
            self.assertEqual(
                revise.value.post_data_json,
                {"action": "revise", "candidate_id": "C1", "run_id": "fixed", "expected_revision": 5, "disputed_ids": ["F2", "R1"]},
            )
            workflow.pop("acceptance")
            workflow["allowed_actions"] = ["archive", "reroute"]
            workflow["gate_b_status"] = "no_candidate"
            state.update(revision=6, current_candidate=None, candidates=[current], reason="本轮生成未选定候选")
            self.assert_gate_b_status(page, "本轮未选定候选")
            self.assert_empty_round_reroute(page)
            workflow.pop("gate_b_status")
            self.assert_gate_b_status(page, "待处理")

    @staticmethod
    def assert_gate_b_status(page: Page, label: str) -> None:
        expect(page.locator("#gate-title")).to_have_text(label)
        expect(page.locator("#studio-run-status")).to_have_text(f"门禁 B · {label}")
        expect(page.locator('[data-job-id="fixed"] .run-item-meta')).to_contain_text(f"门禁 B · {label}")

    def test_benchmark_rows_distinguish_an_empty_round_from_candidates_awaiting_acceptance(self) -> None:
        items = [
            {"task_id": "T-C1-01", "status": "gate_b", "gate_b_status": "acceptance"},
            {"task_id": "T-C5-13", "status": "gate_b", "gate_b_status": "no_candidate"},
            {"task_id": "T-C7-R01", "status": "gate_b", "gate_b_status": "acceptance"},
            {"task_id": "历史运行", "status": "gate_b"},
        ]
        identity = {"dataset_id": "test", "version": "v1", "fingerprint": "fixture"}
        catalog = {**identity, "tasks": [], "suites": []}
        batch = {**identity, "id": "local-fixture", "items": items}
        with sync_playwright() as playwright, playwright.chromium.launch(channel="chromium", headless=True, chromium_sandbox=True) as browser:
            page = browser.new_page()
            page.route("**/api/bench/catalog", lambda route: route.fulfill(json=catalog))
            page.route("**/api/bench/batches", lambda route: route.fulfill(json=[batch]))
            page.goto(self.server.origin + "/?view=bench")
            page.locator('[data-bench-tab="progress"]').click()
            for task, label in (
                ("T-C1-01", "待验收"),
                ("T-C5-13", "本轮未选定候选"),
                ("T-C7-R01", "待验收"),
                ("历史运行", "待处理"),
            ):
                row = page.get_by_role("row").filter(has_text=task)
                expect(row.locator(".pill")).to_have_text(f"门禁 B · {label}")

    def assert_empty_round_reroute(self, page: Page) -> None:
        empty = page.get_by_role("button", name="本轮暂无候选", exact=True)
        expect(empty).to_have_attribute("aria-pressed", "true")
        self.assert_preview_sources(page, "/files/fixed/reference.png")
        expect(page.locator("#gate-summary")).to_contain_text("本轮生成未选定候选")
        page.locator('[data-preview-id="C1"]').click()
        self.assert_preview_sources(page, "/files/fixed/reference.png", "/files/fixed/candidate.png")
        page.locator("#gate-action").select_option("reroute")
        page.locator("#gate-route").select_option("planning_limit")
        page.locator("#gate-reason").fill("更换本轮路线")
        page.locator("#gate-submit").click()
        expect(page.locator("#gate-error")).to_contain_text("请切回本轮候选")
        empty.click()
        self.assert_preview_sources(page, "/files/fixed/reference.png")
        with page.expect_request("**/api/advance/fixed") as reroute:
            page.locator("#gate-submit").click()
        self.assertEqual(
            reroute.value.post_data_json,
            {"action": "reroute", "route": "planning_limit", "reason": "更换本轮路线", "run_id": "fixed", "expected_revision": 6},
        )

    def publish_gate_a(self) -> WorkflowState:
        root = Path(self.temporary.name).resolve() / "start"
        run = root / "output/run-A"
        base = read_planning_package(planning_report(root / "inputs"))
        probes = tuple(RiskProbe(target_ids=(feature,), reason="核对轮廓", context_mode="isolated_solid") for feature in ("F8", "F15"))
        sketch = base.report.sketches[0].model_copy(update={"risk_probes": probes})
        formal = write_planning_package(run / "plan", base.source, base.report.model_copy(update={"sketches": (sketch,)}))
        plan = read_planning_package(formal)
        (run / "reference.png").write_bytes(plan.source.reference_bytes)
        (run / "draft.json").write_text(review_request().model_dump_json(), encoding="utf-8")
        state = WorkflowState(
            directory=str(run),
            revision=4,
            reference_sha256=plan.source.observation_manifest.reference.sha256,
            request=plan.source.request,
            width=32,
            height=24,
            observation_path="plan/observation",
            observation_sha256=plan.source.observation_sha256,
            planning_path="plan",
            planning_sha256=plan.content_sha256,
            criteria_path="draft.json",
            remaining_model_calls=10,
        )
        state = save_fixture(state)
        self.server.jobs.items["start"] = Job("start", root, Submission(mode="workflow", prompt=state.request), ArchivedProcess(0))
        return state

    @staticmethod
    def publish_criteria_failure(state: WorkflowState, *, blocked: bool) -> None:
        revision = 6 if blocked else 5
        error = "草案缺少当前来源"
        phase = "blocked" if blocked else "gate_a"
        state = state.model_copy(update={"phase": phase, "revision": revision, "criteria_path": None, "reason": f"criteria: {error}"})
        events = [
            {
                "event": "stage_error",
                "stage": "criteria",
                "revision": revision - 1,
                "observation": state.observation_path,
                "planning": state.planning_path,
                "error": error,
                "invalid_output": True,
            }
        ]
        if blocked:
            events.append({"event": "state", "phase": phase, "revision": revision})
        run = Path(state.directory)
        (run / "workflow-trace.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        state = save_fixture(state)

    def test_gate_a_submits_two_regions_and_compares_without_accidentally_selecting_a_probe(self) -> None:
        region = {"target_region": {"left": 0, "top": 0, "right": 4, "bottom": 4}}
        state = self.publish_gate_a()
        status, data = self.request("GET", "/api/jobs")
        self.assertEqual(status, 200)
        self.assertLessEqual({"run_probe", "compare_plans", "retry_criteria"}, set(json.loads(data)[0]["workflow"]["allowed_actions"]))
        with sync_playwright() as playwright, playwright.chromium.launch(channel="chromium", headless=True, chromium_sandbox=True) as browser:
            page = browser.new_page()
            page.route("**/api/advance/start", lambda route: route.fulfill(json={"ok": True}))
            page.goto(self.server.origin)
            page.locator("#gate-action").select_option("run_probe")
            page.locator("#gate-sketch").select_option("S1")
            page.locator("#gate-probe").select_option("0")
            page.locator("#gate-second").select_option("1")
            for field in ("gate-probe-context", "gate-second-context"):
                page.locator(f"#{field}").fill(json.dumps(region))
            with page.expect_request("**/api/advance/start") as local:
                page.locator("#gate-submit").click()
            self.assertEqual((local.value.post_data_json["run_id"], local.value.post_data_json["expected_revision"]), ("run-A", state.revision))
            self.assertEqual(local.value.post_data_json["probes"], [{**region, "probe_id": i} for i in range(2)])
            page.locator("#gate-action").select_option("compare_plans")
            page.locator("#gate-rival").select_option(index=1)
            with page.expect_request("**/api/advance/start") as comparison:
                page.locator("#gate-submit").click()
            payload = comparison.value.post_data_json
            self.assertEqual((payload["run_id"], payload["expected_revision"]), ("run-A", state.revision))
            self.assertEqual(payload["comparison_plan"], {"sketch_id": "S1", "alternative_index": 0})
            self.assertNotIn("probe_id", payload)

            page.locator("#gate-action").select_option("retry_criteria")
            expect(page.locator("#gate-reason")).to_have_attribute("required", "")
            page.locator("#gate-reason").fill("补充边缘核对")
            with page.expect_request("**/api/advance/start") as redraft:
                page.locator("#gate-submit").click()
            self.assertEqual(
                redraft.value.post_data_json, {"action": "retry_criteria", "run_id": "run-A", "reason": "补充边缘核对", "expected_revision": 4}
            )

            self.publish_criteria_failure(state, blocked=False)
            expect(page.locator("#gate-action")).to_have_value("retry_criteria")
            expect(page.locator("#gate-reason-field")).to_be_hidden()
            with page.expect_request("**/api/advance/start") as retry:
                page.locator("#gate-submit").click()
            self.assertEqual(retry.value.post_data_json, {"action": "retry_criteria", "run_id": "run-A", "expected_revision": 5})

            self.publish_criteria_failure(state, blocked=True)
            expect(page.locator("#gate-title")).to_have_text("标准草拟受阻")
            expect(page.locator("#gate-reason-field")).to_be_hidden()
            with page.expect_request("**/api/advance/start") as retry:
                page.locator("#gate-submit").click()
            self.assertEqual(retry.value.post_data_json, {"action": "retry_criteria", "run_id": "run-A", "expected_revision": 6})

    def test_workflow_budget_and_time_are_submitted_only_when_set(self) -> None:
        with sync_playwright() as playwright, playwright.chromium.launch(channel="chromium", headless=True, chromium_sandbox=True) as browser:
            page = browser.new_page()
            page.route("**/api/jobs", lambda route: route.fulfill(json={"id": "queued"}) if route.request.method == "POST" else route.continue_())
            page.goto(self.server.origin)
            page.locator("#open-new-run").click()
            page.locator("#nr-mode").select_option("workflow")
            page.locator("#nr-file-input").set_input_files({"name": "reference.png", "mimeType": "image/png", "buffer": png_bytes()})
            expect(page.locator("#nr-reference-thumb")).to_be_visible()
            page.locator("#nr-prompt").fill("画一个球")
            expect(page.locator("#nr-rounds")).to_be_hidden()
            with page.expect_request(lambda request: request.url.endswith("/api/jobs") and request.method == "POST") as first:
                page.locator("#nr-submit").click()
            self.assertNotIn("max_rounds", first.value.post_data_json)
            self.assertNotIn("max_output_tokens", first.value.post_data_json)
            self.assertNotIn("time", first.value.post_data_json)
            expect(page.locator("#new-run-dialog")).to_be_hidden()
            page.locator("#open-new-run").click()
            page.locator("#nr-file-input").set_input_files({"name": "reference.png", "mimeType": "image/png", "buffer": png_bytes()})
            page.locator("#nr-prompt").fill("画一个球")
            page.get_by_text("渲染条件与预算", exact=True).click()
            for field, value in (("nr-rounds", "3"), ("nr-tokens", "1200"), ("nr-time", "-0.25")):
                page.locator(f"#{field}").fill(value)
            with page.expect_request(lambda request: request.url.endswith("/api/jobs") and request.method == "POST") as advanced:
                page.locator("#nr-submit").click()
            payload = advanced.value.post_data_json
            self.assertEqual((payload["max_rounds"], payload["max_output_tokens"], payload["time"]), (3, 1200, -0.25))

    def test_upload_poll_download_and_invalid_requests(self) -> None:
        payload = {"mode": "generate", "prompt": "画一个球", "image": base64.b64encode(png_bytes()).decode()}
        with patch("shader_deep.web.jobs._command", return_value=[sys.executable, "-c", "pass"]):
            status, data = self.request("POST", "/api/jobs", json.dumps(payload).encode(), self.headers())
        self.assertEqual(status, 201)
        identity = json.loads(data)["id"]
        self.server.jobs.items[identity].process.wait(timeout=10)
        status, data = self.request("GET", "/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)[0]["status"], "completed")
        self.assertEqual(self.request("GET", f"/files/{identity}/reference.png"), (200, png_bytes()))
        self.assertEqual(self.request("GET", f"/files/{identity}/%2e%2e/%2e%2e/.env")[0], 404)
        for body in (b"not json", b"{}", b'{"mode":"generate","prompt":""}'):
            self.assertEqual(self.request("POST", "/api/jobs", body, self.headers())[0], 400)

    def test_analysis_migration_error_is_specific_and_other_errors_stay_generic(self) -> None:
        payload = {"mode": "analyze", "prompt": "观察全图", "perspectives": 2}
        with patch("shader_deep.web.jobs.subprocess.Popen") as start:
            status, data = self.request("POST", "/api/jobs", json.dumps(payload).encode(), self.headers())
        self.assertEqual(status, 400)
        self.assertIn("单 Agent", json.loads(data)["error"])
        self.assertIn("perspectives", json.loads(data)["error"])
        start.assert_not_called()
        self.assertFalse(self.server.jobs.items)
        status, data = self.request("POST", "/api/jobs", b'{"mode":"generate","prompt":""}', self.headers())
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)["error"], "参数无效, 请检查图片、要求和数值范围")

    def test_corrupt_workflow_artifact_keeps_history_and_gate_validation_usable(self) -> None:
        root = Path(self.temporary.name).resolve() / "workflow"
        run = root / "output" / "run-A"
        run.mkdir(parents=True)
        snapshot = run / "workflow.json"
        original = json.dumps({"phase": "gate_a", "revision": 1, "criteria_path": "broken.json"})
        snapshot.write_text(original)
        (run / "broken.json").write_text("invalid json")
        request = Submission(mode="workflow", prompt="画圆")
        self.server.jobs.items["workflow"] = Job("workflow", root, request, Mock(poll=Mock(return_value=0)))
        status, data = self.request("GET", "/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)[0]["status"], "gate_a")
        self.assertNotIn("criteria", json.loads(data)[0]["workflow"])

        invalid_text = "不要在错误响应回显这段内容"
        decision = {"action": "generate_scene", "run_id": run.name, "expected_revision": 1, "sketch_id": "S1", "criteria": {"target": [invalid_text]}}
        with patch("shader_deep.web.jobs._launch") as launch:
            status, data = self.request("POST", "/api/advance/workflow", json.dumps(decision).encode(), self.headers())
            self.assertEqual(status, 400)
            message = json.loads(data)["error"]
            self.assertIn("criteria.target", message)
            self.assertNotIn(invalid_text, message)
            status, data = self.request(
                "POST", "/api/advance/workflow", b'{"action":"archive","run_id":"run-A","expected_revision":1}', self.headers()
            )
            self.assertEqual(status, 400)
            self.assertIn("无法校验", json.loads(data)["error"])
            launch.assert_not_called()
        self.assertEqual(snapshot.read_text(), original)
        self.assertEqual(list(root.glob("decision-*.json")), [])

    def test_manual_numeric_reroute_reaches_workflow_cli_without_diagnosis_card(self) -> None:
        root = Path(self.temporary.name).resolve() / "workflow"
        run = root / "output" / "run-A"
        run.mkdir(parents=True)
        digest = "a" * 64
        candidate = WorkflowCandidate(
            id="C1",
            native_id="C1",
            task_id="G1",
            scope="scene",
            time=0,
            sketch_id="S1",
            observation_path="observation",
            planning_path="planning",
            scene_criteria_path="criteria.json",
            scene_criteria_sha256=digest,
            criteria_sha256=digest,
            run_path="generation",
            code_path="candidate.glsl",
            preview_path="candidate.png",
            code_sha256=digest,
            preview_sha256=digest,
            render_record_path="params.json",
        )
        state = WorkflowState(
            directory=str(run),
            phase="gate_b",
            revision=9,
            request="画圆",
            width=8,
            height=8,
            reference_sha256=digest,
            remaining_model_calls=8,
            current_candidate=candidate,
            candidates=(candidate,),
            observation_path=candidate.observation_path,
            planning_path=candidate.planning_path,
            sketch_id=candidate.sketch_id,
            frozen_criteria_path=candidate.scene_criteria_path,
            frozen_criteria_sha256=candidate.scene_criteria_sha256,
        )
        save_fixture(state)
        (run / "params.json").write_text('{"parameter_specs":[{"name":"uRed"}]}')
        (root / "stderr.log").touch()
        request = Submission(mode="workflow", prompt="画圆")
        stopped = Mock(poll=Mock(return_value=0))
        self.server.jobs.items["workflow"] = Job("workflow", root, request, stopped)
        status, data = self.request("GET", "/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)[0]["workflow"]["parameter_names"], ["uRed"])
        decision = {
            "action": "reroute",
            "route": "numeric_tuning",
            "candidate_id": "C1",
            "run_id": "run-A",
            "expected_revision": 9,
            "reason": "检查红色",
            "parameter_names": ["uRed"],
        }
        with patch("shader_deep.web.jobs._launch", return_value=stopped) as launch:
            status, _ = self.request("POST", "/api/advance/workflow", json.dumps(decision).encode(), self.headers())
        self.assertEqual(status, 202)
        command = launch.call_args.args[1]
        self.assertEqual(command[3:-1], ["shader_deep.cli.workflow", "advance", str(run)])
        self.assertEqual(json.loads(Path(command[-1]).read_bytes()), decision)
