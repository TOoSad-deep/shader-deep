"""用离线模型和已发布制品验证自主推进与人工接手."""

from __future__ import annotations

import json
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langsmith import tracing_context

from shader_deep.domain.review_items import CheckAnswer, CheckFinding
from shader_deep.domain.visual_review import EvidenceGap
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot, write_observation_package
from shader_deep.infrastructure.storage.planning_inputs import capture_planning_source
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.studio import graph
from shader_deep.workflows.diagnosis import FindingDiagnosis, RevisionProposal
from shader_deep.workflows.optimization_workflow import GateBDecision, advance_workflow, cancel_autonomy, read_workflow, run_autonomy, start_workflow
from shader_deep.workflows.planning.contracts import PlanningOutcome
from tests.unit_tests.fixtures._revision_receipt import sealed_output
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.workflows.diagnosis import PreparedDiagnosis
    from shader_deep.workflows.planning.options import PlanningOptions
    from shader_deep.workflows.review.session import ReviewSession


class AutonomousWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.workflow.doCleanups)
        self.workflow.setUp()
        self.run_root = self.workflow.root / "runs"
        self.model = FakeListChatModel(responses=["固定离线结果"])
        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=self._accept_checks))

    def _accept_checks(self, session: ReviewSession, usage: object, **_kwargs: object) -> None:
        self.workflow.accept_checks(session, usage)

    def _generate(self, path: Path, *, options: GenerationOptions, model: BaseChatModel | None = None, **kwargs: object) -> GenerationOutcome:
        if model is not None:
            model.invoke("一次固定的离线模型请求")
        return self.workflow.generate(path, options=options, **kwargs)

    def _unique_plan(self) -> None:
        upstream = read_observation_snapshot(self.workflow.observation)
        self.workflow.observation = write_observation_package(
            self.workflow.root / "unique-observations",
            upstream.observations,
            upstream.manifest.model_copy(update={"open_questions": ()}),
            upstream.reference_bytes,
        )
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=self._plan))

    def _plan(
        self, observation: Path, request: str, *, options: PlanningOptions, generation_options: GenerationOptions | None = None, **_kwargs: object
    ) -> PlanningOutcome:
        directory = create_run_directory(options.output_dir)
        source = capture_planning_source(observation, directory, request, generation_options=generation_options)
        report = read_planning_package(self.workflow.fixture).report
        sketch = report.sketches[0].model_copy(update={"alternatives": ()})
        package = write_planning_package(directory / "planning", source, report.model_copy(update={"sketches": (sketch,)}))
        return PlanningOutcome(run_dir=directory, report_dir=package, status="completed", execution={"model_calls": 1})

    def test_alternative_stays_at_a_and_repeated_resume_does_not_spend(self) -> None:
        first = start_workflow(self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, model=self.model)
        self.assertEqual((first.phase, first.round, first.remaining_model_calls, first.autonomy_status), ("gate_a", 0, 97, "stopped"))
        self.assertIn("多项可选方案", first.autonomy_reason or "")
        second = run_autonomy(Path(first.directory), expected_revision=first.revision, model=self.model)
        self.assertEqual((second.round, second.remaining_model_calls, second.autonomy_reason), (0, 97, first.autonomy_reason))

    def test_unique_scene_generates_and_leaves_approval_to_human(self) -> None:
        self._unique_plan()
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self._generate))
        awaiting = start_workflow(self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, model=self.model)
        self.assertEqual((awaiting.phase, awaiting.round, awaiting.remaining_model_calls, awaiting.autonomy_status), ("gate_b", 1, 94, "stopped"))
        self.assertIn("人工决定是否采用", awaiting.autonomy_reason or "")
        self.assertIsNone(awaiting.delivery_path)
        self.assertIsNotNone(awaiting.current_candidate)
        self.assertEqual((awaiting.request_attempts, awaiting.unconfirmed_requests), (1, 1))
        self.assertLess(awaiting.remaining_output_tokens, awaiting.max_output_tokens)
        latest = advance_workflow(Path(awaiting.directory), approved(awaiting, GateBDecision(action="accept", expected_revision=awaiting.revision)))
        self.assertEqual(latest.phase, "completed")
        self.assertEqual(latest.remaining_model_calls, awaiting.remaining_model_calls)

    def test_budget_preflight_keeps_freeze_and_generation_unstarted(self) -> None:
        self._unique_plan()
        result = start_workflow(
            self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, model=self.model, max_model_calls=5
        )
        self.assertEqual((result.phase, result.round, result.remaining_model_calls), ("gate_a", 0, 2))
        self.assertIsNone(result.frozen_criteria_path)
        self.assertIn("预算不足", result.autonomy_reason or "")

    def test_studio_explicit_start_uses_the_same_autonomous_boundary(self) -> None:
        self._unique_plan()
        studio = self.workflow.root / "studio"
        inputs = studio / "inputs"
        inputs.mkdir(parents=True)
        shutil.copyfile(self.workflow.reference, inputs / "reference.png")
        with patch("shader_deep.studio._ROOT", studio), tracing_context(enabled=False):
            output = graph.invoke(
                {"operation": {"action": "start", "reference_png": "reference.png", "request": fixture._REQUEST, "autonomous": True}}
            )
        result = read_workflow(studio / "workflows" / output["run_id"])
        self.assertEqual(result.model_dump(mode="json"), output["workflow"])
        self.assertEqual((result.phase, result.round, result.remaining_model_calls, result.autonomy_status), ("gate_b", 1, 94, "stopped"))
        self.assertIsNone(result.delivery_path)

    def test_missing_context_stays_at_review_and_strict_adoption_requires_reason(self) -> None:
        self._unique_plan()

        def missing_context(session: ReviewSession, _usage: object, **_kwargs: object) -> None:
            answers = tuple(
                CheckAnswer(
                    check_id=item.check_id,
                    rationale="已核对现有视图",
                    unassessed_reason="缺少同一时间帧" if item.source_ref == "R9" else None,
                    evidence_gap=EvidenceGap(kind="missing_context_or_frame") if item.source_ref == "R9" else None,
                )
                for item in session.checks
                if item.unassessed is None
            )
            session.model_calls = 1
            session.finish("当前帧无法核对交叠", answers=answers)

        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=missing_context))
        result = start_workflow(
            self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, strict_adoption=True, model=self.model
        )
        self.assertEqual((result.phase, result.round, result.remaining_model_calls), ("gate_b", 1, 94))
        self.assertIn("逐项证据不足", result.autonomy_reason or "")
        with self.assertRaisesRegex(ValueError, "必须填写人工采用理由"):
            advance_workflow(Path(result.directory), approved(result, GateBDecision(action="accept", expected_revision=result.revision)))

    def _mismatch(self, session: ReviewSession, _usage: object, **_kwargs: object) -> None:
        finding = CheckFinding(region="后圆", reference_observation="渐变连续", rendered_observation="梯度分段", severity="major", impact="明显断层")
        answers = tuple(
            CheckAnswer(check_id=item.check_id, rationale="双方表现可以同图核对", findings=(finding,) if item.source_ref == "F8" else ())
            for item in session.checks
            if item.unassessed is None
        )
        session.model_calls = 1
        session.finish("逐项核对", answers=answers)

    @staticmethod
    def _diagnose(material: PreparedDiagnosis, **_kwargs: object) -> RevisionProposal:
        package = material.review
        items = tuple(
            FindingDiagnosis(issue_id=issue.id, source_ref="F8", route="code_structure", evidence=("后圆区域出现梯度分段",), target="连续色场")
            for issue in package.assessment_summary.differences
        )
        return RevisionProposal(items=items, review_sha256=package.content_sha256, model_calls=1)

    def test_repeated_revision_material_stops_without_third_generation(self) -> None:
        # 旧策略在第二轮重评后识别重复操作, 升级后的新运行会在送审前拦截同图.
        self.enterContext(patch.dict("os.environ", {"SHADER_DEEP_VISUAL_REVISION": "legacy"}))
        self._unique_plan()
        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=self._mismatch))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.candidates.run_prepared_diagnosis", side_effect=self._diagnose))
        result = start_workflow(self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, model=self.model)
        self.assertEqual((result.phase, result.round, result.remaining_model_calls), ("gate_b", 2, 89))
        self.assertIn("相同材料", result.autonomy_reason or "")
        self.assertIsNone(result.delivery_path)
        rows = [json.loads(line) for line in (Path(result.directory) / "workflow-trace.jsonl").read_text().splitlines()]
        self.assertEqual([row["action"] for row in rows if row["event"] == "autonomy_command"], ["generate_scene", "revise"])
        repeated = run_autonomy(Path(result.directory), expected_revision=result.revision, model=self.model)
        self.assertEqual(repeated.remaining_model_calls, result.remaining_model_calls)
        self.assertEqual(repeated.autonomy_reason, result.autonomy_reason)

    def test_same_frame_keeps_reviewed_scene_without_charging_for_another_review(self) -> None:
        self._unique_plan()
        self.enterContext(patch.dict("os.environ", {"SHADER_DEEP_VISUAL_REVISION": "observe"}))
        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=self._mismatch))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.candidates.run_prepared_diagnosis", side_effect=self._diagnose))

        def unchanged(path: Path, *, options: GenerationOptions, **_kwargs: object) -> GenerationOutcome:
            return sealed_output(self.workflow.generate(path, options=options), self.workflow.reference, {**_kwargs, "options": options})

        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=unchanged):
            result = start_workflow(self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, model=self.model)
            self.assertEqual((result.phase, result.round, result.remaining_model_calls), ("gate_b", 2, 91))
            self.assertEqual(len(result.candidates), 1)
            self.assertEqual(result.current_candidate, result.candidates[0])
            self.assertEqual(result.candidates[0].id, result.revision_baseline_id)
            self.assertIn("no_visual_effect", result.autonomy_reason or "")
            resumed = run_autonomy(Path(result.directory), expected_revision=result.revision, model=self.model)
            self.assertEqual((resumed.remaining_model_calls, resumed.round), (91, 2))

    def test_cancel_signals_active_command_and_excludes_concurrent_runner(self) -> None:
        self._unique_plan()
        entered, release = Event(), Event()

        def slow_generation(path: Path, *, options: GenerationOptions, **kwargs: object) -> GenerationOutcome:
            entered.set()
            self.assertTrue(release.wait(timeout=10))
            return self.workflow.generate(path, options=options, **kwargs)

        self.enterContext(patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=slow_generation))
        pool = self.enterContext(ThreadPoolExecutor())
        self.addCleanup(release.set)
        call = pool.submit(start_workflow, self.workflow.reference, fixture._REQUEST, output_dir=self.run_root, autonomous=True, model=self.model)
        self.assertTrue(entered.wait(timeout=10))
        (directory,) = self.run_root.iterdir()
        running = read_workflow(directory)
        with self.assertRaisesRegex(ValueError, "already in progress"):
            run_autonomy(directory, expected_revision=running.revision, model=self.model)
        self.assertEqual(cancel_autonomy(directory, expected_revision=running.revision).autonomy_status, "running")
        release.set()
        result = call.result(timeout=15)
        self.assertEqual((result.phase, result.round, result.remaining_model_calls, result.autonomy_status), ("gate_b", 1, 94, "cancelled"))
        self.assertIsNotNone(result.current_candidate)
        self.assertEqual(cancel_autonomy(directory, expected_revision=result.revision), result)
