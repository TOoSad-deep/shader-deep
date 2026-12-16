"""汇总单次运行中各模型实际返回的 token 回执."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.callbacks import UsageMetadataCallbackHandler


def reported_tokens(usage: UsageMetadataCallbackHandler) -> dict[str, int] | None:
    """汇总 SDK 收到的用量; 全程没有回执时保留未知值.

    Args:
        usage: 本次角色运行独享的 SDK 用量回调.

    Returns:
        所有已报告模型的输入、输出和总 token 数, 或未知值.
    """
    rows = usage.usage_metadata.values()
    if not rows:
        return None
    return {
        "input_tokens": sum(row["input_tokens"] for row in rows),
        "output_tokens": sum(row["output_tokens"] for row in rows),
        "total_tokens": sum(row["total_tokens"] for row in rows),
    }
