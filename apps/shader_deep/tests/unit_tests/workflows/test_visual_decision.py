"""用固定双稿、真实报告包及本地像素测量验证修订取舍, 不请求外部模型."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.review_items import CheckAnswer, CheckFinding
from shader_deep.domain.visual_review import DimensionCriteria, PixelRegion, RequiredRegion, ReviewCoverage
from shader_deep.domain.visual_revision import RevisionPolicy
from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.optimization.objective import remaining_guard_tolerance
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.autonomy import _next_step, autonomy_can_continue
from shader_deep.workflows.optimization_workflow.candidates import _preferred, _rollback_best, read_candidate_review
from shader_deep.workflows.optimization_workflow.history import diagnosis_history
from shader_deep.workflows.optimization_workflow.observe import read_comparison
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options
from shader_deep.workflows.optimization_workflow.stages import _Context
from shader_deep.workflows.optimization_workflow.visual_decision import (
    _effective_evidence,
    _members,
    assess_revision,
    automatic_pause,
    inherited_guards,
    missing_guard_keys,
    verify_pixel_receipt,
)
from tests.unit_tests.fixtures._revision_receipt import sealed_output
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

if TYPE_CHECKING:
    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.domain.visual_review import ReviewRequest
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState
    from shader_deep.workflows.review.session import ReviewSession

_NAMES = ("后圆透射", "前圆填充")
_CANVAS = PixelRegion(left=0, top=0, right=32, bottom=24)
_REGIONS = (_CANVAS, PixelRegion(left=16, top=0, right=32, bottom=12))
_Status = Literal["major", "minor", "match", "unknown"]


def _criteria() -> ReviewRequest:
    task = scene_task()
    checks = DimensionCriteria(id="relations", required_checks=_NAMES, source_refs=("R9", "R9"), member_ids=("E2", "E7"))
    dimensions = tuple(
        checks if row.id == "relations" else DimensionCriteria(id=row.id, excluded_checks=("仅检查两个成员的交叠",)) for row in task.dimensions
    )
    regions = tuple(RequiredRegion(dimension="relations", check=name, region=region) for name, region in zip(_NAMES, _REGIONS, strict=True))
    coverage = ReviewCoverage(reference_window=_CANVAS, rendered_window=_CANVAS, required_regions=regions)
    return task.model_copy(update={"dimensions": dimensions, "coverage": coverage})


def _answer(identity: str, status: _Status) -> CheckAnswer:
    if status == "unknown":
        return CheckAnswer(check_id=identity, rationale="无法确认", unassessed_reason="遮挡后不可见")
    issues = ()
    if status != "match":
        issues = (
            CheckFinding(region="交叠带", reference_observation="颜色连续", rendered_observation="颜色断开", impact="色场断层", severity=status),
        )
    return CheckAnswer(check_id=identity, rationale="按成员固定窗口观察", findings=issues)


class DecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.workflow.doCleanups)
        self.workflow.setUp()
        self.capture_evidence = True
        self.statuses: tuple[_Status, _Status] = ("major", "minor")
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria", return_value=_criteria()))
        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=self._review))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self._generate))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.entry._diagnose", side_effect=lambda _, row: (row, None)))
        self.auto_numeric = self.enterContext(patch("shader_deep.workflows.optimization_workflow.entry._auto_numeric", return_value=None))

    def _review(self, session: ReviewSession, _usage: object) -> None:
        session.model_calls = 1
        if self.capture_evidence:
            session.record_runtime({"model_evidence": session.source.model_evidence})
        answers = tuple(_answer(item.check_id, status) for item, status in zip(session.checks, self.statuses, strict=True))
        session.finish("复核两个成员", answers=tuple(reversed(answers)))

    def _generate(self, path: Path, *, options: GenerationOptions, **kwargs: object) -> GenerationOutcome:
        result = self.workflow.generate(path, options=options)
        policy = kwargs.get("revision_policy")
        if not isinstance(policy, RevisionPolicy):
            return result
        record = result.selected_candidate
        if not record or not record.preview_path or not record.render_record_path:
            self.fail("生成夹具必须提供候选、预览与参数")
        preview = Path(record.preview_path)
        code, sidecar = Path(record.code_path), Path(record.render_record_path)
        params = read_candidate_parameters(sidecar, code, preview)
        with Image.open(preview) as image:
            image.putpixel((1, 1), (30, 50, 70, 225))
            image.save(preview)
        params.save(sidecar, code, preview, time=options.time)
        return sealed_output(result, self.workflow.reference, {**kwargs, "options": options})

    def _revise(self, after: tuple[_Status, _Status], *, mode: str = "enforce", blind: bool = False) -> WorkflowState:
        with patch.dict("os.environ", {"SHADER_DEEP_VISUAL_REVISION": mode, "SHADER_DEEP_BLIND_REVIEW": "1" if blind else "0"}):
            initial = self.workflow.generate_one()
        self.statuses = after
        self.auto_numeric.reset_mock()
        root = Path(initial.directory)
        revised = advance_workflow(root, approved(initial, GateBDecision(action="reroute", reason="修复后圆", route="code_structure")))
        self.assertEqual(revised, read_workflow(root))
        self.assertEqual(len(revised.candidates), 2, revised.reason)
        return revised

    def test_fresh_major_in_unchanged_member_is_disputed_even_with_lower_error(self) -> None:
        state = self._revise(("match", "major"))
        before, after = state.candidates
        self.assertEqual(len(before.major_issues), len(after.major_issues))
        self.assertNotEqual(before.major_issues, after.major_issues)
        decision = after.visual_decision or {}
        self.assertEqual(decision["improved"], list(before.major_issues))
        self.assertEqual(decision["regressions"], [])
        self.assertEqual(decision["disputes"], list(after.major_issues))
        self.assertEqual(decision["members"][after.major_issues[0]]["changed_pixels"], 0)
        self.assertEqual(decision["recommendation"], "abstain")
        self.assertEqual(state.best_candidate, before)
        self.assertIsNone(_rollback_best(state))
        self.assertEqual(automatic_pause(state, after), decision["reason"])
        self.assertIsInstance(_next_step(state), str)
        self.assertFalse(autonomy_can_continue(state.model_copy(update={"autonomous": True})))
        self.auto_numeric.assert_not_called()
        left = before.model_copy(update={"objective_run": "pair", "objective_error": 0.8})
        right = after.model_copy(update={"objective_run": "pair", "objective_error": 0.1})
        self.assertEqual(_preferred((left, right), None, mode="observe"), right)
        self.assertEqual(_preferred((left, right), None, mode="enforce"), left)
        self.assertIsNone(_preferred((right,), right.id, mode="enforce"))

    def test_observe_records_dissent_and_keeps_old_actions(self) -> None:
        state = self._revise(("match", "major"), mode="observe")
        row = state.candidates[-1]
        self.assertIsNone(row.visual_decision)
        comparison = read_comparison(state, state.candidates[0], row)
        self.assertTrue(comparison["disagreement"])
        self.assertNotIn("visual_decision", json.dumps(diagnosis_history(state)))
        self.assertIsNone(automatic_pause(state, row))
        self.assertEqual(_rollback_best(state), state.best_candidate)
        self.auto_numeric.assert_not_called()
        records = [json.loads(line) for line in (Path(state.directory) / "workflow-trace.jsonl").read_text().splitlines()]
        self.assertFalse(any(item["event"] == "visual_decision" for item in records))

    def test_positive_evidence_promotes_candidate_but_respects_legal_manual_choice(self) -> None:
        state = self._revise(("match", "minor"))
        before, after = state.candidates
        self.assertEqual((after.visual_decision or {})["recommendation"], "candidate")
        self.assertEqual(state.best_candidate, after)
        self.assertIsNone(automatic_pause(state, after))
        self.assertEqual(_preferred(state.candidates, before.id, mode="enforce"), before)
        replaced = after.model_copy(update={"review_sha256": "0" * 64})
        self.assertIsNotNone(automatic_pause(state, replaced))
        self.assertEqual(_preferred((before, replaced), None, mode="enforce"), before)
        changed = before.model_copy(update={"review_sha256": "1" * 64})
        self.assertEqual(_preferred((changed, after), None, mode="enforce"), changed)
        self.assertIsNotNone(automatic_pause(state.model_copy(update={"candidates": (changed, after)}), after))

    def test_receipt_identity_and_underlying_images_must_both_match(self) -> None:
        state = self._revise(("match", "minor"))
        before, after = state.candidates
        record = json.loads((Path(state.directory) / after.run_path / "run.json").read_bytes())["revision_evidence"][after.native_id]
        self.assertIsNotNone(verify_pixel_receipt(state, before, after, record))
        for field in ("baseline_id", "candidate_id", "code_sha256", "preview_sha256", "render_record_sha256", "digests"):
            with self.subTest(field=field):
                alternative = {**record, field: {**record["digests"], "reference": "0" * 64} if field == "digests" else "wrong"}
                self.assertIsNone(verify_pixel_receipt(state, before, after, alternative))

    def test_no_comparison_call_when_both_versions_have_unresolved_major_issues(self) -> None:
        self.statuses = ("major", "major")
        with patch("shader_deep.workflows.optimization_workflow.candidates.compare_disputes") as compare:
            state = self._revise(("major", "match"), blind=True)
        decision = state.candidates[-1].visual_decision or {}
        self.assertTrue(decision["disputes"])
        self.assertEqual(decision["recommendation"], "abstain")
        compare.assert_not_called()

    def test_missing_or_unassessed_evidence_stops_automatic_promotion(self) -> None:
        state = self._revise(("match", "unknown"))
        decision = state.candidates[-1].visual_decision or {}
        self.assertEqual(decision["recommendation"], "abstain")
        self.assertEqual(decision["unknown"], list(state.candidates[-1].remaining_issues))
        self.assertIsNotNone(automatic_pause(state, state.candidates[-1]))

    def test_unrecorded_model_inputs_are_unknown(self) -> None:
        self.capture_evidence = False
        state = self._revise(("match", "match"))
        decision = state.candidates[-1].visual_decision or {}
        self.assertEqual(decision["unknown"], sorted(state.candidates[-1].matched_checks))
        self.assertEqual(decision["recommendation"], "abstain")

    def test_unchanged_member_cannot_receive_credit_even_after_blind_vote(self) -> None:
        self.statuses = ("major", "minor")

        def vote(_context: object, _before: object, _after: object, disputes: dict[str, str], **_kwargs: object) -> dict[str, object]:
            return {"status": "completed", "items": {key: {"choice": "candidate"} for key in disputes}}

        with patch("shader_deep.workflows.optimization_workflow.candidates.compare_disputes", side_effect=vote) as compare:
            state = self._revise(("match", "match"), blind=True)
        compare.assert_called_once()
        before, after = state.candidates
        (green,) = before.major_issues
        (blue,) = set(after.matched_checks) - {green}
        decision = after.visual_decision or {}
        self.assertEqual(decision["improved"], [green])
        self.assertEqual(decision["disputes"], [blue])
        members = decision["members"]
        if not isinstance(members, dict) or not isinstance(member := members[blue], dict):
            self.fail("缺少逐成员变化记录")
        self.assertEqual(member["changed_pixels"], 0)
        self.assertEqual(member["related_windows"], {green: 1})
        self.assertEqual(member["evidence"], "changed")
        self.assertEqual(decision["recommendation"], "abstain")

    def test_changed_views_are_not_mislabeled_as_conflicting_identical_inputs(self) -> None:
        state = self._revise(("match", "minor"))
        old, new = (read_candidate_review(state, candidate) for candidate in state.candidates)
        key = state.candidates[0].major_issues[0]
        self.assertEqual(_effective_evidence(old, old), "same")
        self.assertEqual(_effective_evidence(old, new), "changed")
        self.assertEqual(_members(old, new, {key: 1}, evidence="same")[key].change, "disputed")
        self.assertEqual(_members(old, new, {key: 1}, evidence="views_changed")[key].change, "disputed")

    def test_equal_vote_clears_only_current_regression_and_preserves_soft_source(self) -> None:
        self.statuses = ("major", "match")

        def equal(_ctx: object, _old: object, _new: object, disputes: dict[str, str], **_kw: object) -> dict[str, object]:
            return {"status": "completed", "items": {key: {"choice": "equal"} for key in disputes}}

        with patch("shader_deep.workflows.optimization_workflow.candidates.compare_disputes", side_effect=equal) as compare:
            state = self._revise(("match", "minor"), blind=True)
        compare.assert_called_once()
        old, new = state.candidates
        key = old.matched_checks[0]
        self.assertEqual(new.visual_decision["recommendation"], "candidate")
        self.assertEqual(new.visual_decision["legacy_regressions"], [key])
        self.assertEqual(new.visual_decision["members"][key]["after"], "minor")
        self.assertEqual(new.visual_decision["members"][key]["outside_window_changes"], 1)
        self.assertEqual(new.regressions, ())
        self.assertNotIn(key, new.matched_checks)
        self.assertEqual(state.best_candidate, new)
        self.assertIsNone(automatic_pause(state, new))
        report = read_candidate_review(state, new)
        self.assertEqual(new.inherited_soft_sources[key], (old.id,))
        self.assertIn(_REGIONS[1], [g.region for g in inherited_guards(_Context(state), new, report, set())])
        self.assertNotIn(_REGIONS[1], [g.region for g in inherited_guards(_Context(state), new, report, {key})])
        missing = state.model_copy(update={"candidates": (new,)})
        self.assertEqual(missing_guard_keys(_Context(missing), new, report, set()), (key,))
        other = old.model_copy(update={"id": "older", "review_sha256": "1" * 64})
        result = assess_revision(
            _Context(state.model_copy(update={"candidates": (other, old, new)})),
            old,
            new,
            (read_candidate_review(state, old), report),
            preferred_id=other.id,
            legacy_preferred_id=None,
            blind={"status": "completed", "items": {key: {"choice": "equal"}}},
        )
        self.assertEqual(result.visual_decision["history_regressions"], [key])
        self.assertEqual(result.regressions, (key,))
        self.assertEqual(result.visual_decision["recommendation"], "abstain")

    def test_same_check_different_findings_cannot_be_aligned_by_ordinal_or_severity(self) -> None:
        state = self._revise(("match", "minor"))
        old, new = (read_candidate_review(state, item) for item in state.candidates)
        issue = new.report.submission.issues[0]
        key = next(key for key, val in new.member_assessments.items() if val.issue_ids)
        for severity in ("major", "minor"):
            alternative = issue.model_copy(update={"rendered_observation": "板边弯曲", "severity": severity})
            submission = new.report.submission.model_copy(update={"issues": (alternative,)})
            altered = replace(new, report=new.report.model_copy(update={"submission": submission}))
            member = _members(old, altered, {}, evidence="changed")[key]
            self.assertEqual(member.issue_alignment, "unresolved")
            self.assertEqual(member.change, "unknown")

    def test_observe_disabled_or_publication_error_never_spends_action_budget(self) -> None:
        def run(enabled: str) -> WorkflowState:
            self.statuses = ("major", "match")
            with patch.dict("os.environ", {"SHADER_DEEP_OBSERVE_COMPARISON": enabled}):
                return self._revise(("match", "minor"), mode="observe", blind=True)

        with patch("shader_deep.workflows.optimization_workflow.candidates.compare_disputes") as compare:
            observed = run("1")
            control = run("0")
            with patch("shader_deep.workflows.optimization_workflow.candidates.publish_comparison", side_effect=TimeoutError):
                failed = run("1")
        compare.assert_not_called()
        self.assertTrue(workflow_gate_options(observed)["revision_pair"]["observer_revealed"])
        fields = {"revision", "remaining_model_calls", "remaining_output_tokens", "inflight", "pending_stage", "request_attempts", "revision_status"}
        for trial in (control, failed):
            self.assertIsNone(read_comparison(trial, *trial.candidates))
            self.assertEqual(observed.model_dump(include=fields), trial.model_dump(include=fields))
            self.assertEqual(workflow_gate_options(observed)["allowed_actions"], workflow_gate_options(trial)["allowed_actions"])
            self.assertNotIn("visual_decision", json.dumps(diagnosis_history(trial)))
        archive = next((Path(observed.directory) / "observe").glob("*/comparison.json"))
        data = json.loads(archive.read_bytes())
        data["decision"]["recommendation"] = "candidate"
        archive.write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(read_comparison(observed, *observed.candidates))
        self.assertEqual(read_workflow(Path(observed.directory)), observed)

    def test_incomplete_target_can_be_reviewed_but_cannot_automatically_win(self) -> None:
        self.statuses = ("minor", "major")
        with patch("shader_deep.workflows.optimization_workflow.candidates.compare_disputes") as compare:
            state = self._revise(("minor", "match"), blind=True)
        compare.assert_not_called()
        before, after = state.candidates
        self.assertEqual(after.visual_decision["effect"], "unverified_target")
        self.assertEqual(after.visual_decision["recommendation"], "abstain")
        self.assertIsNotNone(after.review_sha256)
        self.assertEqual(state.best_candidate, before)

    def test_prior_drift_consumes_soft_tolerance_before_next_search(self) -> None:
        def pixels(value: int) -> bytes:
            with BytesIO() as buffer, Image.new("RGB", (32, 24), (value, 0, 0)) as image:
                image.save(buffer, format="PNG")
                return buffer.getvalue()

        start = pixels(40)
        tolerance = remaining_guard_tolerance(start, pixels(44), _CANVAS, 0.02)
        self.assertAlmostEqual(tolerance, 0.02 - 4 / 255)
        self.assertLess(tolerance, 4 / 255)
        self.assertLess(remaining_guard_tolerance(start, pixels(48), _CANVAS, 0.02), 0)

    def test_preexisting_observer_suggestion_is_absent_even_from_best_and_attempt_projection(self) -> None:
        state = self._revise(("match", "minor"), mode="observe")
        row = {"id": "C", "visual_decision": {"recommendation": "abstain"}, "unregistered_payload": "hidden"}
        data = {"candidates": [row], "best_candidate": "C", "attempts": [{"route": "code_structure", "visual_decision": row}]}
        with patch("shader_deep.workflows.optimization_workflow.history.read_history", return_value=data):
            history = diagnosis_history(state)
        self.assertEqual(history, [{"id": "C"}, {"revision_attempts": [{"route": "code_structure"}]}, {"best_candidate": {"id": "C"}}])
