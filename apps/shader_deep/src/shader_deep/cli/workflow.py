"""启动、检查或继续带人工门禁的 PNG 转 Shader 流程."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from shader_deep.domain.exploration import ExplorationClassification, ExplorationRequest
from shader_deep.workflows.optimization_workflow import (
    advance_workflow,
    cancel_autonomy,
    classify_exploration,
    decode_gate_decision,
    migrate_workflow,
    parse_workflow_decision,
    read_committed_workflow,
    read_exploration,
    read_workflow_view,
    run_autonomy,
    start_exploration,
    start_workflow,
    workflow_decision_receipt,
)
from shader_deep.workflows.optimization_workflow.query import workflow_panel as _panel


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="运行观察、规划与评审标准草案整理")
    start.add_argument("png", type=Path)
    start.add_argument("request")
    start.add_argument("--output-dir", type=Path)
    start.add_argument("--max-rounds", type=int, default=4)
    start.add_argument("--max-scene-attempts", type=int, help="每轮整图生成最多渲染多少次, 双方案各自计数")
    start.add_argument("--time", type=float, default=0.0, help="初始渲染时刻, 单位为秒")
    start.add_argument("--max-model-calls", type=int)
    start.add_argument("--max-output-tokens", type=int, help="所有模型请求共用的输出 token 总预算")
    start.add_argument("--max-total-tokens", type=int, help="可选的输入与输出 token 总预算")
    start.add_argument("--model-context-tokens", type=int, help="所有参与模型的单请求上下文硬上界, 配合总量预算")
    start.add_argument("--no-visual-memory", action="store_true", help="生成阶段发送全量预览, 用于基准对照")
    start.add_argument("--strict-adoption", action="store_true", help="有正式评审差异、回归或缺证时要求人工采用理由")
    start.add_argument("--autonomous", action="store_true", help="在同一预算内自动推进到需要人工接手的位置")
    status = commands.add_parser("status", help="读取门禁状态、预算与制品位置")
    status.add_argument("directory", type=Path)
    committed = commands.add_parser("committed", help="只读检查最后提交的工作流, 不清理中断或恢复写权限")
    committed.add_argument("directory", type=Path)
    migrate = commands.add_parser("migrate", help="核对独立保存的版本和摘要后显式迁移旧工作流")
    migrate.add_argument("directory", type=Path)
    migrate.add_argument("--expected-revision", type=int, required=True)
    migrate.add_argument("--expected-sha256", required=True)
    migrate.add_argument("--template-reuse-pilot", required=True, choices=("on", "off"))
    panel = commands.add_parser("panel", help="核对门禁的观察依据、方案或候选评审测量")
    panel.add_argument("directory", type=Path)
    preview = commands.add_parser("preview-decision", help="只读查看旧决定和当前门禁, 不补齐原意或执行操作")
    preview.add_argument("directory", type=Path)
    preview.add_argument("decision_file", type=Path)
    advance = commands.add_parser("advance", help="读取人工决策 JSON 并执行当前门禁")
    advance.add_argument("directory", type=Path)
    advance.add_argument("decision_file", type=Path, help="门禁决策 JSON, 人工数值调参可指定 parameter_names")
    retry = commands.add_parser("retry-criteria", help="用当前观察、规划和剩余额度重试标准整理或重拟门禁 A 草案")
    retry.add_argument("directory", type=Path)
    retry.add_argument("--run-id", required=True, help="原门禁显示的运行名")
    retry.add_argument("--expected-revision", type=int, required=True, help="原门禁显示的版本")
    retry.add_argument("--reason", help="门禁 A 要求重新草拟时必填。说明当前草案的问题")
    explore = commands.add_parser("explore", help="固定原交付证据, 创建一项独立探索")
    explore.add_argument("directory", type=Path, help="已有正式交付的原工作流目录")
    explore.add_argument("request_file", type=Path, help="包含 request_id、relationship、intention 和可选 selection、budget 的 JSON")
    explore.add_argument("--output-dir", type=Path)
    explore_status = commands.add_parser("exploration-status", help="读取继续探索的来源、停止原因及已确认分组")
    explore_status.add_argument("directory", type=Path)
    classify = commands.add_parser("classify-exploration", help="确认已交付探索结果与原画法的关系")
    classify.add_argument("directory", type=Path)
    classify.add_argument("decision_file", type=Path, help="包含 relationship、expected_candidate_id、reason 的 JSON")
    for name, help_text in (("run-autonomy", "继续本次已启用的自主推进"), ("cancel-autonomy", "请求停止本次自主推进")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("directory", type=Path)
        command.add_argument("--expected-revision", type=int, required=True)
    return parser.parse_args()


def main() -> int:
    """执行一次明示的人机决策步骤, 将 JSON 状态写入 stdout."""
    args = _arguments()
    try:
        if args.command in {"exploration-status", "classify-exploration"}:
            return _exploration_details(args)
        if args.command == "start":
            limits = {
                key: value
                for key in ("max_scene_attempts", "max_model_calls", "max_output_tokens", "max_total_tokens", "model_context_tokens")
                if (value := getattr(args, key)) is not None
            }
            result = start_workflow(
                args.png,
                args.request,
                output_dir=args.output_dir,
                max_rounds=args.max_rounds,
                time=args.time,
                visual_memory=not args.no_visual_memory,
                strict_adoption=args.strict_adoption,
                autonomous=args.autonomous,
                **limits,
            )
        elif args.command == "committed":
            result = read_committed_workflow(args.directory)
        elif args.command == "migrate":
            result = migrate_workflow(
                args.directory,
                expected_revision=args.expected_revision,
                expected_sha256=args.expected_sha256,
                template_reuse_pilot=args.template_reuse_pilot == "on",
            )
        elif args.command == "explore":
            request = ExplorationRequest.model_validate_json(args.request_file.read_bytes())
            result = start_exploration(args.directory, request, output_dir=args.output_dir)
        elif args.command in {"run-autonomy", "cancel-autonomy"}:
            control = run_autonomy if args.command == "run-autonomy" else cancel_autonomy
            result = control(args.directory, expected_revision=args.expected_revision)
        else:
            return _gate_command(args)
        sys.stdout.write(result.model_dump_json(indent=2) + "\n")
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    return 1 if result.phase == "blocked" else 0


def _exploration_details(args: argparse.Namespace) -> int:
    if args.command == "classify-exploration":
        decision = ExplorationClassification.model_validate_json(args.decision_file.read_bytes())
        group = classify_exploration(args.directory, decision)
        sys.stdout.write(group.model_dump_json(indent=2) + "\n")
        return 0
    status = read_exploration(args.directory)
    if status is None:
        msg = "该工作流没有继续探索记录"
        raise ValueError(msg)
    sys.stdout.write(status.model_dump_json(indent=2) + "\n")
    return 1 if status.phase == "blocked" else 0


def _gate_command(args: argparse.Namespace) -> int:
    result = read_workflow_view(args.directory)
    if args.command == "panel":
        sys.stdout.write(json.dumps(_panel(result), indent=2, ensure_ascii=False) + "\n")
        return 1 if result.phase == "blocked" else 0
    if args.command == "preview-decision":
        original = decode_gate_decision(result.phase, args.decision_file.read_bytes())
        preview = {
            "preview_only": True,
            "submitted": original.model_dump(mode="json", exclude_unset=True),
            "current_view": _panel(result),
            "notice": "请核对当前视图后重新确认运行、原版本和对象。改锁还需原范围、锁摘要及理由。",
        }
        sys.stdout.write(json.dumps(preview, indent=2, ensure_ascii=False) + "\n")
        return 0
    if args.command == "status":
        sys.stdout.write(result.model_dump_json(indent=2) + "\n")
        return 1 if result.phase == "blocked" else 0
    if args.command == "retry-criteria":
        payload = {"action": "retry_criteria", "run_id": args.run_id, "expected_revision": args.expected_revision, "reason": args.reason}
    else:
        payload = args.decision_file.read_bytes()
    decision = parse_workflow_decision(result, payload)
    result = advance_workflow(args.directory, decision)
    receipt = workflow_decision_receipt(result, decision)
    output = result.model_dump(mode="json")
    output["decision_receipt"] = receipt.model_dump(mode="json") if receipt else None
    sys.stdout.write(json.dumps(output, indent=2, ensure_ascii=False) + "\n")
    return 1 if result.phase == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
