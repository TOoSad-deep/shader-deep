"""验证共享控制入口的中断、模型预算和人工恢复行为."""

from __future__ import annotations

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import TYPE_CHECKING
from unittest import TestCase
from unittest.mock import patch

import httpx2
from langsmith import tracing_context
from PIL import Image

from shader_deep.domain.blackboard import new_blackboard
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.studio import graph
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow,
    advance_workflow_stage,
    parse_workflow_decision,
    prepare_workflow,
    read_workflow,
    run_autonomy,
    start_workflow,
    submit_workflow_decision,
    workflow_actions,
)
from shader_deep.workflows.optimization_workflow.autonomy import _begin
from shader_deep.workflows.optimization_workflow.stages import _trace
from shader_deep.workflows.outcomes import AnalysisOutcome
from tests.unit_tests.agents.test_native_planning import PlanningModel, call, observation_package
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture as _save
from tests.unit_tests.infrastructure.test_config import OPENROUTER
from tests.unit_tests.workflows import test_optimization_workflow as workflow_fixture

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from shader_deep.workflows.optimization_workflow import WorkflowState
    from shader_deep.workflows.options import AnalysisOptions


class WorkflowProgressionTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.reference = self.root / "reference.png"
        with Image.new("RGB", (8, 8), "black") as image:
            image.save(self.reference)

    def test_reserved_calls_survive_interruption_in_both_execution_modes(self) -> None:
        for stepped in (False, True):
            with self.subTest(stepped=stepped):
                output = self.root / str(stepped)
                if stepped:
                    prepared = prepare_workflow(self.reference, "复现参考图", output_dir=output, max_model_calls=9)

                def interrupt(*_args: object, output: Path = output, **_kwargs: object) -> None:
                    (directory,) = output.glob("run-*")
                    active = read_workflow(directory)
                    decision = approved(active, GateADecision(action="archive"))
                    for submit in (advance_workflow, submit_workflow_decision):
                        with self.assertRaisesRegex(ValueError, "transition is already in progress"):
                            submit(directory, decision)
                    raise KeyboardInterrupt

                with (
                    patch("shader_deep.workflows.optimization_workflow.stages.run_analysis", side_effect=interrupt) as observe,
                    self.assertRaises(KeyboardInterrupt),
                ):
                    if stepped:
                        advance_workflow_stage(Path(prepared.directory), "observe_reference", expected_revision=prepared.revision)
                    else:
                        start_workflow(self.reference, "复现参考图", output_dir=output, max_model_calls=9)
                (directory,) = output.glob("run-*")
                interrupted = read_workflow(directory)
                observe.assert_called_once()
                self.assertEqual(interrupted.inflight, "analysis")
                self.assertLess(interrupted.remaining_model_calls, 9)
                self.assertEqual(workflow_actions(interrupted), {"archive"})
                if stepped:
                    with self.assertRaisesRegex(ValueError, "Workflow stage changed"):
                        advance_workflow_stage(directory, "observe_reference", expected_revision=interrupted.revision)
                decide = submit_workflow_decision if stepped else advance_workflow
                archived = decide(directory, approved(interrupted, GateADecision(action="archive")))
                self.assertEqual((archived.phase, archived.pending_stage, archived.inflight), ("blocked", None, None))
                self.assertEqual(archived.remaining_model_calls, interrupted.remaining_model_calls)

    def test_stage_cannot_replay_after_budget_is_settled_but_before_workflow_output_registration(self) -> None:
        fixture = workflow_fixture.OptimizationWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        initial = prepare_workflow(fixture.reference, workflow_fixture._REQUEST, output_dir=fixture.root / "runs", max_model_calls=9)
        directory = Path(initial.directory)

        def interrupt(state: WorkflowState, event: str, **details: object) -> None:
            _trace(state, event, **details)
            if event == "stage_end" and details.get("stage") == "analysis":
                raise KeyboardInterrupt

        with patch("shader_deep.workflows.optimization_workflow.stages._trace", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            advance_workflow_stage(directory, "observe_reference", expected_revision=initial.revision)
        saved = read_workflow(directory)
        self.assertEqual((saved.pending_stage, saved.inflight, saved.remaining_model_calls), ("observe_reference", "observe_reference", 8))
        for revision, error in ((initial.revision, "state changed"), (saved.revision, "Workflow stage changed")):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, error):
                advance_workflow_stage(directory, "observe_reference", expected_revision=revision)
        self.assertEqual(len(fixture.requested_revisions), 1)
        archived = advance_workflow(directory, approved(saved, GateADecision(action="archive")))
        self.assertEqual((archived.phase, archived.pending_stage, archived.inflight, archived.remaining_model_calls), ("blocked", None, None, 8))

    def test_interrupted_synchronous_review_does_not_offer_another_paid_review(self) -> None:
        fixture = workflow_fixture.OptimizationWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        initial = start_workflow(fixture.reference, workflow_fixture._REQUEST, output_dir=fixture.root / "runs")
        directory = Path(initial.directory)

        def interrupt(state: WorkflowState, event: str, **details: object) -> None:
            _trace(state, event, **details)
            if event == "stage_end" and details.get("stage") == "review":
                raise KeyboardInterrupt

        with patch("shader_deep.workflows.optimization_workflow.stages._trace", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            advance_workflow(directory, approved(initial, GateADecision(action="generate_scene", sketch_id="S1")))
        saved = read_workflow(directory)
        self.assertEqual(saved.inflight, "review")
        self.assertIsNone(saved.current_candidate.review_path)
        self.assertEqual(workflow_actions(saved), {"archive"})
        self.assertEqual(len(tuple(directory.glob("review/run-*/report"))), 1)
        with self.assertRaisesRegex(ValueError, "Interrupted during review"):
            advance_workflow(directory, approved(saved, GateBDecision(action="retry_review", expected_revision=saved.revision)))
        self.assertEqual(read_workflow(directory), saved)
        self.assertEqual(len(tuple(directory.glob("review/run-*/report"))), 1)

    def test_archiving_waiting_stage_invalidates_checkpoint_without_starting_it(self) -> None:
        state = prepare_workflow(self.reference, "复现参考图", output_dir=self.root / "runs")
        directory = Path(state.directory)
        view = {"run_id": directory.name, "expected_revision": state.revision}
        with self.assertRaisesRegex(ValueError, "still at observe_reference"):
            parse_workflow_decision(state, {"action": "replan", **view}, require_revision=True)
        with self.assertRaisesRegex(ValueError, "expected_revision"):
            parse_workflow_decision(state, {"action": "archive"}, require_revision=True)
        for missing in view:
            partial = {key: value for key, value in view.items() if key != missing}
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, missing):
                parse_workflow_decision(state, {"action": "archive", **partial})
        payload = json.dumps({"action": "archive", **view}).encode()
        archived = advance_workflow(directory, parse_workflow_decision(state, payload))
        with (
            patch("shader_deep.workflows.optimization_workflow.stages.run_analysis") as observe,
            self.assertRaisesRegex(ValueError, "state changed"),
        ):
            advance_workflow_stage(directory, "observe_reference", expected_revision=state.revision)
        observe.assert_not_called()
        self.assertEqual(archived, read_workflow(directory))
        self.assertEqual(archived.remaining_model_calls, state.remaining_model_calls)

    def test_neither_execution_mode_reserves_calls_when_total_tokens_cannot_fund_one_request(self) -> None:
        with patch("shader_deep.workflows.optimization_workflow.stages.run_analysis") as observe:
            started = start_workflow(self.reference, "复现参考图", output_dir=self.root, max_total_tokens=100, model_context_tokens=150)
            pending = prepare_workflow(self.reference, "复现参考图", output_dir=self.root, max_total_tokens=100, model_context_tokens=150)
            stepped = advance_workflow_stage(Path(pending.directory), "observe_reference", expected_revision=pending.revision)
        observe.assert_not_called()
        for state in (started, stepped):
            self.assertEqual(state.phase, "blocked")
            self.assertEqual(state.remaining_total_tokens, 100)
            self.assertEqual(state.remaining_model_calls, state.max_model_calls)
            self.assertEqual(state.request_attempts, 0)
            self.assertIsNone(state.pending_stage)

    def test_implicit_autonomy_start_returns_the_manual_gate_result_that_won_the_race(self) -> None:
        fixture = workflow_fixture.OptimizationWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        waiting, resume = Event(), Event()

        def wait_for_manual_control(directory: Path, *, expected_revision: int, model: BaseChatModel | None) -> WorkflowState:
            waiting.set()
            self.assertTrue(resume.wait(timeout=5))
            return run_autonomy(directory, expected_revision=expected_revision, model=model)

        with (
            patch("shader_deep.workflows.optimization_workflow.autonomy.run_autonomy", side_effect=wait_for_manual_control),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            output = fixture.root / "runs"
            starting = pool.submit(start_workflow, fixture.reference, workflow_fixture._REQUEST, output_dir=output, autonomous=True)
            try:
                self.assertTrue(waiting.wait(timeout=5))
                (directory,) = output.glob("run-*")
                gate = read_workflow(directory)
                archived = advance_workflow(directory, approved(gate, GateADecision(action="archive", reason="人工归档")))
            finally:
                resume.set()
            self.assertEqual(starting.result(timeout=5), archived)
        self.assertEqual((archived.phase, archived.reason, archived.autonomy_status), ("blocked", "人工归档", None))
        with self.assertRaisesRegex(ValueError, "state changed"):
            run_autonomy(directory, expected_revision=gate.revision)

    def test_studio_final_gate_does_not_execute_pending_stage_owned_by_a_concurrent_submission(self) -> None:
        fixture = workflow_fixture.OptimizationWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        studio_root = fixture.root / "studio"
        (studio_root / "inputs").mkdir(parents=True)
        shutil.copyfile(fixture.reference, studio_root / "inputs" / "reference.png")

        def submit_while_handing_off(directory: Path, *, expected_revision: int, model: BaseChatModel | None) -> WorkflowState:
            decision = GateADecision(action="generate_scene", sketch_id="S1", run_id=directory.name, expected_revision=expected_revision)
            pending = submit_workflow_decision(directory, decision)
            self.assertEqual(pending.pending_stage, "generate_shader")
            return run_autonomy(directory, expected_revision=expected_revision, model=model)

        operation = {"action": "start", "reference_png": "reference.png", "request": workflow_fixture._REQUEST, "autonomous": True}
        with (
            patch("shader_deep.studio._ROOT", studio_root),
            patch("shader_deep.workflows.optimization_workflow.autonomy.run_autonomy", side_effect=submit_while_handing_off),
            patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate,
            tracing_context(enabled=False),
        ):
            result = graph.invoke({"operation": operation})
        generate.assert_not_called()
        current = read_workflow(studio_root / "workflows" / result["run_id"])
        self.assertEqual(current.pending_stage, "generate_shader")
        self.assertEqual(result["workflow"]["revision"], current.revision)

    def test_implicit_autonomy_start_can_return_while_explicit_runner_owns_the_session(self) -> None:
        fixture = workflow_fixture.OptimizationWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        handoff, owned, resume = Event(), Event(), Event()

        def wait_for_owner(directory: Path, *, expected_revision: int, model: BaseChatModel | None) -> WorkflowState:
            handoff.set()
            self.assertTrue(owned.wait(timeout=5))
            return run_autonomy(directory, expected_revision=expected_revision, model=model)

        def hold_session(directory: Path, revision: int | None) -> WorkflowState:
            owned.set()
            self.assertTrue(resume.wait(timeout=5))
            return _begin(directory, revision)

        with (
            patch("shader_deep.workflows.optimization_workflow.autonomy.run_autonomy", side_effect=wait_for_owner),
            patch("shader_deep.workflows.optimization_workflow.autonomy._begin", side_effect=hold_session),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            output = fixture.root / "runs"
            starting = pool.submit(start_workflow, fixture.reference, workflow_fixture._REQUEST, output_dir=output, autonomous=True)
            try:
                self.assertTrue(handoff.wait(timeout=5))
                (directory,) = output.glob("run-*")
                waiting = read_workflow(directory)
                explicit = pool.submit(run_autonomy, directory, expected_revision=waiting.revision)
                handed_off = starting.result(timeout=5)
                self.assertEqual(handed_off, read_workflow(directory))
                with self.assertRaisesRegex(ValueError, "transition is already in progress"):
                    run_autonomy(directory, expected_revision=handed_off.revision)
            finally:
                resume.set()
            settled = explicit.result(timeout=5)
        self.assertEqual((settled.phase, settled.autonomy_status, settled.round), ("gate_a", "stopped", 0))

    def test_legacy_rollback_rejects_same_request_plan_replacement_when_frozen_capture_exists(self) -> None:
        fixture = workflow_fixture.OptimizationWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ready = fixture.generate_one()
        directory = Path(ready.directory)
        plan = directory / ready.planning_path
        candidate = ready.current_candidate.model_copy(update={"planning_sha256": None, "observation_sha256": None})
        capture = directory / candidate.run_path / "inputs" / "planning"
        shutil.copytree(plan, capture)
        identities = {"planning_sha256": None, "observation_sha256": None}
        _save(ready.model_copy(update={**identities, "current_candidate": candidate, "best_candidate": candidate, "candidates": (candidate,)}))
        restored = advance_workflow(directory, approved(ready, GateBDecision(action="rollback", candidate_id=candidate.id)))
        package = read_planning_package(capture)
        verified = {"planning_sha256": package.content_sha256, "observation_sha256": package.source.observation_sha256}
        rebound = candidate.model_copy(update=verified)
        self.assertEqual(restored.current_candidate, rebound)
        self.assertEqual(restored.best_candidate, rebound)
        self.assertEqual(restored.candidates, (rebound,))
        self.assertEqual(restored.planning_sha256, package.content_sha256)
        self.assertEqual(restored.observation_sha256, package.source.observation_sha256)
        self.assertEqual(read_workflow(directory), restored)
        shutil.move(plan, directory / "original-plan")
        sketch = package.report.sketches[0].model_copy(update={"name": "替换了同请求下的已冻结方案"})
        write_planning_package(plan, package.source, package.report.model_copy(update={"sketches": (sketch, *package.report.sketches[1:])}))
        shutil.move(capture, directory / "original-capture")
        revision = GateBDecision(
            action="reroute", route="code_structure", reason="尝试另一个着色实现", candidate_id=candidate.id, expected_revision=restored.revision
        )
        with (
            patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=fixture.generate) as generate,
            self.assertRaisesRegex(ValueError, "规划包版本已改变"),
        ):
            advance_workflow(directory, approved(restored, revision))
        generate.assert_not_called()
        with self.assertRaisesRegex(ValueError, "规划包版本已改变"):
            advance_workflow(
                directory, approved(restored, GateBDecision(action="rollback", candidate_id=candidate.id, expected_revision=restored.revision))
            )
        self.assertEqual(read_workflow(directory), restored)

    def test_only_real_planning_output_limit_opens_replan(self) -> None:
        source = observation_package(self.root / "observation")
        legacy_message = "ValueError: Planning response reached output limit; no tools executed"

        def observe(*_args: object, options: AnalysisOptions, **_kwargs: object) -> AnalysisOutcome:
            run = create_run_directory(options.output_dir)
            shutil.copytree(source, run / "observations")
            write_snapshot(run / "result.json", {"execution": {"model_calls": 1}})
            return AnalysisOutcome(
                state=new_blackboard(), task_id="A1", summary_result=None, run_dir=run, stop_reason="completed", report_dir=run / "observations"
            )

        def truncated(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            frame = {
                "id": "router-response",
                "created": 0,
                "model": "offline",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "部分"}, "finish_reason": "length"}],
            }
            body = f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n"
            return httpx2.Response(200, request=request, content=body.encode(), headers={"content-type": "text/event-stream"})

        for reason, phase in ((None, "gate_a"), (legacy_message, "blocked"), ("model_call_limit", "blocked")):
            model = PlanningModel(responses=[call("stop_planning", {"reason": reason})]) if reason is not None else None
            with (
                self.subTest(reason=reason, phase=phase),
                patch("shader_deep.workflows.optimization_workflow.stages.run_analysis", side_effect=observe),
                patch.dict(os.environ, OPENROUTER, clear=True),
                patch("httpx2.Client.send", autospec=True, side_effect=truncated),
            ):
                state = start_workflow(source / "reference.png", "复现两个圆", output_dir=self.root / "runs", model=model)
                self.assertEqual(state.phase, phase, state.reason)
                self.assertEqual("replan" in workflow_actions(state), phase == "gate_a")
                (index,) = Path(state.directory).glob("planning/run-*/result.json")
                self.assertNotIn("stop_cause", json.loads(index.read_bytes()))
