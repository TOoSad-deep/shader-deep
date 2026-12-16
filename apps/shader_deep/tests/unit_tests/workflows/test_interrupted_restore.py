"""网页服务重启后只允许在原进程已退出时显式恢复已评稿."""

from __future__ import annotations

import fcntl
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from shader_deep.web.jobs import LEDGER, PROCESS_LOCK, ArchivedProcess, Jobs
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow,
    parse_workflow_decision,
    read_workflow,
    start_workflow,
)
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture


class InterruptedRestoreTests(TestCase):
    def setUp(self) -> None:
        workflow = fixture.OptimizationWorkflowTests()
        self.addCleanup(workflow.doCleanups)
        workflow.setUp()
        self.job = workflow.root / "web" / "web-test"
        self.job.mkdir(parents=True)
        (self.job / "stderr.log").touch()
        state = start_workflow(workflow.reference, fixture._REQUEST, output_dir=self.job / "output")
        self.root = Path(state.directory)
        ready = advance_workflow(self.root, approved(state, GateADecision(action="generate_scene", sketch_id="S1")))
        choice = approved(ready, GateBDecision(action="reroute", route="planning_limit", reason="探索新方法"))
        with (
            patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            advance_workflow(self.root, choice)
        saved = read_workflow(self.root)
        if not ready.current_candidate:
            self.fail("缺少重规划前的已评起点")
        self.baseline = ready.current_candidate
        self.recovery = GateADecision(
            action="restore_protected", run_id=self.root.name, expected_revision=saved.revision, candidate_id=self.baseline.id, reason="保留起点"
        )
        self.data = self.recovery.model_dump_json(exclude_unset=True).encode()
        (self.job / LEDGER).write_text(
            json.dumps({"request": {"mode": "workflow", "prompt": saved.request}, "digest": "test", "code": None, "cancelled": False})
        )
        self.jobs = Jobs(self.job.parent)
        self.addCleanup(self.jobs.close)

    def _actions(self) -> list[str]:
        view = self.jobs.items[self.job.name].snapshot()["workflow"]
        if not isinstance(view, dict):
            self.fail("缺少工作流视图")
        actions = view.get("allowed_actions", [])
        if not isinstance(actions, list):
            self.fail("门禁动作格式错误")
        return [str(action) for action in actions]

    def test_only_explicit_restore_is_available_after_process_exit(self) -> None:
        job = self.jobs.items[self.job.name]
        with (self.job / PROCESS_LOCK).open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(job.snapshot()["status"], "settling")
            with self.assertRaises(ValueError):
                self.jobs.advance(job.identity, self.data)
        snapshot = job.snapshot()
        self.assertEqual(snapshot["status"], "interrupted")
        self.assertEqual(self._actions(), ["restore_protected"])
        before = read_workflow(self.root)
        archive = approved(before, GateADecision(action="archive"))
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            for data in (archive.model_dump_json(exclude_unset=True).encode(), self.data.replace(self.baseline.id.encode(), b"wrong")):
                with self.assertRaises(ValueError):
                    self.jobs.advance(job.identity, data)
            launch.assert_not_called()
            self.jobs.advance(job.identity, self.data)
            launch.assert_called_once()
        decision = Path(launch.call_args.args[1][-1]).read_bytes()
        self.assertEqual(decision, self.data)
        with patch("shader_deep.workflows.optimization_workflow.stages._Context.invoke", side_effect=AssertionError("不能重发")):
            result = advance_workflow(self.root, parse_workflow_decision(before, decision))
        self.assertEqual(result.current_candidate, self.baseline)
        self.assertEqual(result.remaining_model_calls, before.remaining_model_calls)
        self.assertIn("accept", self._actions())

    def test_missing_or_changed_recovery_evidence_never_launches(self) -> None:
        job = self.jobs.items[self.job.name]
        with patch("shader_deep.web.jobs._launch") as launch:
            with self.assertRaises(ValueError):
                self.jobs.advance(job.identity, self.data)
            (self.job / PROCESS_LOCK).touch()
            (self.root / self.baseline.code_path).write_text("damaged")
            self.assertNotIn("restore_protected", self._actions())
            with self.assertRaises(ValueError):
                self.jobs.advance(job.identity, self.data)
            launch.assert_not_called()
