"""控制面状态、文件身份与跨进程串行化."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import read_image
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


_HEAD = "workflow-head.json"
_PREPARE = "workflow-prepare.json"
_PREVIOUS = "workflow-previous.json"


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _head(state: WorkflowState, raw: bytes) -> dict[str, object]:
    data = state.model_dump(mode="json")
    return {
        "run_id": Path(state.directory).name,
        "revision": state.revision,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "previous_sha256": state.previous_snapshot_sha256,
        "history": state.vista_history_record,
        "protection_sha256": _digest([data.get("protection_scope"), data.get("protection_history"), data.get("revision_policy")]),
        "budget_sha256": _digest(
            {key: value for key, value in data.items() if key.startswith(("remaining_", "reported_", "unconfirmed_", "request_attempts"))}
        ),
    }


def _verify_head(root: Path, state: WorkflowState, raw: bytes) -> None:
    pointer = root / _HEAD
    if state.schema_version == "shader_workflow_v1" and not pointer.exists():
        return
    if state.runtime_protocol != "round3/A/1" or state.schema_version != "shader_workflow_v2" or not pointer.is_file() or pointer.is_symlink():
        msg = "工作流版本、运行协议或最新提交凭据缺失, 拒绝使用旧快照"
        raise ValueError(msg)
    record = json.loads(pointer.read_bytes())
    if not isinstance(record, dict) or record != _head(state, raw):
        msg = "工作流与最新提交的版本、保护或预算身份不符, 请核对最后一次提交"
        raise ValueError(msg)


def _prepare(root: Path, state: WorkflowState) -> str | None:
    if state.schema_version != "shader_workflow_v2" or state.runtime_protocol != "round3/A/1":
        msg = "旧版工作流只读, 必须先按原始摘要迁移"
        raise ValueError(msg)
    source = root / WORKFLOW_FILE
    previous = None
    if source.exists():
        prior = source.read_bytes()
        original = WorkflowState.model_validate_json(prior)
        _verify_head(root, original, prior)
        previous = hashlib.sha256(prior).hexdigest()
        if original.directory != state.directory or original.revision + 1 != state.revision:
            msg = "工作流写入未接续当前提交版本"
            raise ValueError(msg)
        if original.schema_version == "shader_workflow_v1" and state.migrated_from != previous:
            msg = "旧版运行缺少迁移时的原始快照身份"
            raise ValueError(msg)
        if original.schema_version == "shader_workflow_v2" and _runtime(original) != _runtime(state):
            msg = "不允许在运行途中修改已冻结的执行策略"
            raise ValueError(msg)
        backup = root / _PREVIOUS
        temporary = backup.with_suffix(".tmp")
        temporary.write_bytes(prior)
        temporary.replace(backup)
    elif (root / _HEAD).exists():
        msg = "现有工作流缺少快照, 不能覆盖最新提交"
        raise ValueError(msg)
    write_snapshot(root / _PREPARE, {"revision": state.revision, "previous_sha256": previous})
    return previous


def _runtime(state: WorkflowState) -> tuple[object, ...]:
    return (
        state.runtime_protocol,
        state.template_reuse_pilot,
        state.allow_revision_patch,
        state.revision_mode,
        state.blind_review,
        state.observe_comparison,
        state.visual_memory,
    )


def _save(state: WorkflowState) -> WorkflowState:
    root = Path(state.directory)
    if any(
        (root / name).is_symlink()
        for name in (WORKFLOW_FILE, _PREPARE, _HEAD, _PREVIOUS, "workflow.tmp", "workflow-head.tmp", "workflow-previous.tmp", "workflow-prepare.tmp")
    ):
        msg = "不能向符号链接发布工作流"
        raise ValueError(msg)
    if (root / _PREPARE).exists():
        msg = "已有未结算的工作流提交, 禁止自动续写或重发请求"
        raise ValueError(msg)
    previous = _prepare(root, state)
    state = with_history(state.model_copy(update={"previous_snapshot_sha256": previous}))
    # 先备妥历史和快照, 最后发布唯一提交指针. 指针之前中断只能读原先确认的快照.
    payload = state.model_dump(mode="json")
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    write_snapshot(root / WORKFLOW_FILE, payload)
    write_snapshot(root / _HEAD, _head(state, raw))
    (root / _PREPARE).unlink()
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
    if (root / _PREPARE).exists():
        msg = "工作流提交尚未结算, 只可用 read_committed_workflow 查看上次确认稿"
        raise ValueError(msg)
    return _read_version(root, (root / WORKFLOW_FILE).read_bytes())


def _read_version(root: Path, raw: bytes) -> WorkflowState:
    state = WorkflowState.model_validate_json(raw)
    _verify_head(root, state, raw)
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


def read_committed_workflow(directory: Path) -> WorkflowState:
    """只读核查最新指针确认的原件, 不清理准备记录或继续外部操作.

    Args:
        directory: 原始运行目录.

    Returns:
        与最后提交指针完全匹配的当前或备份版本.

    Raises:
        ValueError: 无凭据或两份快照均不可信.
    """
    root = directory.resolve()
    if (root / _HEAD).is_file():
        for name in (WORKFLOW_FILE, _PREVIOUS):
            path = root / name
            if path.is_file() and not path.is_symlink():
                try:
                    return _read_version(root, path.read_bytes())
                except (OSError, ValueError):
                    continue
    msg = "无法核验最后提交的工作流, 请保留原件并核对外部备份"
    raise ValueError(msg)


def migrate_workflow(directory: Path, *, expected_revision: int, expected_sha256: str, template_reuse_pilot: bool) -> WorkflowState:
    """经独立核对最新原始快照和试点配置后, 显式将已结算的旧运行迁移到新版.

    Args:
        directory: 旧运行原始目录.
        expected_revision: 独立保留的最新已批准版本.
        expected_sha256: 与该版本对应的原始快照字节摘要.
        template_reuse_pilot: 已确认的原运行试点配置.

    Returns:
        写入新协议和来源摘要的首个新版本.

    Raises:
        ValueError: 来源不符、未结算或保护依据不完整.
    """
    from shader_deep.workflows.optimization_workflow.protection import (  # noqa: PLC0415  # 保护回读依赖本模块的制品路径校验.
        _history,
        active_locks,
        active_scope,
        lock_images,
    )

    root = directory.resolve()
    with _lock(root):
        state = read_workflow(root)
        if (
            state.schema_version != "shader_workflow_v1"
            or type(expected_revision) is not int
            or state.revision != expected_revision
            or _fingerprint(root / WORKFLOW_FILE) != expected_sha256
            or type(template_reuse_pilot) is not bool
        ):
            msg = "旧运行身份、原始版本、独立摘要或试点配置与迁移确认不符"
            raise ValueError(msg)
        if (
            state.inflight
            or state.pending_stage
            or state.pending_review_candidate_id
            or state.unconfirmed_requests
            or state.unconfirmed_request_details
            or state.autonomy_status == "running"
            or state.revision_status in {"generating", "pending"}
            or state.phase not in {"gate_a", "gate_b"}
        ):
            msg = "旧运行已终结或仍有未结算事项, 仅可查阅"
            raise ValueError(msg)
        _verify_legacy_reference(state)
        history = _history(state)
        locks = active_locks(state)
        if locks:
            lock_images(state, locks, state.time)
        if _fingerprint(_asset(root, state.reference_path)) != state.reference_sha256:
            msg = "旧版参考图身份已改变"
            raise ValueError(msg)
        migrated = state.model_copy(
            update={
                "schema_version": "shader_workflow_v2",
                "runtime_protocol": "round3/A/1",
                "template_reuse_pilot": template_reuse_pilot,
                "migrated_from": expected_sha256,
                "revision": state.revision + 1,
                "protection_history": history,
                "protection_scope": active_scope(state) if history else None,
            }
        )
        return _save(migrated)


def _verify_legacy_reference(state: WorkflowState) -> None:
    """避免用现有目录中的另一张 VISTA 图片为历史运行建立新身份."""
    if state.vista_reference_record is None:
        return
    image, _, _ = read_image(Path(state.directory) / "vista", state.vista_reference_record)
    if hashlib.sha256(image).hexdigest() != state.reference_sha256:
        msg = "旧运行 VISTA 参考图与原件不一致"
        raise ValueError(msg)
