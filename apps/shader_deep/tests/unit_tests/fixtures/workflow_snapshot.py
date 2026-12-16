"""仅在 unittest 的临时目录中发布可写工作流夹具."""

from __future__ import annotations

from pathlib import Path
from tempfile import gettempdir
from typing import TYPE_CHECKING

from shader_deep.workflows.optimization_workflow.storage import _save

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState


def save_fixture(state: WorkflowState) -> WorkflowState:
    """从模拟初态重建测试目录的 v2 快照及提交指针, 不得用于真实运行."""
    root = Path(state.directory).resolve()
    relative = root.relative_to(Path(gettempdir()).resolve())
    if not relative.parts or not relative.parts[0].startswith("tmp"):
        msg = "仅可重建 TemporaryDirectory 中的测试夹具"
        raise ValueError(msg)
    for name in ("workflow-head.json", "workflow.json"):
        (root / name).unlink(missing_ok=True)
    return _save(state.model_copy(update={"schema_version": "shader_workflow_v2", "runtime_protocol": "round3/A/1"}))
