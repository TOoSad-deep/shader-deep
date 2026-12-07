"""显式文本引用解析, 不推断自然语言含义."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from collections.abc import Mapping

MARKER = re.compile(r"\[\[([^\[\]\r\n]+)\]\]")


class LibraryValidationError(ValueError):
    """提供具体字段、原文及修复原因."""

    def __init__(self, field: str, text: str, reason: str) -> None:
        """保留具体错误上下文供局部提交修复."""
        self.field = field
        self.text = text
        self.reason = reason
        super().__init__(f"{field}: {reason}; text={text!r}")


def fail(field: str, text: object, reason: str) -> NoReturn:
    """抛出可反馈至当前提交者的校验问题."""
    raise LibraryValidationError(field, str(text), reason)


def parse_references(text: str, index: Mapping[str, str], *, field: str) -> tuple[str, ...]:
    """校验标记及疑似裸 ID, 返回精确匹配的引用.

    Args:
        text: 原始说明.
        index: 当前来源明确可见的对象索引.
        field: 修复问题中的字段位置.

    Returns:
        按出现顺序排列的对象引用.

    Raises:
        LibraryValidationError: 引用不存在、格式错误或疑似未标记.
    """
    refs = tuple(match.group(1) for match in MARKER.finditer(text))
    remainder = MARKER.sub("", text)
    # 先移除完整标记再检查残留括号, 可拒绝空标记、嵌套和跨行等部分匹配.
    if "[[" in remainder or "]]" in remainder:
        fail(field, text, "标记不能为空、嵌套或跨行")
    for ref in refs:
        if ref not in index:
            fail(field, text, f"标记引用 {ref!r} 不存在; 必须精确匹配")
    # 只检查当前索引中的精确对象身份; 普通变量无需因形似 F1 就被强制解释成引用.
    for ref in index:
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(ref)}(?![A-Za-z0-9_])", remainder):
            fail(field, text, f"疑似未标记对象引用 {ref!r}; 使用 [[ID]]")
    return refs
