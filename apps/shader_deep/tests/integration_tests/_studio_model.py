"""在工作台任务子进程中固定模型回复, 让 CLI、文件归档和 WebGL2 按正常路径运行."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from shader_deep.cli import generation, planning, review, workflow
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.web.canvas_worker import execute
from tests.integration_tests.test_optimization_workflow import WorkflowRoundTripTests
from tests.unit_tests.fixtures._generation_fixture import tool_results
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.workflows.test_upstream_review_criteria import scene_task


def _tunable_shader(fixture: WorkflowRoundTripTests, request: dict) -> dict:
    reply = fixture.render_then_finish(request)
    if reply["tool_calls"][0]["function"]["name"] != "render_shader":
        return reply
    code = "uniform float uGain; void mainImage(out vec4 c, in vec2 p) { c=vec4(uGain,0.,0.5,1.); }"
    specs = [{"name": "uGain", "type": "float", "min": 0.0, "max": 1.0, "default": 0.1}]
    return fixture.call("render_shader", {"glsl_code": code, "parameter_specs": specs})


def _minor_color_shader(fixture: WorkflowRoundTripTests, request: dict) -> dict:
    reply = fixture.render_then_finish(request)
    if reply["tool_calls"][0]["function"]["name"] != "render_shader":
        return reply
    code = "void mainImage(out vec4 c, in vec2 p) { c=vec4(128./255.,0.,134./255.,1.); }"
    return fixture.call("render_shader", {"glsl_code": code})


def _patch_trial(fixture: WorkflowRoundTripTests, request: dict) -> dict:
    results = tool_results(request)
    ok = [r for r in results if r["status"] == "rendered"]
    if not results:
        return fixture.call("render_shader", {"glsl_code": "void mainImage(out vec4 c,in vec2 p){ c=missing; }"})
    if ok and json.loads(request["messages"][-1]["content"])["attempts_remaining"] > 0:
        return fixture.call(
            "patch_shader",
            {
                "baseline_id": ok[0]["candidate_id"],
                "target_ref": "F8",
                "region": {"left": 0, "top": 0, "right": 4, "bottom": 4},
                "old_text": "vec4(0.25)",
                "new_text": f"vec4({0.25 + len(ok) / 100:.2f})",
                "expected_change": "局部色场更亮",
            },
        )
    if len(ok) > 1:
        return fixture.call(
            "finish_shader", {"candidate_id": ok[0]["candidate_id"], "assessment": "用完试改额度后保留第一张成功图", "remaining_targets": ["F8"]}
        )
    return fixture.render_then_finish(request)


def _select_plan(planned: dict) -> None:
    if sys.argv[1] == "--probe-plan":
        sys.argv.pop(1)
        planned["sketches"][0]["risk_probes"] = [
            {"target_ids": ["F8"], "reason": "先核对后圆色场", "context_mode": "isolated_solid"},
            {"target_ids": ["F15"], "reason": "再核对前圆填充", "context_mode": "isolated_solid"},
        ]
    elif sys.argv[1] in {"--patch-history", "--minor-review"}:
        sys.argv.pop(1)
    elif sys.argv[1] in {"--single-plan", "--autonomous-minor-review"}:
        sys.argv.pop(1)
        planned["sketches"][0]["alternatives"] = []


def run() -> int:
    fixture = WorkflowRoundTripTests()
    fixture.setUp()
    try:
        plan = read_planning_package(planning_report(fixture.root / "inputs"))
        planned = plan.report.model_dump(mode="json")
        variant = sys.argv[1]
        _select_plan(planned)
        drafts = fixture._drafts(planned)
        if variant == "--autonomous-minor-review":
            drafts["save_observation_draft"][2]["open_questions"] = []
        module = sys.argv.pop(1)
        canvas = module == "shader_deep.web.canvas_worker"
        minor_review = variant in {"--minor-review", "--autonomous-minor-review"}
        render = (
            _minor_color_shader if minor_review else {"--patch-history": _patch_trial, "shader_deep.web.canvas_worker": _tunable_shader}.get(variant)
        )

        def reply(request: dict) -> dict:
            names = {tool["function"]["name"] for tool in request["tools"]}
            upstream = fixture._upstream_reply(drafts, names, request)
            if upstream is not None:
                return upstream
            if "SceneCriteriaDraft" in names:
                dimensions = [row.model_dump(mode="json") for row in scene_task().dimensions]
                return fixture.call("SceneCriteriaDraft", {"dimensions": dimensions})
            if {"record_review_batch", "finish_review"} & names:
                evidence = json.loads(request["messages"][-1]["content"][0]["text"])
                answers = [{"check_id": row["check_id"], "rationale": "检查已归档的双图"} for row in evidence["answerable_checks"]]
                if canvas or minor_review:
                    answers[0]["findings"] = [
                        {
                            "region": "中央",
                            "reference_observation": "中心偏紫",
                            "rendered_observation": "中心偏蓝",
                            "severity": "minor" if minor_review else "major",
                            "impact": "轻微色相差异" if minor_review else "主色偏移",
                        }
                    ]
                tool = "record_review_batch" if "record_review_batch" in names else "finish_review"
                payload = {"answers": answers}
                if tool == "finish_review":
                    payload["summary"] = "浏览器流程联通测试"
                return fixture.call(tool, payload)
            if "DiagnosisSubmission" in names:
                issues = json.loads(request["messages"][-1]["content"])["issues_to_diagnose"]
                items = [{"issue_id": key, "route": "code_structure", "target": "修订中央颜色", "evidence": ["双图主色有差异"]} for key in issues]
                return fixture.call("DiagnosisSubmission", {"items": items})
            return render(fixture, request) if render else fixture.render_then_finish(request)

        fixture.response = reply
        if canvas:
            return execute(Path(sys.argv[1]))
        entry = {
            "shader_deep.cli.generation": generation.main,
            "shader_deep.cli.planning": planning.main,
            "shader_deep.cli.review": review.main,
            "shader_deep.cli.workflow": workflow.main,
        }[module]
        return entry()
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    raise SystemExit(run())
