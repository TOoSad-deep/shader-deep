"""生成工具共享的运行结果与预算异常类型."""

# 将返回类型独立出来, Agent 与会话可以共用定义, 无需让类型模块导入执行逻辑.

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.domain.tasks import BlackboardState, CandidateRecord


GenerationStopCause = Literal["output_limit", "empty_responses", "repeated_compile_error"]


@dataclass(frozen=True, kw_only=True)
class GenerationOutcome:
    """一次生成运行的业务结果.

    Attributes:
        state: 已登记候选和结果的最新黑板.
        run_dir: 保存代码、预览与 run.json 的目录.
        selected_candidate: 本轮已渲染并由模型选择的候选, 未完成时为空.
        stop_reason: completed、keep_baseline、blocked、attempt_limit、model_limit 或 error.
        attempts: 已执行的候选尝试次数.
        model_calls: 普通逻辑模型请求轮数, 不包含每轮最多两次 SDK 网络重试; 自动模型摘要已关闭.
        baked_code_path: 已选参数化候选的单文件 GLSL, 无参时为空.
        keep_reason: 主动保留历史起点的理由, 其他终态为空.
        selected_receipt_sha256: 选稿时由核验原件生成的回执摘要, 未选定或未启用核验时为空.
        technical_stop_cause: 程序主动终止生成的原因, 普通结束与模型主动停止时为空.
    """

    # outcome 返回最新业务快照; selected_candidate=None 时也可查看失败尝试与停止原因.
    # frozen 约束字段重赋值, 不会递归冻结 state 内部的字典.
    state: BlackboardState
    run_dir: Path
    selected_candidate: CandidateRecord | None
    stop_reason: str
    attempts: int
    model_calls: int
    baked_code_path: Path | None = None
    technical_stop_cause: GenerationStopCause | None = None
    keep_reason: str | None = None
    selected_receipt_sha256: str | None = None


class GenerationLimitError(RuntimeError):
    """运行已达到配置的尝试或模型轮数上限."""

    # 由预算中间件抛出, 在 run_generation 中作为可预期的退出信号捕获.
