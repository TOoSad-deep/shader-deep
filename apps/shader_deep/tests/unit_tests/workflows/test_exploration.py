"""通过公开工作流入口验证从已交付候选继续探索的真实模型输入."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from unittest.mock import patch

from shader_deep.api import (
    ExplorationBudget,
    ExplorationClassification,
    ExplorationPlan,
    ExplorationRequest,
    GateBDecision,
    WorkflowState,
    advance_workflow,
    classify_exploration,
    read_exploration,
    read_workflow,
    start_exploration,
)
from shader_deep.domain.review_items import CheckAnswer, CheckFinding, summarize_checks
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.visual_review import BoundReviewCriteria, ReviewSource
from shader_deep.imaging.review_evidence import WorkflowEvidence
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.infrastructure.storage.review_package import (
    capture_workflow_review_source,
    freeze_workflow_review,
    read_review_package,
    write_review_package,
)
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.diagnosis import FindingDiagnosis, RevisionProposal
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate
from shader_deep.workflows.optimization_workflow.storage import _fingerprint
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.agents.test_generation_memory import _image_url, _preview, memory_images, memory_receipts
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.fixtures._review_fixture import review_request
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture

if TYPE_CHECKING:
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.diagnosis import PreparedDiagnosis

_GLSL = """uniform float u_gain;
void mainImage(out vec4 c, in vec2 p) {
    float tone = u_gain > 0.9 ? sqrt(u_gain) : u_gain;
    c = vec4(vec3(tone), 1.0);
}"""
_SPEC = ParameterSpec(name="u_gain", type="float", min=0.0, max=1.0, default=0.5, target_ref="F8")
_ORIGINAL_PREVIEW = _preview("purple")


class _Renderer(ThreadBoundRenderer):
    calls: ClassVar[list[tuple[str, int, int, float, dict[str, object]]]] = []

    def render(self, code: str, width: int, height: int, time: float, **kwargs: object) -> bytes:
        super().render(code, width, height, time)
        self.calls.append((code, width, height, time, kwargs))
        return _preview("blue")


class ExplorationTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        _Renderer.calls = []
        self.source = self.root / "runs" / "run-original"
        self.source_state = self._publish_source()
        self.original = self._artifacts(self.source)
        self.glsl = _GLSL
        self.uniform = 0.75
        self.review_findings: list[CheckFinding] = []
        self.response = self._render_and_review
        self.enterContext(patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", _Renderer))

    def _publish_source(self, glsl: str = _GLSL) -> WorkflowState:
        plan = read_planning_package(planning_report(self.source))
        reference = plan.source.reference_path
        code, preview, render = (self.source / name for name in ("base.glsl", "base.png", "base-render.json"))
        preview.write_bytes(_ORIGINAL_PREVIEW)
        code.write_bytes(glsl.encode())
        CandidateParameters(specs=(_SPEC,), uniforms={"u_gain": 0.5}).save(render, code, preview, time=1.5)
        criteria = self._criteria(plan.source.request)
        review = self._source_review(reference, preview, criteria)
        candidate = self._source_candidate(code, preview, render, criteria, review.content_sha256, plan.content_sha256)
        state = WorkflowState(
            directory=str(self.source),
            phase="gate_b",
            reference_path=reference.relative_to(self.source).as_posix(),
            reference_sha256=_fingerprint(reference),
            request=plan.source.request,
            width=32,
            height=24,
            time=1.5,
            visual_memory=True,
            observation_path="observations",
            planning_path="planning-report",
            planning_sha256=plan.content_sha256,
            frozen_criteria_path="criteria.json",
            frozen_criteria_sha256=criteria.criteria_sha256,
            sketch_id="S1",
            alternative_index=0,
            remaining_model_calls=1,
            current_candidate=candidate,
            candidates=(candidate,),
        )
        write_snapshot(self.source / "criteria.json", criteria.model_dump(mode="json"))
        state = save_fixture(state)
        return advance_workflow(self.source, approved(state, GateBDecision(action="accept")))

    @staticmethod
    def _criteria(requirements: str) -> BoundReviewCriteria:
        request = review_request()
        dims = tuple(row.model_copy(update={"source_refs": ("F8",)}) if row.required_checks else row for row in request.dimensions)
        return freeze_workflow_review(request.model_copy(update={"protocol": "visual_review_v2", "requirements": requirements, "dimensions": dims}))

    def _source_review(self, reference: Path, preview: Path, criteria: BoundReviewCriteria) -> ReviewPackage:
        source = capture_workflow_review_source(
            reference,
            preview,
            self.source / "review-input",
            criteria,
            WorkflowEvidence(rendered_time=1.5),
            source=ReviewSource(candidate_id="source-delivery"),
        )
        answers = tuple(CheckAnswer(check_id=item.check_id, rationale="来源轮廓证据") for item in source.criteria.checks)
        assessment = summarize_checks(source.criteria, source.coverage, answers, summary="来源正式评审")
        return read_review_package(write_review_package(self.source / "formal-review", source, assessment, check_answers=answers))

    @staticmethod
    def _source_candidate(
        code: Path, preview: Path, render: Path, criteria: BoundReviewCriteria, review_sha256: str, planning_sha256: str
    ) -> WorkflowCandidate:
        return WorkflowCandidate(
            id="source-delivery",
            native_id="source-native",
            task_id="source",
            planning_path="planning-report",
            planning_sha256=planning_sha256,
            observation_path="observations",
            scene_criteria_path="criteria.json",
            scene_criteria_sha256=criteria.criteria_sha256,
            sketch_id="S1",
            alternative_index=0,
            run_path="generation",
            code_path=code.name,
            preview_path=preview.name,
            render_record_path=render.name,
            render_record_sha256=_fingerprint(render),
            code_sha256=_fingerprint(code),
            preview_sha256=_fingerprint(preview),
            scope="scene",
            verdict="no_major_issue_observed",
            criteria_sha256=criteria.criteria_sha256,
            review_path="formal-review",
            review_sha256=review_sha256,
            time=1.5,
        )

    def _render_and_review(self, request: dict[str, object]) -> dict[str, object]:
        tools = {item["function"]["name"] for item in request["tools"]}
        if "finish_review" in tools:
            blocks = [
                block["text"]
                for message in request["messages"]
                if isinstance(message["content"], list)
                for block in message["content"]
                if block.get("type") == "text"
            ]
            checks = next(json.loads(block)["answerable_checks"] for block in blocks if '"kind": "visual_review_context"' in block)
            findings = [self.review_findings.pop(0).model_dump(mode="json")] if self.review_findings else []
            return self.call(
                "finish_review",
                {
                    "summary": "已核对探索候选",
                    "answers": [{"check_id": check["check_id"], "rationale": "核对当前候选轮廓", "findings": findings} for check in checks],
                    "limitations": [],
                },
            )
        rendered = [result for result in memory_receipts(request) if result.get("status") == "rendered"]
        if rendered:
            return self.call("finish_shader", {"candidate_id": rendered[-1]["candidate_id"], "assessment": "已回看新版本", "remaining_targets": []})
        return self.call("render_shader", {"glsl_code": self.glsl, "parameter_specs": [{**_SPEC.model_dump(mode="json"), "default": self.uniform}]})

    @staticmethod
    def _artifacts(root: Path) -> dict[str, bytes]:
        return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    @staticmethod
    def _request(identity: str, *, calls: int = 6) -> ExplorationRequest:
        return ExplorationRequest(
            request_id=identity, relationship="same_implementation", intention="测试一组新参数", budget=ExplorationBudget(max_model_calls=calls)
        )

    def _complete(self, identity: str, *, source: Path | None = None) -> tuple[Path, str]:
        result = start_exploration(source or self.source, self._request(identity))
        self.assertEqual(result.phase, "gate_b", result.reason)
        child = Path(result.directory)
        self.assertIsNotNone(result.current_candidate)
        done = advance_workflow(child, approved(result, GateBDecision(action="accept", expected_revision=result.revision)))
        self.assertEqual(done.phase, "completed")
        return child, done.current_candidate.id

    def test_consumes_verified_source_then_reviews_and_delivers_a_new_parameter_version(self) -> None:
        child, candidate = self._complete("one")
        status = read_exploration(child)
        self.assertIsNotNone(status)
        self.assertEqual(status.source.candidate_id, "source-delivery")
        self.assertEqual(status.group.relationship, "unconfirmed")
        self.assertEqual(status.delivered_candidate_id, candidate)
        payload = task_payloads(self.requests[0])[0]["approved_revision"]
        self.assertEqual(payload["baseline_glsl"], _GLSL)
        self.assertEqual(payload["parameterized_render"]["render"], {"time": 1.5, "uniforms": {"u_gain": 0.5}})
        self.assertIn("来源轮廓证据", payload["guidance"])
        self.assertIn(status.source.review_sha256, payload["guidance"])
        self.assertIn(_image_url(_ORIGINAL_PREVIEW), memory_images(self.requests[0]))
        self.assertEqual(_Renderer.calls[0], (_GLSL, 32, 24, 1.5, {"uniforms": {"u_gain": 0.75}}))
        self.assertEqual(json.loads((child / "delivery" / "uniforms.json").read_bytes()), {"u_gain": 0.75})
        self.assertEqual((child / "exploration-source" / "delivery" / "preview.png").read_bytes(), _ORIGINAL_PREVIEW)
        self.assertIsNone(read_exploration(self.source))
        stale = ExplorationClassification(relationship="same_implementation", expected_candidate_id="other", reason="保持原画法")
        with self.assertRaisesRegex(ValueError, "候选已变化"):
            classify_exploration(child, stale)
        choice = stale.model_copy(update={"expected_candidate_id": candidate})
        group = classify_exploration(child, choice)
        self.assertEqual(group, classify_exploration(child, choice))
        self.assertEqual(group.group_id, status.source.group_id)
        self.assertEqual(group.version_kind, "parameter_version")
        self.assertEqual(read_exploration(child).group, group)
        request_count = len(self.requests)
        self.assertEqual(Path(start_exploration(self.source, self._request("one")).directory), child)
        self.assertEqual(len(self.requests), request_count)
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_explicit_grouping_distinguishes_equivalent_rewrites_different_paths_and_duplicates(self) -> None:
        classifications = (
            ("same_implementation", _GLSL + "\n// 等价重写", 0.5, "implementation_revision"),
            ("different_implementation", _GLSL, 0.95, "new_implementation"),
            ("same_implementation", _GLSL, 0.5, "same_version"),
        )
        for index, (relationship, self.glsl, self.uniform, kind) in enumerate(classifications):
            with self.subTest(kind=kind):
                child, candidate = self._complete(str(index))
                decision = ExplorationClassification(relationship=relationship, expected_candidate_id=candidate, reason="比较原实现的构造方式")
                status = read_exploration(child)
                group = classify_exploration(child, decision)
                self.assertEqual(group.version_kind, kind)
                self.assertEqual(group.group_id == status.source.group_id, relationship == "same_implementation")
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_blocked_exploration_preserves_source_and_conflicting_repeat_does_not_spend_budget(self) -> None:
        result = start_exploration(self.source, self._request("bounded", calls=1))
        child = Path(result.directory)
        self.assertEqual((result.phase, result.remaining_model_calls), ("blocked", 0))
        self.assertIsNotNone(read_exploration(child))
        self.assertEqual((child / "exploration-source" / "delivery" / "shader.glsl").read_text(encoding="utf-8"), _GLSL)
        with self.assertRaisesRegex(ValueError, "已绑定"):
            start_exploration(self.source, self._request("bounded", calls=2))
        self.assertEqual(start_exploration(self.source, self._request("bounded", calls=1)), result)
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_human_selects_another_fixed_route_used_in_the_first_generation_request(self) -> None:
        request = ExplorationRequest(request_id="route", relationship="different_implementation", intention="试完整底层多点柔化路线")
        with self.assertRaisesRegex(ValueError, "明确选择一条"):
            start_exploration(self.source, request)
        self.assertFalse(self.requests)
        selection = ExplorationPlan(sketch_id="S1")
        result = start_exploration(self.source, request.model_copy(update={"selection": selection}))
        self.assertEqual(result.phase, "gate_b", result.reason)
        self.assertIsNotNone(result.current_candidate)
        self.assertIsNone(result.current_candidate.alternative_index)
        status = read_exploration(Path(result.directory))
        self.assertEqual(status.source.alternative_index, 0)
        self.assertEqual(status.selection, selection)
        payload = task_payloads(self.requests[0])[0]
        self.assertEqual(payload["planning_scheme"]["selected"]["choices"]["R9"], ["M3"])
        self.assertEqual(payload["approved_revision"]["baseline_glsl"], _GLSL)
        self.assertIn(_image_url(_ORIGINAL_PREVIEW), memory_images(self.requests[0]))
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_unconfirmed_parent_keeps_group_pending_until_its_relationship_is_resolved(self) -> None:
        middle, first = self._complete("middle")
        self.uniform = 0.8
        child, second = self._complete("third-generation", source=middle)
        classification = ExplorationClassification(relationship="same_implementation", expected_candidate_id=second, reason="沿用同一画法")
        self.assertIsNone(read_exploration(child).source.group_id)
        with self.assertRaisesRegex(ValueError, "原探索交付的画法尚未确认"):
            classify_exploration(child, classification)
        self.assertEqual(read_exploration(child).group.relationship, "unconfirmed")
        self.uniform = 0.95
        separate, separate_candidate = self._complete("separate-method", source=middle)
        independent = classify_exploration(
            separate,
            ExplorationClassification(relationship="different_implementation", expected_candidate_id=separate_candidate, reason="切换绘制方式"),
        )
        parent = classify_exploration(middle, classification.model_copy(update={"expected_candidate_id": first}))
        result = classify_exploration(child, classification)
        self.assertEqual(result.group_id, parent.group_id)
        self.assertNotEqual(independent.group_id, parent.group_id)
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_another_viewing_time_alone_keeps_the_same_version(self) -> None:
        self.uniform = 0.5
        started = start_exploration(self.source, self._request("different-time", calls=12))
        child = Path(started.directory)
        choice = GateBDecision(action="reroute", route="evidence_gap", reason="复核另一时刻", time=2.5, expected_revision=started.revision)
        with patch("shader_deep.workflows.numeric_revision.WebGL2Renderer") as renderer:
            renderer.return_value.__enter__.return_value.render.return_value = _preview("orange")
            recaptured = advance_workflow(child, approved(started, choice))
        self.assertEqual(recaptured.current_candidate.time, 2.5)
        completed = advance_workflow(child, approved(recaptured, GateBDecision(action="accept", expected_revision=recaptured.revision)))
        decision = ExplorationClassification(
            relationship="different_implementation", expected_candidate_id=completed.current_candidate.id, reason="试将另一个时刻归为另一种画法"
        )
        with self.assertRaisesRegex(ValueError, "代码与实际参数相同"):
            classify_exploration(child, decision)
        group = classify_exploration(child, decision.model_copy(update={"relationship": "same_implementation", "reason": "仅另采一帧"}))
        self.assertEqual(group.version_kind, "same_version")
        self.assertEqual(group.version_id, read_exploration(child).source.version_id)

    def test_concurrent_duplicate_has_one_model_execution(self) -> None:
        started, release = threading.Event(), threading.Event()
        original = self.response

        def paused(request: dict[str, object]) -> dict[str, object]:
            started.set()
            self.assertTrue(release.wait(5))
            return original(request)

        self.response = paused
        request = self._request("concurrent")
        with ThreadPoolExecutor(max_workers=1) as pool:
            execution = pool.submit(start_exploration, self.source, request)
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(ValueError, "already in progress"):
                    start_exploration(self.source, request)
            finally:
                release.set()
            first = execution.result(timeout=10)
        self.assertEqual(first.phase, "gate_b")
        self.assertEqual(first, start_exploration(self.source, request))
        self.assertEqual(len(_Renderer.calls), 1)
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_interrupted_start_keeps_the_capture_and_does_not_restart_the_model(self) -> None:
        request = self._request("interrupted")
        with patch("shader_deep.workflows.optimization_workflow.exploration._run", side_effect=SystemExit), self.assertRaises(SystemExit):
            start_exploration(self.source, request)
        recovered = start_exploration(self.source, request)
        self.assertEqual(recovered.phase, "blocked")
        self.assertIn("执行中断", recovered.reason)
        self.assertEqual(read_exploration(Path(recovered.directory)).source.candidate_id, "source-delivery")
        self.assertFalse(self.requests)
        self.assertEqual(self._artifacts(self.source), self.original)

    @staticmethod
    def _diagnose_structure(material: PreparedDiagnosis, **_kwargs: object) -> RevisionProposal:
        review = material.review
        items = tuple(
            FindingDiagnosis(issue_id=issue.id, source_ref="F8", route="code_structure", evidence=("后圆轮廓仍有断层",), target="连续轮廓")
            for issue in review.assessment_summary.differences
        )
        return RevisionProposal(items=items, review_sha256=review.content_sha256, model_calls=1)

    def test_opted_in_exploration_revises_under_the_same_budget_then_requires_human_adoption(self) -> None:
        finding = CheckFinding(region="后圆", reference_observation="轮廓连续", rendered_observation="轮廓分段", severity="major", impact="可见断层")
        self.review_findings = [finding, finding.model_copy(update={"severity": "minor", "impact": "仅略见不连续"})]
        request = self._request("both-policies", calls=10).model_copy(update={"strict_adoption": True, "autonomous": True})
        with patch("shader_deep.workflows.optimization_workflow.candidates.run_prepared_diagnosis", side_effect=self._diagnose_structure):
            result = start_exploration(self.source, request)
        self.assertEqual((result.phase, result.round, result.remaining_model_calls), ("gate_b", 2, 3))
        self.assertEqual((result.strict_adoption, result.autonomous, result.autonomy_status), (True, True, "stopped"))
        self.assertIn("仍有可见差异", result.autonomy_reason or "")
        self.assertIsNone(result.delivery_path)
        child = Path(result.directory)
        self.assertEqual(start_exploration(self.source, request), result)
        trace = [json.loads(line) for line in (child / "workflow-trace.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(row["event"] == "autonomy_started" for row in trace), 1)
        self.assertEqual([row["action"] for row in trace if row["event"] == "autonomy_command"], ["revise"])
        self.assertEqual(len(_Renderer.calls), 2)
        with self.assertRaisesRegex(ValueError, "必须填写人工采用理由"):
            advance_workflow(child, approved(result, GateBDecision(action="accept", expected_revision=result.revision)))
        final = advance_workflow(
            child, approved(result, GateBDecision(action="accept", expected_revision=result.revision, reason="接受轻微轮廓差异"))
        )
        self.assertEqual(final.phase, "completed")
        self.assertEqual(self._artifacts(self.source), self.original)

    def test_older_requests_and_captures_default_to_manual_without_inheriting_parent_policies(self) -> None:
        source = self.source_state.model_copy(update={"strict_adoption": True, "autonomous": True})
        save_fixture(source)
        original = self._artifacts(self.source)
        payload = self._request("legacy-policies").model_dump_json(exclude={"strict_adoption", "autonomous"})
        request = ExplorationRequest.model_validate_json(payload)
        result = start_exploration(self.source, request)
        self.assertEqual((result.strict_adoption, result.autonomous, result.autonomy_status), (False, False, None))
        child = Path(result.directory)
        manifest = child / "exploration-source" / "source.json"
        capture = json.loads(manifest.read_bytes())
        capture["request"].pop("strict_adoption")
        capture["request"].pop("autonomous")
        write_snapshot(manifest, capture)
        self.assertEqual(read_exploration(child).request, request)
        self.assertEqual(start_exploration(self.source, request), result)
        self.assertEqual(len(_Renderer.calls), 1)
        self.assertEqual(self._artifacts(self.source), original)

    def test_tampered_parent_delivery_is_rejected_before_model_requests(self) -> None:
        (self.source / "delivery" / "uniforms.json").write_text('{"u_gain": 0.25}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "uniforms.json"):
            start_exploration(self.source, self._request("tampered"))
        self.assertFalse(self.requests)

    def test_new_exploration_checks_the_parent_receipt_before_copying_the_delivery(self) -> None:
        middle, _ = self._complete("middle")
        candidate = read_workflow(middle).current_candidate
        receipt = middle / candidate.run_path / f"receipt-{candidate.selected_receipt_sha256}.json"
        payload = json.loads(receipt.read_bytes())
        payload["generation"]["reference_sha256"] = "0" * 64
        write_snapshot(receipt, payload)
        original = self._artifacts(middle)
        calls = len(self.requests), len(_Renderer.calls)
        with self.assertRaisesRegex(ValueError, "回执与来源封存不一致"):
            start_exploration(middle, self._request("third-generation"))
        self.assertEqual((len(self.requests), len(_Renderer.calls)), calls)
        self.assertEqual(self._artifacts(middle), original)

    def test_legacy_delivery_newline_normalization_keeps_verified_render_parameters(self) -> None:
        self.source = self.source.with_name("run-legacy")
        self._publish_source(_GLSL.replace("\n", "\r\n"))
        delivery = self.source / "delivery"
        (delivery / "shader.glsl").write_text(_GLSL, encoding="utf-8")
        acceptance = json.loads((delivery / "acceptance.json").read_bytes())
        acceptance.pop("render")
        write_snapshot(delivery / "acceptance.json", acceptance)
        original = self._artifacts(self.source)
        result = start_exploration(self.source, self._request("legacy"))
        self.assertEqual(result.phase, "gate_b", result.reason)
        child = Path(result.directory)
        status = read_exploration(child)
        self.assertEqual(status.source.code_sha256, _fingerprint(delivery / "shader.glsl"))
        payload = task_payloads(self.requests[0])[0]["approved_revision"]
        self.assertEqual(payload["baseline_glsl"], _GLSL)
        self.assertEqual(payload["parameterized_render"]["render"]["uniforms"], {"u_gain": 0.5})
        self.assertEqual(self._artifacts(self.source), original)
