"""控制面状态、文件身份与跨进程串行化."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.optimization_workflow.contracts import WorkflowState
from shader_deep.workflows.optimization_workflow.history import read_history, with_history

if TYPE_CHECKING:
    from collections.abc import Iterator

WORKFLOW_FILE = "workflow.json"
EXHAUSTED_AT_GATE = "Global model budget exhausted; archived available candidates and outstanding findings"
_AUTONOMY_LOCK = ".workflow-autonomy.lock"


class _WorkflowBusyError(ValueError):
    """运行或自主会话锁已由另一个调用方持有."""

    def __init__(self, lock: str) -> None:
        self.lock = lock
        super().__init__("A workflow transition is already in progress")


def _fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _relative(directory: Path, path: Path) -> str:
    return path.resolve().relative_to(directory).as_posix()


def _asset(directory: Path, relative: str) -> Path:
    path = directory / relative
    if Path(relative).is_absolute() or not path.resolve().is_relative_to(directory):
        msg = "Workflow artifact escapes its run directory"
        raise ValueError(msg)
    return path


def _save(state: WorkflowState) -> WorkflowState:
    state = with_history(state)
    write_snapshot(Path(state.directory) / WORKFLOW_FILE, state.model_dump(mode="json"))
    return state


def _trace(state: WorkflowState, event: str, **details: object) -> None:
    """按工作流记录一次决策、阶段边界或产物变更, 不复制输入图像."""
    current = state.current_candidate
    row = {
        "time": datetime.now(UTC).isoformat(),
        "workflow": Path(state.directory).name,
        "revision": state.revision,
        "round": state.round,
        "phase": state.phase,
        "event": event,
        "candidate": current.id if current else None,
        "best": state.best_candidate.id if state.best_candidate else None,
        "observation": state.observation_path,
        "planning": state.planning_path,
        "criteria": state.frozen_criteria_path,
        "review": current.review_path if current else None,
        "diagnosis": current.diagnosis_path if current else None,
        "remaining_model_calls": state.remaining_model_calls,
        "remaining_output_tokens": state.remaining_output_tokens,
        "remaining_total_tokens": state.remaining_total_tokens,
        **details,
    }
    with (Path(state.directory) / "workflow-trace.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(row, ensure_ascii=False) + "\n")


def _previous_gate(state: WorkflowState) -> dict[str, object]:
    """依据归档前最后的状态确认门禁, 人工归档不可重新打开."""
    rows = (Path(state.directory) / "workflow-trace.jsonl").read_text(encoding="utf-8").splitlines()
    previous = {}
    for line in reversed(rows):
        row = json.loads(line)
        if not isinstance(row, dict) or type(row.get("revision")) is not int:
            return {}
        if row["revision"] >= state.revision:
            continue
        if row.get("event") == "state" and row.get("phase") in {"blocked", "completed"}:
            break
        if row.get("event") == "gate_submitted":
            return {} if row.get("action") == "archive" else previous
        if not previous and row.get("phase") in {"gate_a", "gate_b"}:
            previous = row
    return previous


def _gate_submitted_since(state: WorkflowState, revision: int) -> bool:
    try:
        with (Path(state.directory) / "workflow-trace.jsonl").open(encoding="utf-8") as log:
            for line in log:
                row = json.loads(line)
                if (
                    isinstance(row, dict)
                    and row.get("event") == "gate_submitted"
                    and type(row.get("revision")) is int
                    and revision <= row["revision"] < state.revision
                ):
                    return True
    except (OSError, ValueError):
        return False
    return False


def _budget_gate_from_history(state: WorkflowState) -> WorkflowState:
    """旧版可能在正式评审已落盘后因额度用尽自动归档, 仅恢复有完整证据的人工门禁视图."""
    if state.phase != "blocked" or state.delivery_path or not state.reason or not (state.review_only_gate or state.comparison_only_gate):
        return state
    if state.reason not in (state.budget_stop, EXHAUSTED_AT_GATE) and not state.reason.startswith("Global model-call budget exhausted before "):
        return state
    try:
        before = _previous_gate(state)
    except (OSError, ValueError):
        return state
    if (
        before.get("phase") == "gate_b"
        and state.review_only_gate
        and state.current_candidate
        and before.get("candidate") == state.current_candidate.id
    ):
        return state.model_copy(update={"phase": "gate_b"})
    if before.get("phase") == "gate_a" and state.comparison_only_gate and before.get("criteria") == state.frozen_criteria_path:
        return state.model_copy(update={"phase": "gate_a"})
    return state


def read_workflow(directory: Path) -> WorkflowState:
    """读取同一独立运行目录的原子状态快照.

    Args:
        directory: 整体流程运行目录.

    Returns:
        可展示的预算、门禁及相对制品索引.

    Raises:
        ValueError: 状态与所在目录身份分离.
    """
    root = Path(directory).resolve()
    state = WorkflowState.model_validate_json((root / WORKFLOW_FILE).read_bytes())
    if Path(state.directory) != root:
        msg = "Workflow state is bound to its original run directory"
        raise ValueError(msg)
    read_history(state)
    return state


def read_workflow_view(directory: Path) -> WorkflowState:
    """读取门禁视图, 为有完整历史证据的旧自动预算归档恢复人工操作入口.

    Args:
        directory: 整体流程运行目录.

    Returns:
        使用当前门禁语义解释的快照, 不改写磁盘状态.
    """
    return _budget_gate_from_history(read_workflow(directory))


def workflow_artifact(directory: Path, relative: str) -> Path:
    """解析运行内的材料路径并拒绝越界.

    Args:
        directory: 整体流程运行目录.
        relative: 快照记录的相对路径.

    Returns:
        可供读取的材料路径.

    Raises:
        ValueError: 相对路径解析后指向运行目录以外.
    """
    return _asset(directory.resolve(), relative)


@contextmanager
def _lock(
    directory: Path, *, blocking: bool = False, name: Literal[".workflow.lock", ".workflow-autonomy.lock"] = ".workflow.lock"
) -> Iterator[None]:
    # 文件描述符关闭时释放进程锁, 进程中断也不会留下无法续办的旧锁.
    import fcntl  # noqa: PLC0415  # 评审发布与控制面使用本地系统文件锁.

    with (directory / name).open("ab") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise _WorkflowBusyError(name) from exc
        yield
