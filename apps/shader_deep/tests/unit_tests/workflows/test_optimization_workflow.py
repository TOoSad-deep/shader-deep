"""无模型网络条件下核对整体工作流门禁及制品身份."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeListChatModel, GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import tracing_context
from PIL import Image
from pydantic import ValidationError

from shader_deep.agents.generation.contracts import GenerationOutcome
from shader_deep.domain.blackboard import new_blackboard
from shader_deep.domain.review_items import CheckAnswer, CheckFinding
from shader_deep.domain.scene_planning import ObservationRevisionRequest, RiskProbe
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.tasks import CandidateRecord, ResultRecord
from shader_deep.domain.visual_review import DimensionCriteria, PixelRegion, ReviewSample
from shader_deep.infrastructure.llm.budget import workflow_model
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, save_baked_candidate
from shader_deep.infrastructure.storage.planning_inputs import capture_planning_source
from shader_deep.infrastructure.storage.planning_package import read_planning_package, write_planning_package
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import read_history_json, read_image
from shader_deep.studio import graph as studio_graph
from shader_deep.workflows.diagnosis import FindingDiagnosis, RevisionProposal
from shader_deep.workflows.numeric_revision import NumericRevision
from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision, advance_workflow, read_workflow, start_workflow
from shader_deep.workflows.optimization_workflow.candidates import _preferred
from shader_deep.workflows.optimization_workflow.storage import _save
from shader_deep.workflows.outcomes import AnalysisOutcome
from shader_deep.workflows.planning.contracts import PlanningOutcome
from shader_deep.workflows.planning.review_criteria import SceneCriteriaDraft, draft_scene_review_criteria
from shader_deep.workflows.review import run_workflow_review
from tests.unit_tests.agents.test_native_analysis import NativeRoutingModel, call
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.language_models import BaseChatModel

    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
    from shader_deep.optimization.objective import RegionBox
    from shader_deep.workflows.analysis.contracts import AnalysisRevision
    from shader_deep.workflows.diagnosis import PreparedDiagnosis
    from shader_deep.workflows.optimization_workflow import WorkflowState
    from shader_deep.workflows.options import AnalysisOptions
    from shader_deep.workflows.planning.cascade import PlanningRevision
    from shader_deep.workflows.planning.options import PlanningOptions
    from shader_deep.workflows.review.session import ReviewSession

_REQUEST = "复现参考图"
_CODE = "uniform float u_gain;\nvoid mainImage(out vec4 c, in vec2 p) {c = vec4(vec3(u_gain), 1.0);}"
_UNPARAMETERIZED_CODE = b"void mainImage(out vec4 c, in vec2 p) {\r\n    c = vec4(1.0);\r\n}\r\n"


class OptimizationWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fixture = planning_report(self.root / "fixture")
        source = read_planning_package(self.fixture).source
        self.reference = source.reference_path
        self.observation = source.observation_dir
        self.requested_revisions: list[AnalysisRevision | None] = []
        self.block_planning = False
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.run_analysis", side_effect=self.observe))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=self.plan))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria", return_value=scene_task()))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate))
        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=self.accept_checks))

    def test_workflow_observer_limits_unconfirmed_exposure_and_reports_a_truncated_response(self) -> None:
        def truncated(_reference: Path, _request: str, *, options: AnalysisOptions, **_kwargs: object) -> AnalysisOutcome:
            self.assertEqual((options.max_output_tokens, options.request_timeout_seconds, options.max_model_calls), (65_536, 240, 4))
            directory = create_run_directory(options.output_dir)
            write_snapshot(
                directory / "result.json",
                {"error": "ValueError: Analysis response reached output limit; no tools executed", "execution": {"model_calls": 1}},
            )
            return AnalysisOutcome(state=new_blackboard(), task_id="A1", summary_result=None, run_dir=directory, stop_reason="failed")

        with (
            patch.dict("os.environ", {"OPENROUTER_MODEL": "z-ai/glm-5.3-flash"}, clear=True),
            patch("shader_deep.workflows.optimization_workflow.stages.run_analysis", side_effect=truncated),
        ):
            result = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=4)
        self.assertEqual(result.phase, "blocked")
        self.assertIn("观察模型的单次回复达到输出上限", result.reason or "")
        self.assertEqual(result.remaining_model_calls, 3)

    def test_truncated_plan_reports_remaining_workflow_budget(self) -> None:
        def truncated(_observation: Path, _request: str, *, options: PlanningOptions, **_kwargs: object) -> PlanningOutcome:
            directory = create_run_directory(options.output_dir)
            receipt = AIMessage(content="规划回复被截断", usage_metadata={"input_tokens": 23, "output_tokens": 58, "total_tokens": 81})
            model = workflow_model(GenericFakeChatModel(messages=iter((receipt,))))
            model.invoke("规划请求", max_tokens=58)
            return PlanningOutcome(
                run_dir=directory,
                report_dir=None,
                status="failed",
                error="ValueError: Planning response reached output limit; no tools executed",
                execution={"model_calls": 1},
            )

        with patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=truncated):
            for budget, exhausted in [(58, True), (65_536, False)]:
                with self.subTest(budget=budget):
                    result = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_output_tokens=budget)
                    self.assertEqual(result.phase, "blocked" if exhausted else "gate_a")
                    self.assertIsNone(result.planning_path)
                    self.assertIn("规划模型的单次回复", result.reason)
                    self.assertIn(f"全局剩余可分配输出额度 {result.remaining_output_tokens} token", result.reason)
                    self.assertEqual(result.remaining_output_tokens == 0, exhausted)
                    self.assertEqual((result.reported_output_tokens, result.unconfirmed_requests), (58, 0))

    def test_first_planning_call_limit_can_replan_from_published_observations(self) -> None:
        def stop_plan(_observation: Path, _request: str, *, options: PlanningOptions, **_kwargs: object) -> PlanningOutcome:
            return PlanningOutcome(
                run_dir=create_run_directory(options.output_dir),
                report_dir=None,
                status="failed",
                error="model_call_limit",
                execution={"model_calls": 20},
            )

        with patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=stop_plan):
            first = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        self.assertEqual(first.phase, "gate_a")
        self.assertIsNone(first.planning_path)
        self.assertIsNone(first.criteria_path)
        self.assertIn("重新规划", first.reason or "")
        resumed = advance_workflow(Path(first.directory), GateADecision(action="replan", expected_revision=first.revision))
        self.assertEqual(resumed.phase, "gate_a")
        self.assertEqual(resumed.observation_path, first.observation_path)
        self.assertEqual(resumed.observation_versions, first.observation_versions)
        self.assertIsNotNone(resumed.planning_path)
        self.assertIsNotNone(resumed.criteria_path)
        self.assertLess(resumed.remaining_model_calls, first.remaining_model_calls)

    def test_initial_connection_failure_offers_observation_retry_without_resetting_budget(self) -> None:
        def disconnected(_reference: Path, _request: str, *, options: AnalysisOptions, **_kwargs: object) -> AnalysisOutcome:
            directory = create_run_directory(options.output_dir)
            write_snapshot(directory / "result.json", {"error": "OpenAIConnectionError: Connection error.", "execution": {"model_calls": 1}})
            return AnalysisOutcome(state=new_blackboard(), task_id="A1", summary_result=None, run_dir=directory, stop_reason="failed")

        with patch("shader_deep.workflows.optimization_workflow.stages.run_analysis", side_effect=disconnected):
            first = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
            exhausted = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=1)
        self.assertEqual((exhausted.phase, exhausted.observation_retry_available), ("blocked", False))
        self.assertEqual((first.phase, first.observation_retry_available), ("gate_a", True))
        resumed = advance_workflow(Path(first.directory), GateADecision(action="retry_observation", expected_revision=first.revision))
        self.assertEqual((resumed.phase, resumed.observation_retry_available), ("gate_a", False))
        self.assertIsNotNone(resumed.criteria_path)
        self.assertLess(resumed.remaining_model_calls, first.remaining_model_calls)
        with self.assertRaisesRegex(ValueError, "initial model connection"):
            advance_workflow(Path(first.directory), GateADecision(action="retry_observation", expected_revision=resumed.revision))

    def test_studio_runs_real_stages_and_resumes_without_repeating_a_decision(self) -> None:
        studio = self.root / "studio"
        inputs = studio / "inputs"
        inputs.mkdir(parents=True)
        shutil.copyfile(self.reference, inputs / "reference.png")
        self.enterContext(patch("shader_deep.studio._ROOT", studio))
        self.enterContext(tracing_context(enabled=False))
        graph = studio_graph.copy(update={"checkpointer": InMemorySaver()})
        config = {"configurable": {"thread_id": "studio-main"}}
        request = {"operation": {"action": "start", "reference_png": "reference.png", "request": _REQUEST, "max_scene_attempts": 37}}
        steps = list(graph.stream(request, config, stream_mode="updates"))
        self.assertEqual(
            [next(iter(step)) for step in steps], ["prepare_reference", "observe_reference", "plan_scene", "draft_review_criteria", "gate_a"]
        )
        run = studio / "workflows" / steps[-1]["gate_a"]["run_id"]
        waiting = read_workflow(run)
        self.assertEqual(waiting.max_scene_attempts, 37)
        self.assertEqual((waiting.phase, waiting.remaining_model_calls), ("gate_a", 97))
        decision = {"action": "generate_scene", "sketch_id": "S1", "expected_revision": waiting.revision}
        operation = {"operation": {"action": "advance", "run_id": run.name, "decision": decision}}
        list(graph.stream(operation, config, stream_mode="updates", interrupt_before=["generate_shader"]))
        pending = read_workflow(run)
        self.assertEqual(pending.pending_stage, "generate_shader")
        with self.assertRaisesRegex(ValueError, "still at generate_shader"):
            advance_workflow(run, GateBDecision(action="accept", expected_revision=pending.revision))
        generated = list(graph.stream(None, config, stream_mode="updates"))
        self.assertEqual([next(iter(step)) for step in generated], ["generate_shader", "review_candidate", "gate_b"])
        ready = read_workflow(run)
        self.assertEqual((ready.phase, ready.remaining_model_calls, ready.pending_stage), ("gate_b", 94, None))
        with self.assertRaisesRegex(ValueError, "state changed"):
            advance_workflow(run, GateBDecision(action="accept", expected_revision=waiting.revision))
        operation["operation"]["decision"] = {"action": "accept", "expected_revision": ready.revision}
        accepted = list(graph.stream(operation, config, stream_mode="updates"))
        self.assertEqual([next(iter(step)) for step in accepted], ["read_gate_decision", "gate_b", "deliver_shader"])
        self.assertEqual(read_workflow(run).phase, "completed")
        self.assertTrue((run / "delivery" / "shader.glsl").is_file())

    def test_animated_reference_is_rejected_before_the_workflow_starts(self) -> None:
        path = self.root / "animated.png"
        with Image.new("RGB", (8, 8), "red") as first, Image.new("RGB", (8, 8), "blue") as second:
            first.save(path, save_all=True, append_images=[second], duration=100)
        runs = self.root / "runs"
        with self.assertRaisesRegex(ValueError, "静态 PNG"):
            start_workflow(path, _REQUEST, output_dir=runs)
        self.assertFalse(runs.exists())
        self.assertFalse(self.requested_revisions)

    def observe(
        self, _reference: Path, _request: str, *, options: AnalysisOptions, revision: AnalysisRevision | None, **_kwargs: object
    ) -> AnalysisOutcome:
        self.requested_revisions.append(revision)
        directory = create_run_directory(options.output_dir)
        package = shutil.copytree(self.observation, directory / "observations")
        write_snapshot(directory / "result.json", {"execution": {"model_calls": 1}})
        return AnalysisOutcome(
            state=new_blackboard(), task_id="A1", summary_result=None, run_dir=directory, stop_reason="completed", report_dir=package
        )

    def plan(
        self,
        observation: Path,
        request: str,
        *,
        options: PlanningOptions,
        generation_options: GenerationOptions | None = None,
        **_kwargs: object,
    ) -> PlanningOutcome:
        directory = create_run_directory(options.output_dir)
        if self.block_planning:
            dispute = ObservationRevisionRequest(
                disputed_ids=("F8",),
                contradiction="局部锚点在观察中方向相反",
                suggested_region=PixelRegion(left=1, top=1, right=8, bottom=8),
            )
            return PlanningOutcome(
                run_dir=directory,
                report_dir=None,
                status="failed",
                error="blocking observation dispute",
                execution={"model_calls": 1},
                observation_revision_request=dispute,
            )
        source = capture_planning_source(observation, directory, request, generation_options=generation_options)
        package = write_planning_package(directory / "planning", source, read_planning_package(self.fixture).report)
        return PlanningOutcome(run_dir=directory, report_dir=package, status="completed", execution={"model_calls": 1})

    def generate(self, _plan: Path, *, options: GenerationOptions, **_kwargs: object) -> GenerationOutcome:
        directory = create_run_directory(options.output_dir)
        code, preview, record = directory / "shader.glsl", directory / "candidate.png", directory / "parameters.json"
        code.write_text(_CODE, encoding="utf-8")
        shutil.copyfile(self.reference, preview)
        spec = ParameterSpec(name="u_gain", type="float", min=0.0, max=1.0, default=0.5, target_ref="F8")
        CandidateParameters(specs=(spec,), uniforms={"u_gain": 0.75}).save(record, code, preview, time=options.time)
        candidate = CandidateRecord(id="C1", task_id="G1", code_path=str(code), preview_path=str(preview), render_record_path=str(record))
        return GenerationOutcome(
            state=new_blackboard(),
            run_dir=directory,
            selected_candidate=candidate,
            stop_reason="completed",
            attempts=1,
            model_calls=2,
            baked_code_path=save_baked_candidate(record, code, preview),
        )

    @staticmethod
    def accept_checks(session: ReviewSession, _usage: object) -> None:
        session.model_calls = 1
        session.finish(
            "固定单元评审",
            answers=tuple(
                CheckAnswer(check_id=item.check_id, rationale="固定测试中双图一致。") for item in session.checks if item.unassessed is None
            ),
        )

    def test_promoting_a_rerendered_local_probe_preserves_its_reviewed_frame(self) -> None:
        root = Path(self.generate_one(max_rounds=5).directory)
        local = GateBDecision(
            action="reroute",
            reason="复核局部色场",
            route="code_structure",
            target_region=PixelRegion(left=0, top=0, right=8, bottom=8),
            probe_override=RiskProbe(target_ids=("F8",), reason="检验渐变", context_mode="isolated_solid"),
        )
        probed = advance_workflow(root, local)
        self.assertEqual(probed.current_candidate.probe.time, 0.0)
        with patch("shader_deep.workflows.numeric_revision.WebGL2Renderer") as renderer:
            renderer.return_value.__enter__.return_value.render.return_value = self.reference.read_bytes()
            revised = advance_workflow(root, GateBDecision(action="reroute", reason="查看另一帧", route="evidence_gap", time=2.5))
        self.assertEqual(revised.current_candidate.probe.time, 2.5)
        self.assertEqual(revised.pending_probe.time, 2.5)
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate) as generate:
            state = advance_workflow(root, GateBDecision(action="accept"))
        self.assertEqual(state.current_candidate.scope, "scene")
        self.assertEqual(state.current_candidate.time, 2.5)
        self.assertTrue(generate.call_args.kwargs["options"].visual_memory)
        (snippet,) = generate.call_args.kwargs["verified_snippets"]
        self.assertEqual(snippet.binding.time, 2.5)

    def generate_one(self, *, max_rounds: int = 4) -> WorkflowState:
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_rounds=max_rounds)
        self.assertEqual((start.phase, start.remaining_model_calls), ("gate_a", 97))
        root = Path(start.directory)
        with self.assertRaisesRegex(ValueError, "does not belong"):
            advance_workflow(root, GateBDecision(action="accept"))
        ready = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1", expected_revision=start.revision))
        self.assertEqual((ready.phase, ready.remaining_model_calls, ready.round), ("gate_b", 94, 1))
        self.assertEqual(ready, read_workflow(root))
        return ready

    def test_resumed_scene_uses_stored_limit_and_keeps_review_calls_available(self) -> None:
        for limit, global_calls, expected in ((None, 100, (64, 68)), (128, 20, (128, 12))):
            with self.subTest(limit=limit):
                limits = {"max_scene_attempts": limit} if limit is not None else {}
                start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=global_calls, **limits)
                root = Path(start.directory)
                if limit is None:
                    # 旧流程文件只保存全局额度, 新生成轮次读取该版本的默认尝试数.
                    snapshot = start.model_dump(mode="json", exclude={"max_scene_attempts"})
                    write_snapshot(root / "workflow.json", snapshot)
                with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate) as generate:
                    ready = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1"))
                options = generate.call_args.kwargs["options"]
                self.assertEqual((options.max_attempts, options.max_model_calls), expected)
                self.assertIsNotNone(ready.current_candidate.review_path)

    def test_gate_a_rejects_either_out_of_bounds_sample_before_freezing_and_generation(self) -> None:
        ready = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        root = Path(ready.directory)
        valid = PixelRegion(left=0, top=0, right=ready.width, bottom=ready.height)
        valid_sample = ReviewSample(label="核对整图颜色", reference_region=valid, rendered_region=valid)
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate) as generate:
            for role, out_of_bounds in (
                ("reference", valid.model_copy(update={"right": ready.width + 1})),
                ("rendered", valid.model_copy(update={"bottom": ready.height + 1})),
            ):
                with self.subTest(role=role):
                    sample = valid_sample.model_copy(update={f"{role}_region": out_of_bounds})
                    criteria = scene_task().model_copy(update={"samples": (sample,)})
                    decision = GateADecision(action="generate_scene", sketch_id="S1", criteria=criteria, expected_revision=ready.revision)
                    with self.assertRaisesRegex(ValueError, f"核对整图颜色.*{role} region"):
                        advance_workflow(root, decision)
                    self.assertEqual(read_workflow(root), ready)
                    self.assertFalse(tuple(root.glob("criteria-frozen-*.json")))
                    generate.assert_not_called()
            criteria = scene_task().model_copy(update={"samples": (valid_sample,)})
            decision = GateADecision(action="generate_scene", sketch_id="S1", criteria=criteria, expected_revision=ready.revision)
            generated = advance_workflow(root, decision)
        self.assertEqual(generated.phase, "gate_b")
        generate.assert_called_once()
        report = read_review_package(root / generated.current_candidate.review_path)
        self.assertEqual(report.source.request.samples, (valid_sample,))

    def test_two_approved_probes_are_reviewed_and_promoted_before_scene_generation(self) -> None:
        package = read_planning_package(self.fixture)
        probes = tuple(RiskProbe(target_ids=(ref,), reason="局部形态需要验证", context_mode="isolated_solid") for ref in ("F8", "F15"))
        updated = package.report.sketches[0].model_copy(update={"risk_probes": probes})
        self.fixture = write_planning_package(self.root / "two-probes", package.source, package.report.model_copy(update={"sketches": (updated,)}))
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        root = Path(start.directory)
        selections = [{"probe_id": index, "target_region": {"left": 0, "top": 0, "right": 8, "bottom": 8}} for index in range(2)]
        choice = GateADecision.model_validate({"action": "run_probe", "sketch_id": "S1", "probes": selections})
        first = advance_workflow(root, choice)
        self.assertEqual(first.current_candidate.probe.target_ids, ("F8",))
        self.assertEqual(read_workflow(root).queued_probes[0].target_ids, ("F15",))
        second = advance_workflow(root, GateBDecision(action="accept"))
        self.assertEqual((second.verified_probes[0].candidate_id, second.current_candidate.probe.target_ids), (first.current_candidate.id, ("F15",)))
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate) as generate:
            scene = advance_workflow(root, GateBDecision(action="accept"))
        self.assertEqual((scene.current_candidate.scope, scene.round), ("scene", 3))
        self.assertEqual([snippet.binding.target_ids for snippet in generate.call_args.kwargs["verified_snippets"]], [("F8",), ("F15",)])

    def compared_render(self, _state: object, task_id: str, _root: Path, _options: object, *, run_dir: Path, **_kwargs: object) -> GenerationOutcome:
        code, preview = run_dir / "candidate.glsl", run_dir / "candidate.png"
        code.write_text("void mainImage(out vec4 c, in vec2 p) { c=vec4(1.); }", encoding="utf-8")
        shutil.copyfile(self.reference, preview)
        candidate = CandidateRecord(id="C1", task_id=task_id, code_path=str(code), preview_path=str(preview))
        return GenerationOutcome(
            state=new_blackboard(), run_dir=run_dir, selected_candidate=candidate, stop_reason="completed", attempts=1, model_calls=2
        )

    def test_gate_can_choose_an_independently_reviewed_comparison_branch_without_regenerating(self) -> None:
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_scene_attempts=19)
        root = Path(start.directory)
        choice = GateADecision.model_validate(
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
        )
        model = FakeListChatModel(responses=["共用的离线生成模型"])

        def compare(
            state: object, task: str, root: Path, options: GenerationOptions, *, run_dir: Path, inputs: CapturedPlanningInputs, model: BaseChatModel
        ) -> GenerationOutcome:
            del inputs
            self.assertEqual((options.max_attempts, options.max_model_calls), (19, 23))
            self.assertEqual(model.invoke("对照生成请求").content, "共用的离线生成模型")
            return self.compared_render(state, task, root, options, run_dir=run_dir)

        with (
            patch("shader_deep.workflows.generation_comparison._run_session", side_effect=compare) as calls,
            patch("shader_deep.workflows.generation_comparison.build_model") as build_model,
        ):
            compared = advance_workflow(root, choice, model=model)
        build_model.assert_not_called()
        self.assertEqual(compared.request_attempts, 2)
        self.assertEqual((len(compared.comparison_candidate_ids), calls.call_count, compared.phase), (2, 2, "gate_a"))
        self.assertEqual(compared.remaining_model_calls, start.remaining_model_calls - 6)
        chosen = compared.comparison_candidate_ids[1]
        ready = advance_workflow(root, GateADecision(action="select_comparison", candidate_id=chosen))
        self.assertEqual((ready.comparison_path, ready.comparison_candidate_ids), (None, ()))
        self.assertTrue((root / compared.comparison_path).is_file())
        trace = [json.loads(line) for line in (root / "workflow-trace.jsonl").read_text().splitlines()]
        selection = next(row for row in trace if row["event"] == "comparison_selected")
        self.assertEqual((selection["comparison"], selection["candidate"]), (compared.comparison_path, chosen))
        self.assertEqual((ready.phase, ready.current_candidate.id, ready.alternative_index, ready.round), ("gate_b", chosen, 0, 1))
        self.assertEqual(ready.remaining_model_calls, compared.remaining_model_calls)
        accepted = advance_workflow(root, GateBDecision(action="accept"))
        self.assertEqual(accepted.phase, "completed")

    def test_last_model_call_keeps_reviewed_scene_available_for_local_delivery(self) -> None:
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=6)
        root = Path(start.directory)
        ready = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1"))
        self.assertEqual((ready.phase, ready.remaining_model_calls), ("gate_b", 0))
        self.assertIsNotNone(ready.current_candidate.review_sha256)
        with self.assertRaisesRegex(ValueError, "模型额度已用尽"):
            advance_workflow(root, GateBDecision(action="reroute", route="code_structure", reason="再试"))
        done = advance_workflow(root, GateBDecision(action="accept", candidate_id=ready.current_candidate.id, expected_revision=ready.revision))
        self.assertEqual((done.phase, done.request_attempts), ("completed", ready.request_attempts))
        self.assertEqual((root / done.delivery_path / "preview.png").read_bytes(), (root / ready.current_candidate.preview_path).read_bytes())

    def test_old_budget_stop_keeps_its_history_until_explicit_verified_delivery(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        reason = "Global token budget cannot fund another model request"
        blocked = _save(
            ready.model_copy(
                update={
                    "phase": "blocked",
                    "revision": ready.revision + 1,
                    "remaining_output_tokens": 0,
                    "budget_stop": reason,
                    "reason": reason,
                }
            )
        )
        self.assertEqual(read_workflow(root), blocked)
        action = GateBDecision(action="accept", candidate_id=ready.current_candidate.id, expected_revision=blocked.revision)
        source = root / ready.current_candidate.code_path
        original = source.read_bytes()
        source.write_bytes(original + b"// tampered")
        with self.assertRaises(ValueError):
            advance_workflow(root, action)
        self.assertFalse((root / "delivery").exists())
        source.write_bytes(original)
        done = advance_workflow(root, action)
        self.assertEqual((done.phase, done.remaining_output_tokens, done.request_attempts), ("completed", 0, ready.request_attempts))

    def test_archived_reviewed_scene_is_not_reopened_by_budget_recovery(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        reason = "Global token budget cannot fund another model request"
        _save(ready.model_copy(update={"remaining_output_tokens": 0, "budget_stop": reason}))
        archived = advance_workflow(root, GateBDecision(action="archive", reason=reason))
        self.assertEqual(read_workflow(root).phase, "blocked")
        self.assertEqual(archived.reason, reason)

    def test_low_comparison_budget_keeps_gate_a_available_for_a_single_plan(self) -> None:
        decision = GateADecision.model_validate(
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
        )
        for remaining in (3, 4, 5):
            with self.subTest(remaining=remaining):
                start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=remaining + 3)
                root = Path(start.directory)
                with self.assertRaisesRegex(ValueError, "至少需要 6 次"):
                    advance_workflow(root, decision)
                self.assertEqual(read_workflow(root), start)
                self.assertEqual(list(root.glob("criteria-frozen-*.json")), [])
                single = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1"))
                self.assertEqual(single.current_candidate.verdict, "no_major_issue_observed")

        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=9)
        with (
            patch("shader_deep.workflows.generation_comparison._run_session", side_effect=self.compared_render),
            patch("shader_deep.workflows.generation_comparison.build_model", return_value=SimpleNamespace(model_name="offline")),
        ):
            full = advance_workflow(Path(start.directory), decision)
        self.assertEqual((full.remaining_model_calls, len(full.comparison_candidate_ids)), (0, 2))
        self.assertEqual(full.phase, "gate_a")
        root = Path(full.directory)
        with self.assertRaisesRegex(ValueError, "选择|归档"):
            advance_workflow(root, GateADecision(action="replan"))
        chosen = full.comparison_candidate_ids[1]
        ready = advance_workflow(root, GateADecision(action="select_comparison", candidate_id=chosen))
        self.assertEqual((ready.phase, ready.current_candidate.id, ready.remaining_model_calls), ("gate_b", chosen, 0))
        self.assertEqual(ready.request_attempts, full.request_attempts)
        final = advance_workflow(root, GateBDecision(action="accept", candidate_id=chosen, reason="确认流程交付"))
        self.assertEqual(final.phase, "completed")
        self.assertEqual(final.request_attempts, full.request_attempts)
        self.assertEqual((root / final.delivery_path / "preview.png").read_bytes(), (root / ready.current_candidate.preview_path).read_bytes())

    def test_exhausted_comparison_keeps_choices_available_in_both_entry_points(self) -> None:
        compare = GateADecision.model_validate(
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
        )
        self.enterContext(patch("shader_deep.studio._ROOT", self.root))
        self.enterContext(tracing_context(enabled=False))
        for action in ("select_comparison", "archive"):
            with self.subTest(action=action):
                start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "workflows", max_model_calls=9)
                root = Path(start.directory)
                with (
                    patch("shader_deep.workflows.generation_comparison._run_session", side_effect=self.compared_render),
                    patch("shader_deep.workflows.generation_comparison.build_model", return_value=SimpleNamespace(model_name="offline")),
                ):
                    waiting = advance_workflow(root, compare)
                self.assertEqual((waiting.phase, waiting.remaining_model_calls, len(waiting.comparison_candidate_ids)), ("gate_a", 0, 2))
                snapshot = (root / "workflow.json").read_bytes()
                command = {"operation": {"action": "advance", "run_id": root.name}}
                rejected = GateADecision(action="generate_scene", sketch_id="S1", expected_revision=waiting.revision)
                with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate:
                    with self.assertRaisesRegex(ValueError, "选择已评审整图或归档"):
                        advance_workflow(root, rejected)
                    with self.assertRaisesRegex(ValueError, "选择已评审整图或归档"):
                        studio_graph.invoke({"operation": {**command["operation"], "decision": rejected.model_dump(exclude_unset=True)}})
                    self.assertEqual((root / "workflow.json").read_bytes(), snapshot)
                    chosen = waiting.comparison_candidate_ids[1]
                    decision = {"action": action, "expected_revision": waiting.revision}
                    if action == "select_comparison":
                        decision["candidate_id"] = chosen
                    studio_graph.invoke({"operation": {**command["operation"], "decision": decision}})
                    generate.assert_not_called()
                result = read_workflow(root)
                self.assertEqual(result.request_attempts, waiting.request_attempts)
                if action == "select_comparison":
                    self.assertEqual((result.phase, result.current_candidate.id), ("gate_b", chosen))
                else:
                    self.assertEqual(result.phase, "blocked")
                    self.assertEqual(result.comparison_candidate_ids, waiting.comparison_candidate_ids)

    def test_interrupted_switch_to_a_new_plan_cannot_deliver_the_previous_candidate(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        previous = ready.current_candidate
        advance_workflow(root, GateBDecision(action="reroute", route="planning_limit", reason="改用备选方法"))
        with (
            patch("shader_deep.workflows.optimization_workflow.entry._start_generation", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1", alternative_index=0))
        switched = read_workflow(root)
        self.assertEqual((switched.phase, switched.alternative_index, switched.current_candidate), ("gate_b", 0, None))
        with self.assertRaises(ValueError):
            advance_workflow(root, GateBDecision(action="accept", candidate_id=previous.id))
        # 已落盘的旧版中断快照仍可能指向上一方案, 即使同时提供正确的状态版本和候选 ID 也不能交付.
        legacy = _save(switched.model_copy(update={"current_candidate": previous}))
        with self.assertRaises(ValueError):
            advance_workflow(root, GateBDecision(action="accept", expected_revision=legacy.revision, candidate_id=previous.id))
        self.assertFalse((root / "delivery").exists())
        restored = advance_workflow(root, GateBDecision(action="rollback", candidate_id=previous.id))
        self.assertEqual(restored.planning_path, previous.planning_path)
        self.assertEqual(advance_workflow(root, GateBDecision(action="accept", candidate_id=previous.id)).phase, "completed")

    def test_retry_diagnosis_uses_existing_review_and_stops_at_manual_gate(self) -> None:
        def mismatch(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            finding = CheckFinding(region="圆内", reference_observation="暗", rendered_observation="亮", severity="major", impact="颜色方向相反")
            answers = tuple(
                CheckAnswer(check_id=row.check_id, rationale="已对照双图", findings=(finding,) if i == 0 else ())
                for i, row in enumerate(session.checks)
            )
            session.finish("候选需要修订", answers=answers)

        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=mismatch))
        ready = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        root = Path(ready.directory)
        target = "shader_deep.workflows.optimization_workflow.candidates.run_prepared_diagnosis"
        with patch(target, side_effect=ValueError("归因未覆盖问题")):
            failed = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1"))
        candidate = failed.current_candidate
        self.assertEqual((failed.phase, candidate.diagnosis_path), ("gate_b", None))
        package = read_review_package(root / candidate.review_path)
        issue = package.report.action_summary.major_issues[0]
        item = FindingDiagnosis(issue_id=issue.id, source_ref="F8", route="code_structure", evidence=("同区域差异",), target="核对圆盘颜色")
        proposal = RevisionProposal(review_sha256=package.content_sha256, items=(item,), protected_regions=(), model_calls=1)
        decision = GateBDecision(action="retry_diagnosis", candidate_id=candidate.id, expected_revision=failed.revision)
        plan_path = root / candidate.planning_path
        original_path = root / "original-planning"
        shutil.move(plan_path, original_path)
        original = read_planning_package(original_path)
        report = original.report
        replacement = report.sketches[0].model_copy(update={"name": "同一观察上的不同方案"})
        write_planning_package(plan_path, original.source, report.model_copy(update={"sketches": (replacement, *report.sketches[1:])}))
        with patch("shader_deep.workflows.diagnosis._request") as model, self.assertRaisesRegex(ValueError, "规划包版本已改变"):
            advance_workflow(root, decision)
        model.assert_not_called()
        unchanged = read_workflow(root)
        self.assertEqual(unchanged.remaining_model_calls, failed.remaining_model_calls)
        self.assertEqual(unchanged.request_attempts, failed.request_attempts)
        self.assertEqual(unchanged, failed)
        shutil.rmtree(plan_path)
        shutil.move(original_path, plan_path)
        with patch(target, return_value=proposal):
            repaired = advance_workflow(root, decision)
        self.assertEqual((repaired.round, repaired.remaining_model_calls), (failed.round, failed.remaining_model_calls - 1))
        self.assertEqual((repaired.current_candidate.id, repaired.current_candidate.review_sha256), (candidate.id, package.content_sha256))
        self.assertTrue((root / repaired.current_candidate.diagnosis_path).is_file())
        with self.assertRaisesRegex(ValueError, "缺少归因"):
            advance_workflow(root, GateBDecision(action="retry_diagnosis", candidate_id=candidate.id))

    def test_retry_review_uses_the_same_candidate_frame_criteria_and_remaining_budget(self) -> None:
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", time=2.5, max_rounds=1)
        root = Path(start.directory)

        def interrupted(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            msg = "temporary review failure"
            raise RuntimeError(msg)

        with patch("shader_deep.workflows.review.entry._invoke", side_effect=interrupted):
            failed = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1"))
        original = failed.current_candidate
        self.assertIsNone(original.review_path)
        self.assertIn("temporary review failure", failed.reason)
        retry = GateBDecision(action="retry_review", candidate_id=original.id, expected_revision=failed.revision)
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generation:
            reviewed = advance_workflow(root, retry)
        generation.assert_not_called()
        current = reviewed.current_candidate
        self.assertEqual((current.id, current.time, current.preview_sha256), (original.id, 2.5, original.preview_sha256))
        report = read_review_package(root / current.review_path)
        self.assertEqual(report.source.workflow_criteria.criteria_sha256, original.criteria_sha256)
        self.assertEqual(report.source.request.conditions.rendered_time, current.time)
        self.assertEqual((reviewed.remaining_model_calls, reviewed.round, reviewed.reason), (failed.remaining_model_calls - 1, 1, None))
        with self.assertRaisesRegex(ValueError, "缺少正式评审"):
            advance_workflow(root, GateBDecision(action="retry_review", candidate_id=original.id))
        self.assertEqual(read_workflow(root), reviewed)
        self.assertEqual(advance_workflow(root, GateBDecision(action="accept", candidate_id=current.id)).phase, "completed")

    def test_explicit_numeric_parameters_require_manual_numeric_route_and_valid_specs(self) -> None:
        for action, route in (("accept", None), ("revise", None), ("reroute", "code_structure")):
            with self.subTest(action=action, route=route), self.assertRaisesRegex(ValidationError, "显式参数仅用于人工改派数值调参"):
                GateBDecision(action=action, route=route, reason="检查后圆亮度", parameter_names=("u_gain",))
        ready = self.generate_one()
        root = Path(ready.directory)
        decision = GateBDecision(action="reroute", route="numeric_tuning", reason="检查后圆亮度", parameter_names=("u_missing",))
        with self.assertRaisesRegex(ValueError, "候选未声明参数: u_missing"):
            advance_workflow(root, decision)
        self.assertEqual(read_workflow(root), ready)

    def test_gate_b_numeric_reroute_ignores_replacement_reference_and_baseline_files_after_capture(self) -> None:
        ready = self.generate_one()
        root, candidate = Path(ready.directory), ready.current_candidate
        self.assertIsNotNone(candidate)
        replacement = self.root / "matching-baseline.png"
        pixel = bytes((191, 191, 191, 255))
        with Image.new("RGBA", (32, 24), tuple(pixel)) as image:
            image.save(replacement)
        png = replacement.read_bytes()

        def read_regions(_uniforms: object, regions: Sequence[RegionBox], **_kwargs: object) -> tuple[bytes, ...]:
            return tuple(pixel * (right - left) * (bottom - top) for left, top, right, bottom in regions)

        def optimization_session(glsl: str, width: int, height: int, time: float, *, uniforms: object) -> object:
            self.assertEqual((glsl, width, height, time, uniforms), (_CODE, 32, 24, candidate.time, {"u_gain": 0.75}))
            return nullcontext(SimpleNamespace(read_regions=read_regions, render=lambda _uniforms: png))

        def replace_inputs() -> object:
            (root / ready.reference_path).write_bytes(png)
            (root / candidate.preview_path).write_bytes(png)
            (root / candidate.code_path).write_bytes(b"replaced")
            (root / candidate.render_record_path).write_bytes(b"replaced")
            return nullcontext(SimpleNamespace(optimization_session=optimization_session))

        decision = GateBDecision(action="reroute", route="numeric_tuning", reason="检查后圆亮度", parameter_names=("u_gain",))
        with patch("shader_deep.workflows.numeric_revision.WebGL2Renderer", side_effect=replace_inputs):
            result = advance_workflow(root, decision)
        self.assertEqual(result.optimization["status"], "structure_bottleneck")
        self.assertGreater(result.optimization["start_error"], 0.01)
        self.assertEqual(result.current_candidate, candidate)

    def test_observation_reroute_requests_existing_observation_ids(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        decision = GateBDecision(action="reroute", route="observation_error", reason="复核整图要求", disputed_ids=("user_requirement",))
        with self.assertRaisesRegex(ValueError, "disputed_ids.*E/F/R"):
            advance_workflow(root, decision)
        self.assertEqual(read_workflow(root), ready)

    def test_gate_comparison_reuses_only_snippets_common_to_both_choices(self) -> None:
        package = read_planning_package(self.fixture)
        probes = tuple(RiskProbe(target_ids=(ref,), reason="局部方法需要验证", context_mode="isolated_solid") for ref in ("F8", "R9"))
        sketch = package.report.sketches[0].model_copy(update={"risk_probes": probes})
        self.fixture = write_planning_package(
            self.root / "probes-for-comparison", package.source, package.report.model_copy(update={"sketches": (sketch,)})
        )
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", time=1.5, max_rounds=5)
        root = Path(start.directory)
        selections = [{"probe_id": index, "target_region": {"left": 0, "top": 0, "right": 8, "bottom": 8}} for index in range(2)]
        choice = GateADecision.model_validate({"action": "run_probe", "sketch_id": "S1", "probes": selections})
        advance_workflow(root, choice)
        advance_workflow(root, GateBDecision(action="accept"))
        scene = advance_workflow(root, GateBDecision(action="accept"))
        self.assertEqual(len(scene.verified_probes), 2)
        gate = advance_workflow(root, GateBDecision(action="reroute", route="planning_limit", reason="比较替代方法的整图效果"))
        self.assertEqual(gate.phase, "gate_a")

        selection = GateADecision.model_validate(
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
        )
        with (
            patch("shader_deep.workflows.generation_comparison._run_session", side_effect=self.compared_render) as calls,
            patch("shader_deep.workflows.generation_comparison.build_model", return_value=SimpleNamespace(model_name="offline")),
        ):
            compared = advance_workflow(root, selection)
        self.assertEqual(len(compared.comparison_candidate_ids), 2)
        self.assertEqual(calls.call_count, 2)
        for invocation in calls.call_args_list:
            (snippet,) = invocation.kwargs["inputs"].verified_snippets
            self.assertEqual(json.loads(snippet.metadata_json)["binding"]["target_ids"], ["F8"])

    def test_token_exhaustion_preserves_the_reviewed_sibling_from_a_parallel_comparison(self) -> None:
        def render(
            state: object, task: str, root: Path, options: object, *, run_dir: Path, inputs: CapturedPlanningInputs, **_kwargs: object
        ) -> GenerationOutcome:
            if inputs.binding.alternative is not None:
                model = workflow_model(FakeListChatModel(responses=["只返回一次"]))
                model.invoke("预留并用尽剩余输出")
                model.invoke("此请求必须被账本拦截")
            return self.compared_render(state, task, root, options, run_dir=run_dir)

        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_output_tokens=1)
        root = Path(start.directory)
        decision = GateADecision.model_validate(
            {"action": "compare_plans", "sketch_id": "S1", "comparison_plan": {"sketch_id": "S1", "alternative_index": 0}}
        )
        with (
            patch("shader_deep.workflows.generation_comparison._run_session", side_effect=render),
            patch("shader_deep.workflows.generation_comparison.build_model", return_value=SimpleNamespace(model_name="offline")),
        ):
            advance_workflow(root, decision)
        archived = read_workflow(root)
        self.assertEqual((archived.phase, archived.remaining_output_tokens, archived.request_attempts), ("gate_a", 0, 1))
        self.assertEqual(archived.comparison_candidate_ids, (archived.best_candidate.id,))
        record = json.loads((root / archived.comparison_path).read_bytes())
        self.assertIn("ModelBudgetExhaustedError", record["items"][1]["error"])
        best = archived.best_candidate
        self.assertEqual(read_review_package(root / best.review_path).content_sha256, best.review_sha256)
        self.assertEqual(read_history_json(root, archived.vista_history_record)["best_candidate"], best.id)
        with self.assertRaisesRegex(ValueError, "reviewed candidate"):
            advance_workflow(root, GateADecision(action="select_comparison", candidate_id="failed-alternative"))
        ready = advance_workflow(root, GateADecision(action="select_comparison", candidate_id=best.id))
        self.assertEqual(ready.phase, "gate_b")
        final = advance_workflow(root, GateBDecision(action="accept", candidate_id=best.id, reason="接受已评审整图"))
        self.assertEqual((final.phase, final.request_attempts), ("completed", 1))

    def test_explicit_scene_stop_archives_its_reason_while_a_render_limit_returns_to_gate_b(self) -> None:
        for reason, phase in (("blocked", "blocked"), ("attempt_limit", "gate_b")):
            with self.subTest(reason=reason):
                start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
                directory = create_run_directory(Path(start.directory) / "generation")
                board = new_blackboard()
                if reason == "blocked":
                    record = ResultRecord(
                        id=f"{directory.name}-blocked", task_id="G1", status="blocked", summary="缺少必需的背景", recommendation="provide_input"
                    )
                    board["results"][record.id] = record
                outcome = GenerationOutcome(state=board, run_dir=directory, selected_candidate=None, stop_reason=reason, attempts=1, model_calls=1)
                with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", return_value=outcome):
                    state = advance_workflow(Path(start.directory), GateADecision(action="generate_scene", sketch_id="S1"))
                self.assertEqual(state.phase, phase)
                self.assertIn(reason, state.reason)
                if reason == "blocked":
                    self.assertIn("缺少必需的背景", state.reason)
                    self.assertIn("provide_input", state.reason)

    def test_technical_generation_stop_waits_for_manual_action_without_selecting_a_trial(self) -> None:
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        directory = create_run_directory(Path(start.directory) / "generation")
        board = new_blackboard()
        result = ResultRecord(id=f"{directory.name}-blocked", task_id="G1", status="blocked", summary="生成回复被截断")
        board["results"][result.id] = result
        outcome = GenerationOutcome(
            state=board,
            run_dir=directory,
            selected_candidate=None,
            stop_reason="blocked",
            technical_stop_cause="output_limit",
            attempts=0,
            model_calls=1,
        )
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", return_value=outcome) as generate:
            state = advance_workflow(Path(start.directory), GateADecision(action="generate_scene", sketch_id="S1"))
        generate.assert_called_once()
        self.assertEqual(state.phase, "gate_b")
        self.assertIsNone(state.current_candidate)
        self.assertIn(str(directory.relative_to(start.directory) / "run.json"), state.reason)
        self.assertIn("被截断", state.reason)
        self.assertNotIn("try_another_scheme", state.reason)
        self.assertEqual(state.remaining_model_calls, start.remaining_model_calls - 1)

    def test_retry_criteria_reuses_only_valid_unfrozen_packages_and_remaining_budget(self) -> None:
        request = read_planning_package(self.fixture).source.request
        with self.assertRaises(ValidationError) as rejected:
            SceneCriteriaDraft.model_validate({})
        retry = GateADecision(action="retry_criteria")
        for budget in (3, 10):
            with self.subTest(budget=budget):
                with patch("shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria", side_effect=rejected.exception):
                    state = start_workflow(self.reference, request, output_dir=self.root / "runs", max_model_calls=budget)
                root = Path(state.directory)
                prior_trace = (root / "workflow-trace.jsonl").read_bytes()
                self.assertEqual(state.phase, "blocked")
                if not state.remaining_model_calls:
                    with self.assertRaisesRegex(ValueError, "remaining budget"):
                        advance_workflow(root, retry)
                    self.assertEqual(read_workflow(root), state)
                    continue
                draft = scene_task().model_copy(update={"requirements": request})
                with patch("shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria", return_value=draft) as organizer:
                    ready = advance_workflow(root, retry)
                organizer.assert_called_once()
                self.assertEqual((ready.phase, ready.reason, ready.remaining_model_calls), ("gate_a", None, budget - 4))
                self.assertEqual(
                    (ready.observation_versions, ready.planning_path, ready.round), (state.observation_versions, state.planning_path, state.round)
                )
                self.assertTrue((root / "workflow-trace.jsonl").read_bytes().startswith(prior_trace))
                archived = advance_workflow(root, GateADecision(action="archive", reason=state.reason))
                with self.assertRaisesRegex(ValueError, "unfrozen criteria.*invalid model output"):
                    advance_workflow(root, retry)
                self.assertEqual(archived, read_workflow(root))

    def test_gate_a_redraft_keeps_the_published_version_until_the_reasoned_replacement_succeeds(self) -> None:
        request = read_planning_package(self.fixture).source.request
        draft = scene_task().model_copy(update={"requirements": request})
        generator = "shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria"
        with patch(generator, return_value=draft):
            state = start_workflow(self.reference, request, output_dir=self.root / "runs", max_model_calls=10)
        root = Path(state.directory)
        original = (root / state.criteria_path).read_bytes()
        with self.assertRaisesRegex(ValueError, "explicit reason"):
            advance_workflow(root, GateADecision(action="retry_criteria"))
        reason = "每项检查只有一个字, 无法据此验收"
        choice = GateADecision(action="retry_criteria", reason=reason)
        with patch(generator, side_effect=ValueError("无效标准")):
            failed = advance_workflow(root, choice)
        self.assertEqual((failed.phase, failed.criteria_path), ("gate_a", state.criteria_path))
        self.assertIn("无效标准", failed.reason)
        replacement = draft.model_copy(update={"target": "依照实测区域检查整图"})
        with patch(generator, return_value=replacement) as organizer:
            ready = advance_workflow(root, choice)
        self.assertEqual(organizer.call_args.kwargs["redraft_reason"], reason)
        self.assertEqual((ready.phase, ready.reason, ready.round, ready.remaining_model_calls), ("gate_a", None, 0, state.remaining_model_calls - 2))
        self.assertEqual(state.observation_versions, ready.observation_versions)
        self.assertEqual(state.planning_path, ready.planning_path)
        self.assertIsNone(ready.frozen_criteria_path)
        self.assertNotEqual(state.criteria_path, ready.criteria_path)
        self.assertEqual((root / state.criteria_path).read_bytes(), original)
        self.assertEqual(json.loads((root / ready.criteria_path).read_bytes()), replacement.model_dump(mode="json"))
        trace = [json.loads(line) for line in (root / "workflow-trace.jsonl").read_text().splitlines()]
        self.assertEqual(
            [row["stage"] for row in trace if row["event"] == "stage_start"], ["analysis", "planning", "criteria", "criteria", "criteria"]
        )
        self.assertEqual(
            (trace[-1]["event"], trace[-1]["previous_draft"], trace[-1]["new_draft"], trace[-1]["reason"]),
            ("criteria_redrafted", state.criteria_path, ready.criteria_path, reason),
        )

    def test_gate_a_redraft_rejects_a_plan_bound_to_another_request_before_spending_budget(self) -> None:
        request = read_planning_package(self.fixture).source.request
        draft = scene_task().model_copy(update={"requirements": request})
        generator = "shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria"
        with patch(generator, return_value=draft):
            state = start_workflow(self.reference, request, output_dir=self.root / "runs", max_model_calls=10)
        root = Path(state.directory)
        plan_path = root / state.planning_path
        original = root / "original-plan"
        shutil.move(plan_path, original)
        plan = read_planning_package(original)
        other_request = replace(plan.source, request="不同的用户请求")
        write_planning_package(plan_path, other_request, plan.report)
        choice = GateADecision(action="retry_criteria", reason="加入明确的验收描述")
        with patch(generator) as organize, self.assertRaisesRegex(ValueError, "original reference, observation and planning package"):
            advance_workflow(root, choice)
        organize.assert_not_called()
        self.assertEqual(read_workflow(root), state)

    def test_criteria_retry_recovers_invalid_model_sources_and_regions(self) -> None:
        request = read_planning_package(self.fixture).source.request
        valid = scene_task().model_copy(update={"requirements": request})
        invalid_source = {"dimensions": scene_task(source="F99").model_dump(mode="json")["dimensions"]}
        valid_output = {"dimensions": valid.model_dump(mode="json")["dimensions"]}
        invalid_region = {
            **valid_output,
            "required_regions": [
                {
                    "dimension": "color",
                    "check": "保留后圆的渐变",
                    "region": {"left": 0, "top": 0, "right": 33, "bottom": 8},
                }
            ],
        }
        organizer = "shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria"
        for invalid, legacy in ((invalid_source, False), (invalid_region, False), (invalid_source, True), (invalid_region, True)):
            with self.subTest(invalid=invalid, legacy=legacy), patch(organizer, side_effect=draft_scene_review_criteria):
                model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", invalid), call("SceneCriteriaDraft", valid_output)])
                blocked = start_workflow(self.reference, request, output_dir=self.root / "runs", max_model_calls=10, model=model)
                self.assertEqual((blocked.phase, blocked.criteria_path), ("blocked", None))
                root = Path(blocked.directory)
                trace_path = root / "workflow-trace.jsonl"
                trace = [json.loads(line) for line in trace_path.read_text().splitlines()]
                self.assertTrue(trace[-2]["invalid_output"])
                if legacy:
                    trace[-2]["invalid_output"] = False
                    trace_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in trace))
                ready = advance_workflow(root, GateADecision(action="retry_criteria"), model=model)
                self.assertEqual(
                    (ready.phase, ready.planning_path, ready.observation_path), ("gate_a", blocked.planning_path, blocked.observation_path)
                )
                self.assertEqual(ready.remaining_model_calls, blocked.remaining_model_calls - 1)
                self.assertEqual(json.loads((root / ready.criteria_path).read_bytes()), valid.model_dump(mode="json"))
                self.assertEqual(len(model.requests), 2)

    def test_criteria_retry_does_not_recover_unrelated_value_errors(self) -> None:
        organizer = "shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria"
        with patch(organizer, side_effect=ValueError("固定参考图身份变化")):
            blocked = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=10)
        self.assertEqual(blocked.phase, "blocked")
        root = Path(blocked.directory)
        with self.assertRaisesRegex(ValueError, "invalid model output"):
            advance_workflow(root, GateADecision(action="retry_criteria"))
        self.assertEqual(read_workflow(root), blocked)

    def test_only_human_acceptance_publishes_the_parameterized_and_baked_shader(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        self.assertIsNone(ready.delivery_path)
        self.assertEqual(ready.current_candidate, ready.best_candidate)
        with self.assertRaisesRegex(ValueError, "state changed"):
            advance_workflow(root, GateBDecision(action="accept", expected_revision=0))
        accepted = advance_workflow(root, GateBDecision(action="accept", expected_revision=ready.revision))
        self.assertEqual(accepted.phase, "completed")
        self.assertEqual(accepted.delivery_path, "delivery")
        delivery = root / "delivery"
        names = {"shader.glsl", "preview.png", "shader.baked.glsl", "uniforms.json", "acceptance.json"}
        self.assertEqual({path.name for path in delivery.iterdir()}, names)
        self.assertIn("uniform float u_gain", (delivery / "shader.glsl").read_text(encoding="utf-8"))
        self.assertIn("const float u_gain = 0.75", (delivery / "shader.baked.glsl").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((delivery / "uniforms.json").read_bytes()), {"u_gain": 0.75})
        history = read_history_json(root, accepted.vista_history_record)
        self.assertEqual(history["best_candidate"], accepted.best_candidate.id)
        self.assertEqual(read_history_json(root, history["previous"])["phase"], "gate_b")
        image, shader, render = read_image(root / "vista", accepted.best_candidate.vista_record)
        self.assertEqual((image, shader), ((delivery / "preview.png").read_bytes(), (delivery / "shader.glsl").read_bytes()))
        acceptance = json.loads((delivery / "acceptance.json").read_text())
        replay = acceptance["render"]
        self.assertEqual(
            acceptance,
            {
                "candidate_id": accepted.best_candidate.id,
                "review_sha256": accepted.best_candidate.review_sha256,
                "reason": None,
                "render": {
                    "shader": "shader.glsl",
                    "uniforms": "uniforms.json",
                    "width": ready.width,
                    "height": ready.height,
                    "time": render["time"],
                },
            },
        )
        self.assertEqual((delivery / replay["shader"]).read_bytes(), shader)
        self.assertEqual(json.loads((delivery / replay["uniforms"]).read_text()), render["uniforms"])
        self.assertEqual(render, {"time": 0.0, "uniforms": {"u_gain": 0.75}})
        review = read_history_json(root, accepted.best_candidate.vista_review_record)
        self.assertEqual(review["verdict"], "no_major_issue_observed")

    def _generate_unparameterized_scene(self) -> WorkflowState:
        def generate_unparameterized(_plan: Path, *, options: GenerationOptions, **_kwargs: object) -> GenerationOutcome:
            directory = create_run_directory(options.output_dir)
            code, preview = directory / "shader.glsl", directory / "candidate.png"
            code.write_bytes(_UNPARAMETERIZED_CODE)
            shutil.copyfile(self.reference, preview)
            return GenerationOutcome(
                state=new_blackboard(),
                run_dir=directory,
                selected_candidate=CandidateRecord(id="C1", task_id="G1", code_path=str(code), preview_path=str(preview)),
                stop_reason="completed",
                attempts=1,
                model_calls=2,
            )

        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=generate_unparameterized):
            initial = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", time=1.25)
            return advance_workflow(Path(initial.directory), GateADecision(action="generate_scene", sketch_id="S1"))

    def test_unparameterized_delivery_preserves_original_source_bytes_and_frame(self) -> None:
        ready = self._generate_unparameterized_scene()
        root = Path(ready.directory)
        accepted = advance_workflow(root, GateBDecision(action="accept", expected_revision=ready.revision))
        self.assertEqual(accepted.phase, "completed")
        delivery = root / "delivery"
        self.assertEqual((delivery / "shader.glsl").read_bytes(), _UNPARAMETERIZED_CODE)
        self.assertEqual(json.loads((delivery / "uniforms.json").read_bytes()), {})
        self.assertEqual(json.loads((delivery / "acceptance.json").read_bytes())["render"]["time"], 1.25)

    def test_unparameterized_delivery_rejects_a_frame_that_differs_from_the_formal_review(self) -> None:
        ready = self._generate_unparameterized_scene()
        root = Path(ready.directory)
        candidate = ready.current_candidate
        self.assertIsNone(candidate.render_record_path)
        review = read_review_package(root / candidate.review_path)
        self.assertEqual(review.source.request.conditions.rendered_time, 1.25)
        # 模拟没有 VISTA 帧索引的旧候选, 确保由正式评审独立核对实际帧.
        changed = candidate.model_copy(update={"time": 3.0, "vista_record": None})
        mismatched = _save(ready.model_copy(update={"current_candidate": changed, "best_candidate": changed, "candidates": (changed,)}))

        with self.assertRaisesRegex(ValueError, "实际时刻与正式评审不一致"):
            advance_workflow(root, GateBDecision(action="accept"))
        self.assertFalse((root / "delivery").exists())
        self.assertEqual(read_workflow(root), mismatched)

    def test_unparameterized_delivery_accepts_a_legacy_review_without_a_recorded_frame_time(self) -> None:
        with patch(
            "shader_deep.workflows.optimization_workflow.candidates.run_workflow_review",
            side_effect=lambda *args, **kwargs: run_workflow_review(*args, **{**kwargs, "rendered_time": None}),
        ):
            ready = self._generate_unparameterized_scene()
        root = Path(ready.directory)
        candidate = ready.current_candidate
        review = read_review_package(root / candidate.review_path)
        self.assertIsNone(review.source.request.conditions.rendered_time)
        self.assertEqual(advance_workflow(root, GateBDecision(action="accept")).phase, "completed")

    def test_failed_staging_write_keeps_delivery_invisible_and_can_be_retried(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        decision = GateBDecision(action="accept", expected_revision=ready.revision)
        write_bytes = Path.write_bytes

        def fail_bake(path: Path, content: bytes) -> int:
            if path.parent.name.startswith(".delivery-") and path.name == "shader.baked.glsl":
                self.assertFalse((root / "delivery").exists())
                self.assertTrue((path.parent / "shader.glsl").is_file())
                msg = "中断临时写入"
                raise OSError(msg)
            return write_bytes(path, content)

        with patch.object(Path, "write_bytes", autospec=True, side_effect=fail_bake), self.assertRaisesRegex(OSError, "中断临时写入"):
            advance_workflow(root, decision)
        self.assertFalse((root / "delivery").exists())
        self.assertFalse(list(root.glob(".delivery-*")))
        self.assertEqual(read_workflow(root), ready)
        self.assertEqual(advance_workflow(root, decision).phase, "completed")

    def test_retry_after_publish_and_failed_state_save_reuses_only_the_same_delivery(self) -> None:
        first = self.generate_one()
        root = Path(first.directory)
        ready = advance_workflow(root, GateBDecision(action="reroute", route="code_structure", reason="再试一次整图结构"))
        self.assertNotEqual(ready.current_candidate.id, first.current_candidate.id)
        decision = GateBDecision(action="accept", reason="照当前评审结果交付", expected_revision=ready.revision)
        with (
            patch("shader_deep.workflows.optimization_workflow.stages._save", side_effect=OSError("中断状态写入")),
            self.assertRaisesRegex(OSError, "中断状态写入"),
        ):
            advance_workflow(root, decision)
        self.assertEqual(read_workflow(root), ready)

        delivery = root / "delivery"
        published = {path: (path.stat(), path.read_bytes()) for path in delivery.iterdir()}
        self.assertEqual(len(published), 5)
        with self.assertRaisesRegex(ValueError, "acceptance.json.*冲突"):
            advance_workflow(root, GateBDecision(action="accept", reason="改写接受理由", expected_revision=ready.revision))
        with self.assertRaisesRegex(ValueError, "Restore the selected candidate"):
            advance_workflow(root, GateBDecision(action="accept", candidate_id=first.current_candidate.id, reason=decision.reason))
        for action in ("archive", "rollback", "revise", "retry_review"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "retry the original acceptance"):
                advance_workflow(root, GateBDecision(action=action, expected_revision=ready.revision))
        self.assertEqual(read_workflow(root), ready)

        completed = advance_workflow(root, decision)
        self.assertEqual((completed.phase, completed.delivery_path, completed.reason), ("completed", "delivery", decision.reason))
        for path, (metadata, content) in published.items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (metadata.st_ino, metadata.st_mtime_ns))

    def test_delivery_rejects_existing_partial_or_redirected_destination(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        delivery = root / "delivery"
        decision = GateBDecision(action="accept", expected_revision=ready.revision)

        other = self.root / "other-delivery"
        delivery.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "交付目录"):
            advance_workflow(root, decision)
        self.assertTrue(delivery.is_symlink())
        self.assertFalse(other.exists())
        delivery.unlink()

        delivery.mkdir()
        partial = delivery / "shader.glsl"
        partial.write_bytes(b"existing shader")
        with self.assertRaisesRegex(ValueError, "交付目录"):
            advance_workflow(root, decision)
        self.assertEqual(partial.read_bytes(), b"existing shader")
        self.assertEqual(set(delivery.iterdir()), {partial})
        self.assertEqual(read_workflow(root), ready)

    def test_delivery_retry_rejects_changed_files_and_links_even_with_the_same_contents(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        decision = GateBDecision(action="accept", expected_revision=ready.revision)
        with patch("shader_deep.workflows.optimization_workflow.stages._save", side_effect=OSError), self.assertRaises(OSError):
            advance_workflow(root, decision)

        preview = root / "delivery" / "preview.png"
        content = preview.read_bytes()
        preview.write_bytes(content[:-1] + bytes((content[-1] ^ 1,)))
        with self.assertRaisesRegex(ValueError, "preview.png.*冲突"):
            advance_workflow(root, decision)

        backup = self.root / "original-preview.png"
        backup.write_bytes(content)
        preview.unlink()
        preview.symlink_to(backup)
        with self.assertRaisesRegex(ValueError, "preview.png.*冲突"):
            advance_workflow(root, decision)
        self.assertTrue(preview.is_symlink())
        self.assertEqual(backup.read_bytes(), content)
        self.assertEqual(read_workflow(root), ready)

    def test_tampered_parameter_record_cannot_be_accepted(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        candidate = ready.current_candidate
        if candidate is None or candidate.render_record_path is None:
            self.fail("expected a candidate with parameters")
        parameter_file = root / candidate.render_record_path
        payload = json.loads(parameter_file.read_bytes())
        payload["render"]["uniforms"]["u_gain"] = 0.5
        write_snapshot(parameter_file, payload)
        with self.assertRaisesRegex(ValueError, "candidate sidecar has changed"):
            advance_workflow(root, GateBDecision(action="accept"))
        self.assertIsNone(read_workflow(root).delivery_path)

    def test_delivery_rejects_a_frame_that_differs_from_the_parameter_record(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        candidate = ready.current_candidate
        parameters = (root / candidate.render_record_path).read_bytes()
        self.assertEqual(json.loads(parameters)["render"]["time"], candidate.time)
        # 保留 sidecar 与其摘要, 用无 VISTA 帧索引的旧候选触发实际时刻比对.
        changed = candidate.model_copy(update={"time": 3.0, "vista_record": None})
        mismatched = _save(ready.model_copy(update={"current_candidate": changed, "best_candidate": changed, "candidates": (changed,)}))

        with self.assertRaisesRegex(ValueError, "参数记录的实际时刻与指定帧不一致"):
            advance_workflow(root, GateBDecision(action="accept"))
        self.assertFalse((root / "delivery").exists())
        self.assertEqual(read_workflow(root), mismatched)

    def test_planning_automatically_rechecks_an_observation_only_once(self) -> None:
        self.block_planning = True
        state = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        self.assertEqual((state.phase, state.observation_rechecks), ("gate_a", 1))
        self.assertIsNotNone(state.observation_revision_request)
        self.assertIsNone(state.planning_path)
        self.assertEqual(len(self.requested_revisions), 2)
        self.assertIsNone(self.requested_revisions[0])
        self.assertIsNotNone(self.requested_revisions[1])
        self.assertIsNone(state.criteria_path)
        self.assertEqual(state.remaining_model_calls, 96)

    def test_gate_a_replan_can_change_a_plan_outside_the_automatic_observation_scope(self) -> None:
        initial = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        root = Path(initial.directory)
        plan = read_planning_package(root / initial.planning_path)
        changed_method = "按人工要求重新组合相交区域。"
        mechanisms = tuple(row.model_copy(update={"method": changed_method}) if row.id == "M3" else row for row in plan.report.mechanisms)
        changed = plan.report.model_copy(update={"mechanisms": mechanisms})

        def replan(
            observation: Path,
            request: str,
            *,
            options: PlanningOptions,
            revision: PlanningRevision | None,
            revision_feedback: tuple[str, ...],
            **_kwargs: object,
        ) -> PlanningOutcome:
            if observation == root / initial.observation_path:
                self.block_planning = True
                return self.plan(observation, request, options=options)
            self.assertIn("调整 M3 关系组合", revision_feedback)
            if revision is not None:
                revision.validate(changed)
            run = create_run_directory(options.output_dir)
            published = write_planning_package(run / "planning", plan.source, changed)
            return PlanningOutcome(run_dir=run, report_dir=published, status="completed", execution={"model_calls": 1})

        with patch("shader_deep.workflows.optimization_workflow.stages.run_planning", side_effect=replan):
            ready = advance_workflow(root, GateADecision(action="replan", reason="调整 M3 关系组合"))
        self.assertEqual((ready.phase, ready.observation_rechecks), ("gate_a", 1))
        self.assertTrue(ready.observation_cascades)
        self.assertEqual((root / ready.criteria_path).read_bytes(), (root / initial.criteria_path).read_bytes())
        published = read_planning_package(root / ready.planning_path)
        self.assertEqual(next(row.method for row in published.report.mechanisms if row.id == "M3"), changed_method)

    def test_ordinary_planning_stop_preserves_reason_even_with_no_budget_left(self) -> None:
        failure = PlanningOutcome(run_dir=self.root, report_dir=None, status="failed", error="无法发布规划", execution={"model_calls": 1})
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.run_planning", return_value=failure))
        draft = self.enterContext(patch("shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria"))
        state = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_model_calls=2)
        self.assertEqual((state.phase, state.reason, state.remaining_model_calls), ("blocked", failure.error, 0))
        self.assertIsNone(state.planning_path)
        self.assertIsNone(state.criteria_path)
        draft.assert_not_called()

    def test_accepting_bottleneck_recommendation_changes_structure_after_reload(self) -> None:
        draft = scene_task()
        dimensions = tuple(
            DimensionCriteria(id=item.id, required_checks=("检查后圆",), source_refs=("F8",))
            if item.id == "color"
            else DimensionCriteria(id=item.id, excluded_checks=("本次仅核对后圆颜色",))
            for item in draft.dimensions
        )
        self.enterContext(
            patch(
                "shader_deep.workflows.optimization_workflow.stages.draft_scene_review_criteria",
                return_value=draft.model_copy(update={"dimensions": dimensions}),
            )
        )

        def mismatch(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            finding = CheckFinding(region="圆内", reference_observation="暗", rendered_observation="亮", severity="major", impact="颜色方向相反")
            answer = CheckAnswer(check_id=session.checks[0].check_id, rationale="同一区域有可见差异", findings=(finding,))
            session.finish("候选需要修订", answers=(answer,))

        def diagnose(material: PreparedDiagnosis, **_kwargs: object) -> RevisionProposal:
            package = material.review
            issue = package.report.action_summary.major_issues[0]
            item = FindingDiagnosis(
                issue_id=issue.id, source_ref="F8", route="numeric_tuning", target="核对后圆亮度", evidence=("区域对照",), parameter_names=("u_gain",)
            )
            return RevisionProposal(items=(item,), review_sha256=package.content_sha256, model_calls=1)

        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=mismatch))
        self.enterContext(patch("shader_deep.workflows.optimization_workflow.candidates.run_prepared_diagnosis", side_effect=diagnose))
        failed = NumericRevision(run_dir=self.root, candidate=None, baked_code_path=None, diagnostics={"status": "structure_bottleneck"})
        numeric = self.enterContext(patch("shader_deep.workflows.optimization_workflow.revisions.run_numeric_revision", return_value=failed))
        started = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs")
        root = Path(started.directory)
        advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1"))
        stalled = read_workflow(root)
        self.assertTrue(any("numeric_tuning → code_structure" in item for item in stalled.escalations))
        generated = self.enterContext(
            patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate)
        )
        revised = advance_workflow(root, GateBDecision(action="revise", expected_revision=stalled.revision))
        self.assertEqual(generated.call_args.kwargs["revision_candidate"].id, stalled.current_candidate.native_id)
        self.assertIn("后圆亮度", generated.call_args.kwargs["revision_guidance"])
        self.assertEqual(generated.call_count, 1)
        second = advance_workflow(root, GateBDecision(action="revise", expected_revision=revised.revision))
        self.assertEqual(generated.call_count, 2)
        self.assertEqual(numeric.call_count, 3)
        self.assertTrue(any("code_structure → planning_limit" in item for item in second.escalations))
        replanned = advance_workflow(root, GateBDecision(action="revise", expected_revision=second.revision))
        self.assertEqual(replanned.phase, "gate_a")
        self.assertEqual(generated.call_count, 2)

    def test_round_budget_archives_the_best_reviewed_candidate(self) -> None:
        ready = self.generate_one(max_rounds=1)
        blocked = advance_workflow(Path(ready.directory), GateBDecision(action="reroute", route="code_structure", reason="重新检查结构"))
        self.assertEqual(blocked.phase, "blocked")
        self.assertEqual(blocked.best_candidate, ready.best_candidate)
        self.assertIn("round budget", blocked.reason or "")

    def test_rollback_fork_counts_only_its_own_failed_revisions(self) -> None:
        def mismatch(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            finding = CheckFinding(region="后圆", reference_observation="暗", rendered_observation="亮", severity="major", impact="色差")
            session.finish(
                "后圆待修订",
                answers=tuple(
                    CheckAnswer(check_id=item.check_id, rationale="核对后圆亮度", findings=(finding,) if item.source_ref == "F8" else ())
                    for item in session.checks
                ),
            )

        self.enterContext(patch("shader_deep.workflows.review.entry._invoke", side_effect=mismatch))
        self.enterContext(
            patch("shader_deep.workflows.optimization_workflow.entry._diagnose", side_effect=lambda _context, candidate: (candidate, None))
        )
        initial = self.generate_one(max_rounds=5)
        root = Path(initial.directory)
        revise = GateBDecision(action="reroute", route="code_structure", reason="重新检查结构")
        abandoned = advance_workflow(root, revise)
        self.assertEqual(abandoned.escalation_routes(), {})
        restored = advance_workflow(root, GateBDecision(action="rollback", candidate_id=initial.current_candidate.id))
        self.assertEqual(restored.escalation_routes(), {})
        fork = advance_workflow(root, revise)
        self.assertEqual(read_workflow(root).escalation_routes(), {})
        self.assertNotEqual(fork.current_candidate.id, abandoned.current_candidate.id)
        continued = advance_workflow(root, revise)
        self.assertEqual(set(continued.escalation_routes().values()), {("code_structure", "planning_limit")})
        self.assertEqual(read_workflow(root).escalation_routes(), continued.escalation_routes())

    def test_best_candidate_prefers_complete_review_and_compares_only_paired_errors(self) -> None:
        reviewed = self.generate_one().current_candidate
        incomplete = reviewed.model_copy(
            update={"id": "incomplete", "verdict": "inconclusive", "remaining_issues": ("F8:color",), "objective_error": 0.1}
        )
        self.assertEqual(_preferred((incomplete, reviewed), None), reviewed)
        self.assertEqual(_preferred((incomplete, reviewed), incomplete.id), incomplete)

        start = reviewed.model_copy(update={"objective_run": "revisions/paired", "objective_error": 0.4})
        end = start.model_copy(update={"id": "optimized", "objective_error": 0.1})
        self.assertEqual(_preferred((start, end), None), end)
        for update in ({"objective_run": "revisions/other"}, {"time": 3.0}, {"objective_run": None}):
            with self.subTest(update=update):
                self.assertEqual(_preferred((start, end.model_copy(update=update)), None), start)

    def test_default_rollback_rechecks_the_best_candidate_from_an_older_snapshot(self) -> None:
        def incomplete_review(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            session.finish(
                "静态帧缺证",
                answers=tuple(
                    CheckAnswer(check_id=item.check_id, rationale="当前帧复核", unassessed_reason="需要另一帧" if item.source_ref == "F8" else None)
                    for item in session.checks
                ),
            )

        with (
            patch("shader_deep.workflows.review.entry._invoke", side_effect=incomplete_review),
            patch("shader_deep.workflows.optimization_workflow.entry._diagnose", side_effect=lambda _context, candidate: (candidate, None)),
        ):
            initial = self.generate_one()
        root = Path(initial.directory)
        first = initial.current_candidate.model_copy(update={"objective_error": 0.1})
        self.assertEqual(first.verdict, "inconclusive")
        with patch("shader_deep.workflows.numeric_revision.WebGL2Renderer") as renderer:
            renderer.return_value.__enter__.return_value.render.return_value = self.reference.read_bytes()
            reviewed = advance_workflow(root, GateBDecision(action="reroute", route="evidence_gap", reason="补查第二帧", time=2.0))
        second = reviewed.current_candidate
        self.assertEqual(second.verdict, "no_major_issue_observed")
        self.assertEqual(reviewed.best_candidate, second)
        _save(reviewed.model_copy(update={"candidates": (first, second), "best_candidate": first}))
        restored = advance_workflow(root, GateBDecision(action="rollback"))
        self.assertEqual(restored.current_candidate, second)

    def test_rollback_is_the_regression_baseline_until_the_scene_standard_changes(self) -> None:
        initial = self.generate_one(max_rounds=5)
        root = Path(initial.directory)
        revise = GateBDecision(action="reroute", route="code_structure", reason="重新检查结构")

        def mismatch(session: ReviewSession, _usage: object) -> None:
            session.model_calls = 1
            finding = CheckFinding(region="后圆", reference_observation="暗", rendered_observation="亮", severity="major", impact="色差")
            session.finish(
                "后圆待修订",
                answers=tuple(
                    CheckAnswer(check_id=item.check_id, rationale="核对后圆亮度", findings=(finding,) if item.source_ref == "F8" else ())
                    for item in session.checks
                ),
            )

        with (
            patch("shader_deep.workflows.review.entry._invoke", side_effect=mismatch),
            patch("shader_deep.workflows.optimization_workflow.entry._diagnose", side_effect=lambda _context, candidate: (candidate, None)),
        ):
            alternate = advance_workflow(root, revise)
            self.assertEqual(alternate.best_candidate.id, initial.current_candidate.id)
            self.assertTrue(alternate.current_candidate.regressions)
            selected = alternate.current_candidate.id
            advance_workflow(root, GateBDecision(action="rollback", candidate_id=selected))
            revised = advance_workflow(root, revise)
            self.assertEqual((revised.best_candidate.id, revised.manual_best_candidate_id), (selected, selected))
            self.assertEqual(revised.current_candidate.regressions, ())

        dispute = GateBDecision(action="reroute", route="observation_error", reason="参考图中后圆方向待核实", disputed_ids=("F8",))
        reopened = advance_workflow(root, dispute)
        self.assertEqual(reopened.phase, "gate_a")
        new_standard = scene_task(source="E2")
        regenerated = advance_workflow(root, GateADecision(action="generate_scene", sketch_id="S1", criteria=new_standard))
        self.assertNotEqual(regenerated.frozen_criteria_sha256, initial.frozen_criteria_sha256)
        self.assertIsNone(regenerated.manual_best_candidate_id)
        self.assertEqual(regenerated.best_candidate, regenerated.current_candidate)
        self.assertEqual(regenerated.current_candidate.regressions, ())

    def test_manual_local_rollback_clears_when_the_patch_is_promoted_to_scene(self) -> None:
        initial = self.generate_one(max_rounds=4)
        root = Path(initial.directory)
        choice = GateBDecision(
            action="reroute",
            reason="修补后圆颜色",
            route="code_structure",
            target_region=PixelRegion(left=0, top=0, right=8, bottom=8),
            probe_override=RiskProbe(target_ids=("F8",), reason="核对局部色场", context_mode="scene_baseline_patch"),
            patch_source="c = vec4(vec3(u_gain), 1.0);",
        )
        local = advance_workflow(root, choice).current_candidate
        first = advance_workflow(root, GateBDecision(action="accept")).current_candidate
        rolled_back = advance_workflow(root, GateBDecision(action="rollback", candidate_id=local.id))
        self.assertEqual(rolled_back.manual_best_candidate_id, local.id)
        repeated = advance_workflow(root, GateBDecision(action="accept"))
        self.assertIsNone(repeated.manual_best_candidate_id)
        self.assertNotEqual(repeated.current_candidate.id, first.id)
        self.assertIn(first, repeated.candidates)
        self.assertIsNotNone(repeated.current_candidate.review_path)
        self.assertEqual(repeated.best_candidate.scope, "scene")

    def test_rejects_an_unbalanced_patch_before_starting_generation(self) -> None:
        initial = self.generate_one()
        root = Path(initial.directory)
        choice = GateBDecision(
            action="reroute",
            reason="修补后圆颜色",
            route="code_structure",
            target_region=PixelRegion(left=0, top=0, right=8, bottom=8),
            probe_override=RiskProbe(target_ids=("F8",), reason="核对局部色场", context_mode="scene_baseline_patch"),
            patch_source="vec4(vec3(u_gain), 1.0",
        )
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning") as generate:
            with self.assertRaisesRegex(ValueError, "边界完整"):
                advance_workflow(root, choice)
            generate.assert_not_called()
        self.assertEqual(read_workflow(root).round, initial.round)

    def test_queued_probes_share_the_first_approved_frame(self) -> None:
        package = read_planning_package(self.fixture)
        probes = tuple(RiskProbe(target_ids=(ref,), reason="局部形态需要验证", context_mode="isolated_solid") for ref in ("F8", "F15"))
        updated = package.report.sketches[0].model_copy(update={"risk_probes": probes})
        self.fixture = write_planning_package(self.root / "two-probes", package.source, package.report.model_copy(update={"sketches": (updated,)}))
        start = start_workflow(self.reference, _REQUEST, output_dir=self.root / "runs", max_rounds=5)
        root = Path(start.directory)
        selections = [{"probe_id": index, "target_region": {"left": 0, "top": 0, "right": 8, "bottom": 8}} for index in range(2)]
        choice = GateADecision.model_validate({"action": "run_probe", "sketch_id": "S1", "probes": selections})
        advance_workflow(root, choice)
        rerender = GateBDecision(action="reroute", reason="查看另一帧", route="evidence_gap", time=2.5)
        with patch("shader_deep.workflows.numeric_revision.WebGL2Renderer") as renderer:
            renderer.return_value.__enter__.return_value.render.return_value = self.reference.read_bytes()
            advance_workflow(root, rerender)
        failed_generation = GenerationOutcome(
            state=new_blackboard(),
            run_dir=create_run_directory(root / "generation"),
            selected_candidate=None,
            stop_reason="model_limit",
            attempts=0,
            model_calls=1,
        )
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", return_value=failed_generation):
            failed = advance_workflow(root, GateBDecision(action="accept"))
        self.assertIsNone(failed.current_candidate)
        self.assertEqual(failed.pending_probe.time, 2.5)
        retry = GateBDecision(
            action="reroute",
            route="code_structure",
            reason="重新绑定第二项试验",
            probe_id=1,
            target_region=PixelRegion(left=0, top=0, right=8, bottom=8),
        )
        second = advance_workflow(root, retry)
        self.assertEqual(second.current_candidate.time, 2.5)
        with self.assertRaisesRegex(ValueError, "须使用同一帧"):
            advance_workflow(root, rerender.model_copy(update={"time": 3.0}))
        self.assertEqual(read_workflow(root), second)
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate) as generate:
            scene = advance_workflow(root, GateBDecision(action="accept"))
        self.assertEqual(scene.current_candidate.time, 2.5)
        snippets = generate.call_args.kwargs["verified_snippets"]
        self.assertEqual([(snippet.binding.target_ids, snippet.binding.time) for snippet in snippets], [(("F8",), 2.5), (("F15",), 2.5)])

    def test_unrelated_scene_exclusion_does_not_invalidate_a_verified_snippet(self) -> None:
        initial = self.generate_one(max_rounds=5)
        root = Path(initial.directory)
        local = GateBDecision(
            action="reroute",
            reason="复核局部色场",
            route="code_structure",
            target_region=PixelRegion(left=0, top=0, right=8, bottom=8),
            probe_override=RiskProbe(target_ids=("F8",), reason="检验渐变", context_mode="isolated_solid"),
        )
        advance_workflow(root, local)
        advance_workflow(root, GateBDecision(action="accept"))
        reopened = advance_workflow(root, GateBDecision(action="reroute", route="planning_limit", reason="无需单独检查交叠"))
        self.assertEqual(reopened.phase, "gate_a")
        prior = scene_task()
        dimensions = tuple(
            DimensionCriteria(id="relations", excluded_checks=("无需单独检查交叠",)) if row.id == "relations" else row for row in prior.dimensions
        )
        choice = GateADecision(action="generate_scene", sketch_id="S1", criteria=prior.model_copy(update={"dimensions": dimensions}))
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=self.generate) as generate:
            advance_workflow(root, choice)
        (snippet,) = generate.call_args.kwargs["verified_snippets"]
        self.assertEqual(snippet.binding.target_ids, ("F8",))

    def test_stage_error_on_last_model_call_blocks_workflow_instead_of_stranding_gate(self) -> None:
        ready = self.generate_one()
        root = Path(ready.directory)
        _save(ready.model_copy(update={"remaining_model_calls": 1}))
        with patch("shader_deep.workflows.optimization_workflow.entry.run_generation_from_planning", side_effect=RuntimeError("模型响应中断")):
            result = advance_workflow(root, GateBDecision(action="reroute", route="code_structure", reason="修订结构"))
        self.assertEqual((result.phase, result.remaining_model_calls, result.inflight), ("blocked", 0, None))
        self.assertIn("budget exhausted", result.reason or "")
