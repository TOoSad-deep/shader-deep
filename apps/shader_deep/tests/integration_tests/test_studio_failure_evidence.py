"""在真实工作台和本地制品上核对失败阶段、观察 ID 选择和跨版本判断."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from playwright.sync_api import expect, sync_playwright

from shader_deep.domain.review_items import CheckAnswer, summarize_checks
from shader_deep.domain.visual_review import ReviewSource
from shader_deep.imaging.review_evidence import WorkflowEvidence
from shader_deep.infrastructure.storage.review_package import (
    capture_workflow_review_source,
    freeze_workflow_review,
    read_review_package,
    write_review_package,
)
from shader_deep.web.server import LocalServer
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task


def _seed(root: Path, name: str, *, failed: bool) -> Path:
    job = root / name
    run = job / "output" / "run-history"
    planning_report(run)
    reference = (run / "planning-reference.png").read_bytes()
    (run / "reference.png").write_bytes(reference)
    budget = "Global token budget cannot fund another model request"
    state = WorkflowState(
        directory=str(run.resolve()),
        phase="blocked" if failed else "gate_b",
        request="核对单色测试图",
        width=32,
        height=24,
        reference_sha256=hashlib.sha256(reference).hexdigest(),
        revision=79 if failed else 69,
        round=1,
        max_rounds=1,
        observation_path="observations",
        remaining_model_calls=65,
        remaining_output_tokens=0 if failed else 316,
        reason=budget if failed else None,
        budget_stop=budget if failed else None,
    )
    save_fixture(state)
    events = (
        [
            {"event": "stage_error", "stage": "generation", "revision": 77, "error": budget},
            {"event": "state", "phase": "blocked", "revision": 79},
        ]
        if failed
        else []
    )
    (run / "workflow-trace.jsonl").write_text("".join(json.dumps(x) + "\n" for x in events))
    ledger = {
        "request": {"mode": "workflow", "prompt": "核对单色测试图", "name": "生成预算用尽" if failed else "复核上游观察"},
        "digest": name,
        "code": 1 if failed else 0,
        "cancelled": False,
    }
    (job / ".studio-job").write_text(json.dumps(ledger))
    (job / "stderr.log").touch()
    (job / "stdout.txt").touch()
    return run


class StudioFailureEvidenceTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.failed = _seed(root, "web-output", failed=True)
        self.waiting = _seed(root, "web-dispute", failed=False)
        server = self.enterContext(LocalServer(0, root))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        browser = self.enterContext(sync_playwright()).chromium.launch(channel="chromium", chromium_sandbox=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": 1440, "height": 900})
        self.origin = server.origin

    def open_dispute(self) -> None:
        self.page.goto(self.origin + "/?run=web-dispute")
        self.page.locator("#gate-action").select_option("reroute")
        self.page.locator("#gate-route").select_option("observation_error")
        self.page.locator("#gate-reason").fill("核对观察的局部颜色")

    def _reviewed(self, prior: WorkflowState) -> WorkflowCandidate:
        digest = prior.reference_sha256
        bound = freeze_workflow_review(scene_task().model_copy(update={"requirements": prior.request}))
        image = self.waiting / "reference.png"
        source = capture_workflow_review_source(
            image, image, self.waiting / "assessment-input", bound, WorkflowEvidence(), source=ReviewSource(candidate_id="C1")
        )
        answers = tuple(CheckAnswer(check_id=row.check_id, rationale="核对冻结区域一致") for row in source.criteria.checks)
        result = summarize_checks(source.criteria, source.coverage, answers, summary="固定图一致")
        review = read_review_package(write_review_package(self.waiting / "review", source, result, check_answers=answers))
        code = b"void mainImage(out vec4 c, in vec2 p){c=vec4(0.0);}"
        (self.waiting / "source.glsl").write_bytes(code)
        return WorkflowCandidate(
            id="C1",
            native_id="C1",
            task_id="T1",
            sketch_id="S1",
            scope="scene",
            time=0,
            observation_path="observations",
            planning_path="plan-v1",
            scene_criteria_path="criteria.json",
            scene_criteria_sha256=bound.criteria_sha256,
            criteria_sha256=bound.criteria_sha256,
            run_path="generation",
            code_path="source.glsl",
            preview_path="reference.png",
            code_sha256=hashlib.sha256(code).hexdigest(),
            preview_sha256=digest,
            review_path="review",
            review_sha256=review.content_sha256,
            verdict="no_major_issue_observed",
        )

    def test_budget_gate_actions_follow_the_active_plan_and_comparison(self) -> None:
        path = self.waiting / "workflow.json"
        prior = WorkflowState.model_validate_json(path.read_bytes())
        candidate = self._reviewed(prior)
        reviewed = prior.model_copy(
            update={
                "remaining_model_calls": 0,
                "current_candidate": candidate,
                "candidates": (candidate,),
                "planning_path": candidate.planning_path,
                "sketch_id": candidate.sketch_id,
                "frozen_criteria_path": candidate.scene_criteria_path,
                "frozen_criteria_sha256": candidate.scene_criteria_sha256,
            }
        )
        compared = reviewed.model_copy(update={"phase": "gate_a", "comparison_candidate_ids": (candidate.id,), "comparison_path": "comparison.json"})
        missing = candidate.model_copy(update={"review_path": "missing-report"})
        cases = (
            (reviewed, "review_only_gate", True, ["accept", "archive"]),
            (reviewed.model_copy(update={"current_candidate": missing, "candidates": (missing,)}), "review_only_gate", True, ["archive"]),
            (reviewed.model_copy(update={"planning_path": "plan-v2"}), "review_only_gate", False, ["archive"]),
            (compared, "comparison_only_gate", True, ["select_comparison", "archive"]),
            (compared.model_copy(update={"comparison_path": None}), "comparison_only_gate", False, ["archive"]),
        )
        for index, (state, flag, limited, actions) in enumerate(cases):
            with self.subTest(gate=flag, limited=limited):
                save_fixture(state.model_copy(update={"revision": prior.revision + index + 1}))
                jobs = self.page.request.get(self.origin + "/api/jobs").json()
                job = next(item for item in jobs if item["id"] == "web-dispute")
                self.assertIs(job["workflow"][flag], limited)
                if self.page.url == "about:blank":
                    self.page.goto(self.origin + "/?run=web-dispute")
                menu = self.page.locator("#gate-action option:enabled")
                if state.current_candidate == missing:
                    disabled = self.page.locator('#gate-action option[value="accept"]')
                    expect(disabled).to_be_disabled()
                    expect(disabled).to_contain_text(job["workflow"]["unavailable_actions"]["accept"])
                expect(menu).to_have_count(len(actions))
                self.assertEqual(menu.evaluate_all("items => items.map(item => item.value)"), actions)
                self.assertEqual(job["workflow"]["allowed_actions"], sorted(actions))
                if limited and state.phase == "gate_b":
                    response = self.page.request.get(self.origin + "/api/jobs/web-dispute/candidates/C1/assessment")
                    self.assertTrue(response.ok, response.text())
                    evidence = response.json()
                    if "accept" in actions:
                        self.assertEqual(evidence["status"], "all_checks_match")
                        expect(self.page.locator("#gate-assessment")).to_contain_text("冻结检查项全部匹配")
                        continue
                    self.assertEqual(evidence["status"], "unknown")
                    self.assertEqual(evidence["samples"], [])
                    assessment = self.page.locator("#gate-assessment")
                    expect(assessment).to_contain_text("评审依据未知")
                    expect(assessment).to_be_visible()
                    expect(assessment).not_to_contain_text("全部匹配")

    def test_unreadable_gate_remains_visible_without_enabling_submission(self) -> None:
        path = self.waiting / "workflow.json"
        state = json.loads(path.read_bytes())
        state["remaining_model_calls"] = -1
        path.write_text(json.dumps(state))
        self.page.goto(self.origin + "/?run=web-dispute")
        expect(self.page.locator("#studio-run-status")).to_be_visible()
        expect(self.page.locator("#studio-run-status")).to_have_text("门禁 B · 历史快照 · 仅供查看")
        expect(self.page.locator("#gate-title")).to_have_text("历史快照 · 仅供查看")
        expect(self.page.locator("#gate-submit")).to_be_visible()
        expect(self.page.locator("#gate-submit")).to_be_disabled()

    def test_damaged_collections_still_open_original_archive(self) -> None:
        path = self.waiting / "workflow.json"
        state = json.loads(path.read_bytes())
        errors = []
        self.page.on("pageerror", lambda error: errors.append(str(error)))
        for key, value in (("candidates", {}), ("queued_probes", [{}])):
            with self.subTest(field=key):
                path.write_text(json.dumps({**state, key: value}))
                self.page.goto(self.origin + "/?run=web-dispute")
                expect(self.page.locator("#gate-submit")).to_be_disabled()
                self.page.get_by_text("全部制品", exact=True).click()
                self.page.get_by_role("button", name="JSON output/run-history/workflow.json").click()
                expect(self.page.locator("#studio-file-content")).to_contain_text(f'"{key}": {json.dumps(value)}')
                self.assertEqual(errors, [])

    def test_terminal_stage_requires_matching_trace(self) -> None:
        self.page.goto(self.origin + "/?run=web-output")
        failed = self.page.locator('#studio-stages [aria-current="step"]')
        expect(failed).to_have_attribute("aria-label", "生成 · 受阻")
        expect(self.page.locator("#studio-state-note")).to_contain_text("输出 token 预算已耗尽")
        self.page.get_by_role("button", name="查看失败记录").click()
        expect(self.page.locator("#studio-file-title")).to_contain_text("workflow-trace.jsonl")
        self.page.locator("#studio-file-dialog").press("Escape")
        (self.failed / "workflow-trace.jsonl").write_text('{"event":"stage_error","stage":"review","revision":12,"error":"过期错误"}\n')
        self.page.reload()
        expect(self.page.locator("#studio-run-status")).to_have_text("受阻")
        expect(self.page.locator('#studio-stages [aria-label$="· 受阻"]')).to_have_count(0)

    def test_observation_picker_validates_before_sending(self) -> None:
        self.open_dispute()
        picker = self.page.locator("#gate-observation-picker")
        expect(picker).to_contain_text("F8")
        for value in ("所有", "E9999"):
            self.page.locator("#gate-disputed").fill(value)
            self.page.locator("#gate-submit").click()
            expect(self.page.locator("#gate-error")).to_contain_text(value)
            self.assertEqual(list(self.waiting.parents[1].glob("decision-*.json")), [])
        self.page.locator("#gate-disputed").fill("")
        picker.select_option("F8")
        expect(self.page.locator("#gate-disputed")).to_have_value("F8")
        with self.page.expect_response("**/api/advance/web-dispute") as sent:
            self.page.locator("#gate-submit").click()
        self.assertEqual(sent.value.status, 202)
        self.assertEqual(sent.value.request.post_data_json["disputed_ids"], ["F8"])
