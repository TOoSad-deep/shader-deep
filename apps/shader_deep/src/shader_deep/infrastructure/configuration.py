"""环境外部配置的安全读取, 不决定业务默认值或覆盖优先级."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Literal

import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


_pilot: ContextVar[bool | None] = ContextVar("shader_deep_template_reuse", default=None)


@contextmanager
def workflow_pilot(*, enabled: bool) -> Iterator[None]:
    """局部绑定已批准运行的试点状态, 并行分支随请求上下文继承."""
    token = _pilot.set(enabled)
    try:
        yield
    finally:
        _pilot.reset(token)


def template_reuse_pilot_enabled() -> bool:
    """检查当前进程是否显式启用母版复用试点."""
    frozen = _pilot.get()
    return frozen if frozen is not None else os.environ.get("SHADER_DEEP_TEMPLATE_REUSE_PILOT") == "1"


def visual_revision_mode() -> Literal["legacy", "observe", "enforce"]:
    """读取新工作流使用的视觉修订策略, 空配置只记录推荐."""
    value = os.environ.get("SHADER_DEEP_VISUAL_REVISION", "").strip() or "observe"
    if value in {"legacy", "observe", "enforce"}:
        return value
    msg = "SHADER_DEEP_VISUAL_REVISION 仅支持 legacy、observe、enforce"
    raise ValueError(msg)


def revision_patch_enabled() -> bool:
    """对照组可禁用历史补丁, 保留同帧核验和选择原稿的能力."""
    return os.environ.get("SHADER_DEEP_REVISION_PATCH") != "0"


def blind_review_enabled() -> bool:
    """只有显式开启时才允许额外消耗匿名复核额度."""
    return os.environ.get("SHADER_DEEP_BLIND_REVIEW") == "1"


def read_yaml_mapping(path: Path, *, label: str) -> dict[object, object]:
    """加载 YAML 对象; 空文件返回空映射.

    Args:
        path: 调用方选择的配置路径.
        label: 错误消息中的业务配置名称.
    """
    try:
        payload: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        msg = f"Invalid {label} YAML: {path}: {exc}"
        raise ValueError(msg) from exc
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        msg = f"{label.capitalize()} YAML must contain a parameter mapping: {path}"
        raise TypeError(msg)
    return payload
