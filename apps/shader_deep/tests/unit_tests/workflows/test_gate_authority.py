"""以真实门禁、离线生成和两份正式报告检查 A02 授权边界."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

from langsmith import tracing_context

from shader_deep.cli.workflow import main
from shader_deep.studio import _StudioInput, graph
from shader_deep.web.jobs import ArchivedProcess, Job, Jobs, Submission, _check_job_decision
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow,
    parse_workflow_decision,
    read_workflow,
    run_autonomy,
    start_workflow,
    submit_workflow_decision,
    workflow_decision_receipt,
)
from shader_deep.workflows.optimization_workflow.query import preview_protection, workflow_gate_options
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture, test_workflow_autonomy as automatic
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.workflows.optimization_workflow import WorkflowCandidate, WorkflowState


class GateAuthorityTests(TestCase):
    def setUp(self) -> None:
        self.runner = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.runner.doCleanups)
        self.runner.setUp()
        self.view = self.runner.generate_one()
        self.root = Path(self.view.directory)
        self.approval = {
            "action": "accept",
            "run_id": self.root.name,
            "expected_revision": self.view.revision,
            "candidate_id": self._candidate(self.view).id,
        }

    def _candidate(self, view: WorkflowState) -> WorkflowCandidate:
        if view.current_candidate is None:
            self.fail("门禁缺少已评候选")
        return view.current_candidate

    def _cli(self, command: str, payload: Mapping[str, object], code: int) -> str:
        decision = self.root.parent / "decision.json"
        decision.write_text(json.dumps(payload), encoding="utf-8")
        captured = io.StringIO()
        with patch("sys.argv", ["workflow", command, str(self.root), str(decision)]), redirect_stdout(captured), redirect_stderr(captured):
            self.assertEqual(main(), code, captured.getvalue())
        return captured.getvalue()

    def test_old_file_can_be_previewed_but_never_promoted(self) -> None:
        old = {"action": "accept", "reason": "已查看"}
        response = json.loads(self._cli("preview-decision", old, 0))
        self.assertTrue(response["preview_only"])
        self.assertEqual(response["submitted"], old)
        self.assertIn("expected_revision", self._cli("advance", old, 2))
        self.assertEqual(self.view, read_workflow(self.root))
        self.assertFalse((self.root / "delivery").exists())

    def test_each_entry_requires_the_original_view(self) -> None:
        # Studio 只通过运行名找到目录, 决定内部必须再次绑定目标.
        with patch("shader_deep.studio._run_dir", return_value=self.root), tracing_context(enabled=False):
            for omit in ("run_id", "candidate_id", "expected_revision"):
                payload = {k: v for k, v in self.approval.items() if k != omit}
                with self.subTest(omit=omit):
                    self.assertIn(omit, self._cli("advance", payload, 2))
                    with self.assertRaisesRegex(ValueError, omit):
                        _check_job_decision(self.root, self.view, json.dumps(payload).encode(), interrupted=False)
                    with self.assertRaisesRegex(ValueError, omit):
                        self._studio(payload)
                    for submit in (advance_workflow, submit_workflow_decision):
                        with self.assertRaisesRegex(ValueError, omit):
                            submit(self.root, GateBDecision.model_validate(payload))
                    self.assertEqual(self.view, read_workflow(self.root))
        self.assertFalse((self.root / "delivery").exists())

    def test_two_eligible_candidates_do_not_make_an_old_approval_portable(self) -> None:
        current = self.runner._revise(self.view)
        acceptances = workflow_gate_options(current)["acceptances"]
        if not isinstance(acceptances, list):
            self.fail("门禁未列出可接受候选")
        ids = {item["candidate_id"] for item in acceptances if isinstance(item, dict)}
        self.assertEqual(len(ids), len(acceptances))
        self.assertEqual(ids, {self._candidate(current).id, self._candidate(self.view).id})
        for changes in (
            {},
            {"run_id": "run-other", "expected_revision": current.revision},
            {"candidate_id": "other", "expected_revision": current.revision},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                advance_workflow(self.root, GateBDecision.model_validate({**self.approval, **changes}))
        self.assertEqual(read_workflow(self.root), current)
        new_approval = {**self.approval, "expected_revision": current.revision}
        completed = advance_workflow(self.root, parse_workflow_decision(current, new_approval))
        record = json.loads((self.root / "delivery" / "acceptance.json").read_bytes())
        self.assertEqual(record["candidate_id"], self._candidate(self.view).id)
        # 原确认在交付后仍可解析, 不应因门禁切换而重复写入.
        raw = (self.root / "workflow.json").read_bytes()
        self.assertEqual(json.loads(self._cli("advance", new_approval, 0))["revision"], completed.revision)
        self.assertIn("state changed", self._cli("advance", {**new_approval, "reason": "另一个理由"}, 2))
        self.assertEqual((self.root / "workflow.json").read_bytes(), raw)
        authorization = completed.gate_authorizations[-1]
        self.assertEqual((authorization.actor, authorization.candidate_id), ("human", record["candidate_id"]))

    def test_duplicate_fields_and_unvalidated_python_copy_do_not_change_the_approved_payload(self) -> None:
        ambiguous = json.dumps(self.approval)[:-1] + ', "candidate_id":"other"}'
        with self.assertRaisesRegex(ValueError, "重复 JSON"):
            parse_workflow_decision(self.view, ambiguous)
        changed = GateBDecision.model_validate(self.approval).model_copy(update={"time": 7.0})
        with self.assertRaisesRegex(ValueError, "修订条件"):
            advance_workflow(self.root, changed)
        self.assertEqual(read_workflow(self.root), self.view)

    def test_default_rollback_rechecks_original_recommendation(self) -> None:
        current = self.runner._revise(self.view)
        expected = workflow_gate_options(current)["default_rollback_candidate_id"]
        other = next(row.id for row in current.candidates if row.id != expected)
        rollback = GateBDecision(action="rollback", expected_revision=current.revision, run_id=self.root.name)
        for identity in (None, other):
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, "expected_best_candidate_id"):
                advance_workflow(self.root, rollback.model_copy(update={"expected_best_candidate_id": identity}))
        self.assertEqual(read_workflow(self.root), current)
        chosen = advance_workflow(self.root, rollback.model_copy(update={"expected_best_candidate_id": expected}))
        self.assertEqual(self._candidate(chosen).id, expected)

    def test_missing_or_mismatched_lock_identity_never_starts_a_revision(self) -> None:
        panel = workflow_gate_options(self.view)
        change = {
            **self.approval,
            "action": "reroute",
            "route": "code_structure",
            "reason": "核对左边",
            "expected_lock_digest": panel["lock_digest"],
            "expected_scope_digest": panel["scope_digest"],
            "revision_request": {"replace_locks": True},
        }
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate:
            for key in ("expected_lock_digest", "expected_scope_digest"):
                for wrong in (None, "0" * 64):
                    payload = {**change, key: wrong}
                    with self.subTest(key=key, wrong=wrong):
                        with self.assertRaisesRegex(ValueError, "改锁"):
                            parse_workflow_decision(self.view, payload)
                        with self.assertRaisesRegex(ValueError, "改锁"):
                            advance_workflow(self.root, GateBDecision.model_validate(payload))
            generate.assert_not_called()
        self.assertEqual(read_workflow(self.root), self.view)

    def test_concurrent_unlock_and_resubmission_only_execute_the_approved_operation(self) -> None:
        panel = workflow_gate_options(self.view)
        payload = {
            **self.approval,
            "action": "reroute",
            "route": "code_structure",
            "reason": "保留左上角",
            "expected_lock_digest": panel["lock_digest"],
            "expected_scope_digest": panel["scope_digest"],
            "revision_request": {"hard_locks": [{"region": {"left": 0, "top": 0, "right": 1, "bottom": 1}, "tolerance": 0.02}]},
        }
        approval = GateBDecision.model_validate(payload)
        competing = GateBDecision.model_validate({**payload, "revision_request": {"replace_locks": True}, "reason": "不要锁"})

        def overlap(plan: Path, *, options: GenerationOptions, **kwargs: object) -> GenerationOutcome:
            with self.assertRaisesRegex(ValueError, "transition is already in progress"):
                advance_workflow(self.root, competing)
            return self.runner.generate(plan, options=options, **kwargs)

        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=overlap) as generation:
            saved = advance_workflow(self.root, approval)
            self.assertEqual(advance_workflow(self.root, approval), saved)
            with self.assertRaisesRegex(ValueError, "state changed"):
                advance_workflow(self.root, competing)
            generation.assert_called_once()
        self.assertEqual(len(saved.protection_history), 1)
        self.assertEqual(saved.protection_history[-1].locks[0].candidate_id, self._candidate(self.view).id)
        self.assertEqual(read_workflow(self.root), saved)

    def test_protection_preview_uses_edited_criteria_and_is_read_only(self) -> None:
        panel = workflow_gate_options(self.view)
        approved_lock = GateBDecision.model_validate(
            {
                **self.approval,
                "action": "reroute",
                "route": "code_structure",
                "reason": "保留左上角",
                "expected_lock_digest": panel["lock_digest"],
                "expected_scope_digest": panel["scope_digest"],
                "revision_request": {"hard_locks": [{"region": {"left": 0, "top": 0, "right": 1, "bottom": 1}, "tolerance": 0.02}]},
            }
        )
        locked = advance_workflow(self.root, approved_lock)
        view = advance_workflow(self.root, approved(locked, GateBDecision(action="reroute", route="planning_limit", reason="复核规划")))
        before = {path.name: path.read_bytes() for path in self.root.glob("*.json*")}
        choice = approved(view, GateADecision(action="generate_scene", sketch_id="S1", criteria=scene_task(source="E2"), reason="更改标准, 保持原锁"))
        preview = preview_protection(view, choice.model_dump_json(exclude_unset=True).encode())
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.root.glob("*.json*")})
        scopes = workflow_gate_options(view)["protection_targets"]
        edited = preview["target_scope_digests"]
        if not isinstance(scopes, list) or not isinstance(scopes[0], dict) or not isinstance(edited, list):
            self.fail("缺少原范围或变更后的范围")
        original = scopes[0]["scope_digest"]
        self.assertNotEqual(preview["target_scope_digests"], [original])
        transfer = {
            "mode": "inherit",
            "actor": "human",
            "source_scope_digest": preview["scope_digest"],
            "expected_lock_digest": preview["lock_digest"],
            "target_scope_digests": [original],
        }
        request = choice.model_dump(exclude_unset=True)
        with self.assertRaisesRegex(ValueError, "确认硬保护"):
            advance_workflow(self.root, GateADecision.model_validate({**request, "protection_transfer": transfer}))
        self.assertEqual(read_workflow(self.root), view)
        self.assertEqual(
            {name: content for name, content in before.items() if name != "workflow-trace.jsonl"},
            {path.name: path.read_bytes() for path in self.root.glob("*.json")},
        )
        transfer["target_scope_digests"] = preview["target_scope_digests"]
        result = advance_workflow(self.root, GateADecision.model_validate({**request, "protection_transfer": transfer}))
        self.assertEqual(result.protection_history[-1].scope_digest, edited[0])

    def _gate_a(self) -> WorkflowState:
        view = start_workflow(self.runner.reference, fixture._REQUEST, output_dir=self.runner.root / "web" / "output")
        self.root = Path(view.directory)
        return view

    def _studio(self, payload: Mapping[str, object]) -> dict[str, object]:
        with patch("shader_deep.studio._run_dir", return_value=self.root), tracing_context(enabled=False):
            request = _StudioInput.model_validate({"operation": {"action": "advance", "run_id": self.root.name, "decision": payload}})
            return graph.invoke(request)

    def test_gate_a_never_fills_in_the_original_view_for_any_write(self) -> None:
        view = self._gate_a()
        choices = (
            {"action": "generate_scene", "sketch_id": "S1"},
            {"action": "run_probe", "sketch_id": "S1", "probe_id": 0, "target_region": {"left": 0, "top": 0, "right": 1, "bottom": 1}},
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}},
            {"action": "replan"},
            {"action": "revise_observation"},
            {"action": "retry_observation"},
            {"action": "retry_criteria", "reason": "补充核对"},
            {"action": "archive"},
        )
        before = (self.root / "workflow-trace.jsonl").read_bytes()
        for choice in choices:
            for key, value, missing in (("run_id", self.root.name, "expected_revision"), ("expected_revision", view.revision, "run_id")):
                payload = {**choice, key: value}
                with self.subTest(action=choice["action"], missing=missing):
                    with self.assertRaisesRegex(ValueError, missing):
                        parse_workflow_decision(view, payload, require_revision=False)
                    with self.assertRaisesRegex(ValueError, missing):
                        advance_workflow(self.root, GateADecision.model_validate(payload))
                    with self.assertRaisesRegex(ValueError, missing):
                        _check_job_decision(self.root, view, json.dumps(payload).encode(), interrupted=False)
                    with self.assertRaisesRegex(ValueError, missing):
                        self._studio(payload)
        self.assertEqual(read_workflow(self.root), view)
        self.assertEqual((self.root / "workflow-trace.jsonl").read_bytes(), before)

    def test_repeat_replan_file_spends_once_and_never_claims_another_pending_stage(self) -> None:
        view = self._gate_a()
        old = {"action": "replan"}
        payload = {**old, "run_id": self.root.name, "expected_revision": view.revision}
        with patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=self.runner.plan) as plan:
            for _ in range(2):
                self.assertIn("expected_revision", self._cli("advance", old, 2))
            plan.assert_not_called()
            first = json.loads(self._cli("advance", payload, 0))
            for _ in range(2):
                self.assertEqual(json.loads(self._cli("advance", payload, 0)), first)
            plan.assert_called_once()
        after = read_workflow(self.root)
        self.assertEqual(after.round, view.round + 1)
        self.assertEqual(after.remaining_model_calls, view.remaining_model_calls - 1)
        self.assertEqual(first["decision_receipt"]["result"]["planning_path"], after.planning_path)
        self.assertEqual(first["decision_receipt"]["result"]["revision"], after.revision)
        selected = approved(after, GateADecision(action="generate_scene", sketch_id="S1"))
        pending = submit_workflow_decision(self.root, selected)
        self.assertEqual(pending.pending_stage, "generate_shader")
        pending_receipt = workflow_decision_receipt(pending, selected)
        if pending_receipt is None:
            self.fail("首个节点尚未登记决定")
        self.assertIsNone(pending_receipt.result)
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate:
            self.assertEqual(self._studio(payload)["decision_receipt"], first["decision_receipt"])
            self.assertEqual(advance_workflow(self.root, GateADecision.model_validate(payload)), pending)
            generate.assert_not_called()
        self.assertEqual(read_workflow(self.root), pending)

    def test_stale_archive_rejected_but_its_own_completed_replay_is_read_only(self) -> None:
        stale = approved(self.view, GateBDecision(action="archive"))
        current = self.runner._revise(self.view)
        self.assertIn("expected_revision", self._cli("advance", {"action": "archive"}, 2))
        self.assertIn("state changed", self._cli("advance", stale.model_dump(exclude_unset=True), 2))
        with self.assertRaisesRegex(ValueError, "state changed"):
            submit_workflow_decision(self.root, stale)
        self.assertEqual(read_workflow(self.root), current)
        archive = approved(current, GateBDecision(action="archive"))
        saved = advance_workflow(self.root, archive)
        self.assertEqual(saved.phase, "blocked")
        result = json.loads(self._cli("advance", archive.model_dump(exclude_unset=True), 1))
        self.assertEqual(result["decision_receipt"]["result"]["revision"], saved.revision)
        self.assertEqual(read_workflow(self.root), saved)

    def test_two_later_revisions_cannot_replace_the_original_receipt_on_any_entry(self) -> None:
        waiting = self._gate_a()
        scene = approved(waiting, GateADecision(action="generate_scene", sketch_id="S1"))
        studio = self._studio(scene.model_dump(exclude_unset=True))
        ready = read_workflow(self.root)
        scene_receipt = workflow_decision_receipt(ready, scene)
        if scene_receipt is None or scene_receipt.result is None:
            self.fail("分步决定在最后一个节点未结算")
        self.assertEqual(studio["decision_receipt"], scene_receipt.model_dump(mode="json"))
        self.assertEqual(scene_receipt.result.candidate_id, self._candidate(ready).id)
        first = approved(ready, GateBDecision(action="reroute", route="code_structure", reason="保留轮廓"))
        revised = advance_workflow(self.root, first)
        current = self.runner._revise(revised)
        self.assertNotEqual(self._candidate(current).id, self._candidate(revised).id)
        before = (self.root / "workflow.json").read_bytes()
        receipt = workflow_decision_receipt(current, first)
        if receipt is None or receipt.result is None:
            self.fail("找不到原修订的完整结果")
        self.assertEqual(receipt.result.revision, revised.revision)
        self.assertEqual(receipt.result.candidate_id, self._candidate(revised).id)
        self.assertEqual(receipt.result.review_sha256, self._candidate(revised).review_sha256)
        self.assertEqual(receipt.result.remaining_model_calls, revised.remaining_model_calls)
        payload = first.model_dump(exclude_unset=True)
        job_root = self.root.parent.parent
        jobs = Jobs(job_root.parent)
        jobs.items["offline"] = Job("offline", job_root, Submission(mode="workflow", prompt=fixture._REQUEST), ArchivedProcess(0))
        with (
            patch("shader_deep.web.jobs._launch") as launch,
            patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate,
        ):
            self.assertEqual(advance_workflow(self.root, first), current)
            cli = json.loads(self._cli("advance", payload, 0))
            studio = self._studio(payload)
            web = jobs.advance("offline", json.dumps(payload).encode())
            launch.assert_not_called()
            generate.assert_not_called()
        state = studio["workflow"]
        if web is None or not isinstance(state, dict):
            self.fail("重放未返回当前状态和原回执")
        for response in (cli, studio, web):
            self.assertEqual(response["decision_receipt"], receipt.model_dump(mode="json"))
        self.assertEqual((cli["revision"], state["revision"], web["revision"]), (current.revision,) * 3)
        self.assertEqual((self.root / "workflow.json").read_bytes(), before)

    def test_retry_criteria_command_registers_its_own_idempotent_authority(self) -> None:
        view = self._gate_a()
        command = [
            "workflow",
            "retry-criteria",
            str(self.root),
            "--run-id",
            self.root.name,
            "--expected-revision",
            str(view.revision),
            "--reason",
            "核对前圆",
        ]
        with patch("shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria", return_value=scene_task()) as draft:
            for _ in range(2):
                output = io.StringIO()
                with patch("sys.argv", command), redirect_stdout(output):
                    self.assertEqual(main(), 0)
                receipt = json.loads(output.getvalue())["decision_receipt"]
                self.assertEqual((receipt["action"], receipt["actor"]), ("retry_criteria", "human"))
                self.assertEqual(receipt["result"]["criteria_path"], read_workflow(self.root).criteria_path)
            draft.assert_called_once()
        completed = read_workflow(self.root)
        self.assertEqual(completed.remaining_model_calls, view.remaining_model_calls - 1)
        trace = (json.loads(line) for line in (self.root / "workflow-trace.jsonl").read_text().splitlines())
        recorded = next(row for row in trace if row["event"] == "gate_submitted")
        self.assertEqual(recorded["actor"], "human")
        self.assertEqual(advance_workflow(self.root, parse_workflow_decision(completed, recorded["decision"])), completed)

    def test_human_cannot_replay_an_autonomous_gate_as_a_personal_decision(self) -> None:
        harness = automatic.AutonomousWorkflowTests()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        harness._unique_plan()
        result = start_workflow(harness.workflow.reference, fixture._REQUEST, output_dir=harness.run_root, autonomous=True, model=harness.model)
        run = Path(result.directory)
        trace = (json.loads(line) for line in (run / "workflow-trace.jsonl").read_text().splitlines())
        command = GateADecision.model_validate(next(row["decision"] for row in trace if row["event"] == "gate_submitted"))
        receipt = workflow_decision_receipt(result, command, automatic=True)
        if receipt is None or receipt.result is None:
            self.fail("自主决定未登记原回执")
        self.assertEqual((receipt.actor, receipt.result.candidate_id), ("autonomy", self._candidate(result).id))
        self.assertIsNone(workflow_decision_receipt(result, command))
        with self.assertRaisesRegex(ValueError, "state changed"):
            advance_workflow(run, command)
        with self.assertRaisesRegex(ValueError, "expected_revision"):
            run_autonomy(run, model=harness.model)
        self.assertEqual(read_workflow(run), result)

    def test_serialized_gate_b_archive_replays_across_terminal_phase_without_mixing_schemas(self) -> None:
        for submit in (advance_workflow, submit_workflow_decision):
            with self.subTest(submit=submit.__name__):
                view = self.runner.generate_one()
                root = Path(view.directory)
                archive = approved(view, GateBDecision(action="archive", reason="另行探索"))
                source = archive.model_dump_json(exclude_none=True)
                saved = submit(root, parse_workflow_decision(view, source))
                self.assertEqual(saved.phase, "blocked")
                before = (root / "workflow.json").read_bytes()
                replay = parse_workflow_decision(read_workflow(root), source)
                self.assertEqual(submit(root, replay), saved)
                self.assertEqual(workflow_decision_receipt(saved, replay), saved.gate_authorizations[-1])
                for changed in ({"probes": []}, {"disputed_ids": ["F8"]}, {"reason": "改为其他操作"}):
                    with self.assertRaises(ValueError):
                        parse_workflow_decision(saved, {**json.loads(source), **changed})
                with self.assertRaisesRegex(ValueError, "重复 JSON"):
                    parse_workflow_decision(saved, source[:-1] + ', "action":"archive"}')
                self.assertEqual((root / "workflow.json").read_bytes(), before)

    def test_interruption_before_request_reservation_requires_original_revision_recovery(self) -> None:
        for submit in (advance_workflow, submit_workflow_decision):
            with self.subTest(submit=submit.__name__):
                view = self.runner.generate_one()
                root = Path(view.directory)
                decision = approved(view, GateBDecision(action="reroute", route="code_structure", reason="复核初稿"))
                with (
                    patch("shader_deep.workflows.optimization_workflow.stages._Context.invoke", side_effect=KeyboardInterrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    submit(root, decision)
                interrupted = read_workflow(root)
                self.assertEqual((interrupted.revision_status, interrupted.inflight, interrupted.pending_stage), ("generating", None, None))
                self.assertEqual(interrupted.round, view.round + 1)
                self.assertEqual(interrupted.remaining_model_calls, view.remaining_model_calls)
                self.assertEqual(workflow_gate_options(interrupted)["allowed_actions"], ["archive"])
                for action in ("accept", "revise", "rollback"):
                    other = approved(interrupted, GateBDecision.model_validate({"action": action, "candidate_id": self._candidate(view).id}))
                    with self.assertRaisesRegex(ValueError, "尚未结算"):
                        parse_workflow_decision(interrupted, other.model_dump(exclude_unset=True))
                    with self.assertRaisesRegex(ValueError, "尚未结算"):
                        submit(root, other)
                self.assertFalse((root / "delivery").exists())
                self.assertEqual(read_workflow(root), interrupted)
                with patch("shader_deep.workflows.optimization_workflow.stages._Context.invoke") as invoke:
                    recovered = submit(root, decision)
                    self.assertEqual(submit(root, decision), recovered)
                    invoke.assert_not_called()
                self.assertEqual(recovered.current_candidate, view.current_candidate)
                self.assertEqual(recovered.revision_status, "failed")
                self.assertEqual((recovered.round, recovered.remaining_model_calls), (interrupted.round, interrupted.remaining_model_calls))
                self.assertIsNotNone(recovered.gate_authorizations[-1].result)
                self.assertEqual(submit(root, approved(recovered, GateBDecision(action="accept"))).phase, "completed")
