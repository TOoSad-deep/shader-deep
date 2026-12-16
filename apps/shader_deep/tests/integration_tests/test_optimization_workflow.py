"""验证整体入口经真实角色图、WebGL2、人工回滚与交付的接线."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from PIL import Image

from shader_deep.domain.visual_review import DIMENSION_IDS
from shader_deep.infrastructure.llm.client import build_model
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision, advance_workflow, read_workflow, start_workflow
from shader_deep.workflows.optimization_workflow.observe import read_comparison
from tests.unit_tests.domain.test_scene_observations import scene_submission
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, tool_results
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow import WorkflowState


class WorkflowRoundTripTests(GenerationFixture):
    def _drafts(self, plan: dict) -> dict:
        return {
            "save_observation_draft": ("analysis", "/draft/observations.json", scene_submission().model_dump(mode="json")),
            "save_planning_draft": ("planning", "/draft/planning.json", plan),
        }

    def _upstream_reply(self, drafts: dict, names: set, request: dict) -> dict | None:
        for save, (role, path, report) in drafts.items():
            if save in names:
                calls = [call["function"]["name"] for msg in request["messages"] for call in msg.get("tool_calls", [])]
                if save not in calls:
                    return self.call(save, {"report": report})
                return self.call("finish_" + role, {}) if "read_file" in calls else self.call("read_file", {"file_path": path})
        return None

    def test_two_native_rounds_restore_and_deliver_the_reviewed_first_candidate(self) -> None:
        package = read_planning_package(planning_report(self.root / "material"))
        drafts = self._drafts(package.report.model_dump(mode="json"))
        reviewed = []

        def fixture(request: dict) -> dict:
            names = {tool["function"]["name"] for tool in request["tools"]}
            if upstream := self._upstream_reply(drafts, names, request):
                return upstream
            if "SceneCriteriaDraft" in names:
                return self.call("SceneCriteriaDraft", {"dimensions": [d.model_dump(mode="json") for d in scene_task().dimensions]})
            if "finish_review" in names:
                content = request["messages"][-1]["content"]
                evidence = json.loads(content[0]["text"])
                answers = [{"check_id": row["check_id"], "rationale": "固定双图供本地流程回放"} for row in evidence["answerable_checks"]]
                if reviewed:
                    answers[0]["findings"] = [
                        {
                            "region": "全图",
                            "reference_observation": "灰蓝底色",
                            "rendered_observation": "全黑",
                            "severity": "major",
                            "impact": "缺少色场",
                        }
                    ]
                reviewed.append(evidence)
                return self.call("finish_review", {"answers": answers, "summary": "本地回放评审"})
            if "DiagnosisSubmission" in names:
                data = json.loads(request["messages"][-1]["content"])
                self.assertTrue(data["visual_memory_history"])
                self.assertIn("vec4(0.", data["implementation"]["glsl"])
                items = [
                    {"issue_id": key, "route": "code_structure", "target": "恢复基础色场", "evidence": ["该帧只输出黑色"]}
                    for key in data["issues_to_diagnose"]
                ]
                return self.call("DiagnosisSubmission", {"items": items})
            message = self.render_then_finish(request)
            if reviewed and message["tool_calls"][0]["function"]["name"] == "render_shader":
                message = self.call(
                    "render_shader",
                    {
                        "glsl_code": "void mainImage(out vec4 c, in vec2 p) { c=vec4(0., 0., 0., 1.); }",
                        "rewrite_reason": "重建全图输出路径, 检查完整替换后的回归与回滚",
                    },
                )
            return message

        self.response = fixture
        state = start_workflow(package.source.reference_path, "本地固定图对照", output_dir=self.root / "workflows", max_output_tokens=1000)
        self.assertEqual(state.phase, "gate_a", state.reason)
        root = Path(state.directory)
        first = advance_workflow(root, approved(state, GateADecision(action="generate_scene", sketch_id="S1")))
        self.assertIsNotNone(first.current_candidate, first.reason)
        self.assertEqual(first.current_candidate.verdict, "no_major_issue_observed", first.reason)
        revised = advance_workflow(root, approved(first, GateBDecision(action="reroute", route="code_structure", reason="再生成一轮并核对回滚")))
        self.assertIsNotNone(revised.current_candidate, revised.reason)
        self.assertNotEqual(revised.current_candidate.id, first.current_candidate.id)
        self.assertNotEqual(revised.current_candidate.preview_sha256, first.current_candidate.preview_sha256)
        self.assertEqual((revised.revision_baseline_id, revised.revision_status), (first.current_candidate.id, "reviewed"))
        self._assert_observed(first, revised)
        self.assertTrue(revised.current_candidate.major_issues, revised.reason)
        self.assertTrue(revised.current_candidate.regressions)
        card = json.loads((root / revised.current_candidate.diagnosis_path).read_bytes())
        self.assertEqual(card["items"][0]["route"], "code_structure")
        restored = advance_workflow(root, approved(revised, GateBDecision(action="rollback", candidate_id=first.current_candidate.id)))
        self.assertEqual(restored.current_candidate.id, first.current_candidate.id)
        delivered = advance_workflow(root, approved(restored, GateBDecision(action="accept")))
        self.assertEqual(delivered, read_workflow(root))
        self.assertEqual(delivered.phase, "completed", delivered.reason)
        self.assertEqual((root / delivered.delivery_path / "preview.png").read_bytes(), (root / first.current_candidate.preview_path).read_bytes())
        self.assertEqual(delivered.reported_output_tokens, len(self.requests))
        self.assertEqual(delivered.request_attempts, len(self.requests))
        self.assertEqual(delivered.remaining_output_tokens, 1000 - len(self.requests))
        trace = [json.loads(line) for line in (root / "workflow-trace.jsonl").read_text().splitlines()]
        self.assertEqual([row["action"] for row in trace if row["event"] == "gate_submitted"], ["generate_scene", "reroute", "rollback", "accept"])

    def _assert_observed(self, first: WorkflowState, revised: WorkflowState) -> None:
        self.assertIsNone(revised.current_candidate.visual_decision)
        self.assertEqual(read_comparison(revised, first.current_candidate, revised.current_candidate)["effect"], "unverified_target")

    def test_diagnosis_tunes_bound_uniform_and_protects_the_matched_pixels(self) -> None:
        self._numeric_revision("automatic")

    def test_manual_numeric_tuning_can_override_code_structure_diagnosis(self) -> None:
        self._numeric_revision("manual")

    def test_unbound_uniform_stops_before_automatic_search(self) -> None:
        self._numeric_revision("unbound")

    def test_unboxed_match_stops_before_automatic_search(self) -> None:
        self._numeric_revision("unboxed")

    def test_new_regression_ends_automatic_tuning_at_gate_b(self) -> None:
        self._numeric_revision("regression")

    def _numeric_revision(self, scenario: str) -> None:
        package = read_planning_package(planning_report(self.root / "material"))
        drafts = self._drafts(package.report.model_dump(mode="json"))
        checks, parameter = self._numeric_inputs(scenario)
        glsl = """
        uniform float uRed;
        void mainImage(out vec4 color, in vec2 p) {
            color = vec4(p.x < 16. ? uRed : 160. / 255., 180. / 255., 210. / 255., 1.);
        }
        """
        reviews = []
        diagnoses = []

        def diagnose(request: dict) -> dict:
            data = json.loads(request["messages"][-1]["content"])
            self.assertEqual(data["implementation"]["parameter_specs"][0]["target_ref"], parameter.get("target_ref"))
            self.assertTrue(any(row["id"] == "M3" and row["method"] for row in data["available_mechanisms"]))
            diagnoses.append(data)
            return self.call(
                "DiagnosisSubmission",
                {
                    "items": [
                        {
                            "issue_id": key,
                            "route": "code_structure" if scenario == "manual" else "numeric_tuning",
                            "target": "恢复左侧红色分量",
                            "evidence": ["uRed 只参与左半区域着色"],
                            **({} if scenario == "manual" else {"parameter_names": ["uRed"]}),
                        }
                        for key in data["issues_to_diagnose"]
                    ]
                },
            )

        def fixture(request: dict) -> dict:
            names = {tool["function"]["name"] for tool in request["tools"]}
            if upstream := self._upstream_reply(drafts, names, request):
                return upstream
            if "SceneCriteriaDraft" in names:
                fields = {identity: {"reason": "本例只核对左右颜色"} for identity in DIMENSION_IDS if identity != "color"}
                return self.call("SceneCriteriaDraft", {**fields, "color": {"checks": checks}})
            if "finish_review" in names:
                return self._numeric_review(request, reviews, scenario)
            if "DiagnosisSubmission" in names:
                return diagnose(request)
            if tool_results(request):
                return self.render_then_finish(request)
            return self.call(
                "render_shader",
                {"glsl_code": glsl, "parameter_specs": [parameter]},
            )

        self.response = fixture
        result = self._advance_numeric_revision(package.source.reference_path, scenario)
        self.assertEqual(result.phase, "gate_b", result.reason)
        self.assertEqual(len(diagnoses), 1, result.reason)
        if scenario in {"unbound", "unboxed"}:
            self.assertEqual(len(reviews), 1)
            self.assertEqual(len(result.candidates), 1)
            self.assertFalse(result.attempts)
            self.assertFalse((Path(result.directory) / "revisions").exists())
            self.assertIn("target_ref" if scenario == "unbound" else "全局外观要求", result.reason or "")
            return
        self.assertEqual(len(reviews), 2, result.reason)
        self._assert_numeric_revision(result, scenario)

    def _numeric_review(self, request: dict, reviews: list[dict], scenario: str) -> dict:
        evidence = json.loads(request["messages"][-1]["content"][0]["text"])
        answers = [{"check_id": row["check_id"], "rationale": "本地测试检查指定的左右像素区域"} for row in evidence["answerable_checks"]]
        if not reviews:
            answers[0]["findings"] = [
                {
                    "region": "左半侧",
                    "reference_observation": "目标红色分量为 160",
                    "rendered_observation": "实际红色分量为 51",
                    "severity": "major",
                    "impact": "左侧偏蓝",
                }
            ]
        elif scenario == "regression":
            answers[-1]["findings"] = [
                {
                    "region": "全图",
                    "reference_observation": "无突兀色差",
                    "rendered_observation": "色差被抹平",
                    "severity": "major",
                    "impact": "全局外观要求发生回归",
                }
            ]
        reviews.append(evidence)
        return self.call("finish_review", {"answers": answers, "summary": "定向调参测试"})

    def _advance_numeric_revision(self, reference: Path, scenario: str) -> WorkflowState:
        started = start_workflow(reference, "让左右颜色与参考图一致", output_dir=self.root / "workflows", max_output_tokens=1000)
        self.assertEqual(started.phase, "gate_a", started.reason)
        root = Path(started.directory)
        model = build_model()
        with (
            patch("shader_deep.agents.generation.agent.build_model", side_effect=AssertionError("generation must use the injected model")),
            patch("shader_deep.workflows.review.entry.build_model", side_effect=AssertionError("review must use the injected model")),
        ):
            result = advance_workflow(
                root, approved(started, GateADecision(action="generate_scene", sketch_id="S1", alternative_index=0)), model=model
            )
            if scenario == "manual":
                self.assertFalse(result.attempts)
                choice = GateBDecision(action="reroute", route="numeric_tuning", reason="校正左侧红色分量", parameter_names=("uRed",))
                result = advance_workflow(root, approved(result, choice), model=model)
        return result

    def _assert_numeric_revision(self, result: WorkflowState, scenario: str) -> None:
        root = Path(result.directory)
        before, after = result.candidates
        self.assertIsNotNone(before.diagnosis_path)
        self.assertTrue(before.major_issues)
        self.assertEqual(result.current_candidate, after)
        if scenario == "regression":
            self.assertEqual(after.verdict, "needs_revision")
            self.assertEqual(len(after.regressions), 1)
            self.assertTrue(after.regressions[0].startswith("user_requirement:"))
            self.assertIn("已匹配检查回归", result.reason or "")
        else:
            self.assertEqual(after.verdict, "no_major_issue_observed")
        self.assertEqual(before.code_sha256, after.code_sha256)
        self.assertEqual(result.optimization["status"], "improved")
        self.assertEqual(result.attempts[-1].automatic, scenario != "manual")
        if scenario != "manual":
            self.assertFalse(result.optimization.get("unprotected_matched_checks"))
        with Image.open(root / before.preview_path) as baseline, Image.open(root / after.preview_path) as tuned:
            self.assertEqual(baseline.crop((16, 0, 32, 24)).tobytes(), tuned.crop((16, 0, 32, 24)).tobytes())
            self.assertAlmostEqual(tuned.getpixel((8, 8))[0], 160, delta=2)

    @staticmethod
    def _numeric_inputs(scenario: str) -> tuple[list[dict], dict]:
        checks = [
            {"check": "左侧红色分量", "source_ref": "F8", "region": {"left": 0, "top": 0, "right": 16, "bottom": 24}, "tolerance": None},
            {"check": "整图主色", "source_ref": "F15", "region": {"left": 0, "top": 0, "right": 32, "bottom": 24}, "tolerance": None},
            {"check": "全局外观要求", "source_ref": "user_requirement", "region": None, "tolerance": None},
        ]
        if scenario != "unboxed":
            checks[-1]["region"] = {"left": 0, "top": 0, "right": 32, "bottom": 24}
        parameter = {"name": "uRed", "type": "float", "default": 0.2, "min": 0.0, "max": 1.0}
        if scenario != "unbound":
            parameter["target_ref"] = "F8"
        return checks, parameter
