"""管理本地页面提交的子进程与制品, 不改变分析和生成协议."""

from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue, TypeAdapter, ValidationError, model_validator

from shader_deep.domain.visual_review import ReviewRequest
from shader_deep.infrastructure.storage.observation_package import read_observation_package
from shader_deep.infrastructure.storage.planning_package import read_planning_sketch
from shader_deep.infrastructure.storage.report_package import read_report_package, read_sketch
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.web.job_packages import OBSERVATION, PLANNING, PROMPT_LIMIT, import_package, package_summary, read_package_upload
from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision, WorkflowState
from shader_deep.workflows.optimization_workflow.acceptance import project_acceptance
from shader_deep.workflows.optimization_workflow.stages import _criteria_retry_available
from shader_deep.workflows.optimization_workflow.storage import WORKFLOW_FILE, _budget_gate_from_history

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_DIMENSION = 4096
TEXT_LIMIT = 24_000
LEGACY_PERSPECTIVES = 3
WORKFLOW_DECISION_ERROR = 2
ANALYSIS_PERSPECTIVES_MIGRATION = "分析已迁移为单 Agent 全图观察, 请移除 perspectives; 不再支持双视角."
JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
JSON_ARRAY = TypeAdapter(list[JsonValue])
MAX_WORKFLOW_DETAIL_BYTES = 512 * 1024
SUFFIXES = {".png", ".glsl", ".json", ".md", ".log", ".txt", ".jsonl"}


class Submission(BaseModel):
    """界面提交的有限参数, 不接受命令或任意本地路径."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    mode: Literal["generate", "analyze", "report", "workflow", "plan", "planned", "review", "import"]
    prompt: str = Field(min_length=1, max_length=PROMPT_LIMIT)
    image: str = Field(default="", max_length=MAX_IMAGE_BYTES * 4 // 3)
    rendered: str = Field(default="", max_length=MAX_IMAGE_BYTES * 4 // 3)
    review_task: dict[str, JsonValue] | None = None
    package_files: dict[str, str] = Field(default_factory=dict, max_length=32)
    source_package: str = Field(default="", max_length=1024)
    client_request_id: str = Field(default="", max_length=128)
    name: str = Field(default="", max_length=160)
    visual_memory: bool | None = None
    width: int | None = Field(default=None, ge=1, le=2048)
    height: int | None = Field(default=None, ge=1, le=2048)
    attempts: int = Field(default=3, ge=1, le=10)
    perspectives: int = Field(default=3, ge=2, le=3)
    source: str = ""
    sketch: str = ""
    alternative: int | None = Field(default=None, ge=0)
    background: str = Field(default="透明", min_length=1, max_length=1000)
    max_rounds: int | None = Field(default=None, ge=1, le=5)
    max_scene_attempts: int | None = Field(default=None, gt=0)
    max_model_calls: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    time: FiniteFloat | None = None

    @model_validator(mode="after")
    def _validate_analysis_mode(self) -> Submission:
        """旧视角值只在分析模式执行迁移检查."""
        if self.mode == "analyze" and self.perspectives != LEGACY_PERSPECTIVES:
            msg = ANALYSIS_PERSPECTIVES_MIGRATION
            raise ValueError(msg)
        return self


def _png(encoded: str) -> bytes:
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        msg = "无法读取 PNG 图片, 请重新选择"
        raise ValueError(msg) from exc
    _verify_png(data)
    return data


def _verify_png(data: bytes) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "PNG" or max(image.size) > MAX_DIMENSION or len(data) > MAX_IMAGE_BYTES:
                    msg = "请选择不超过 12 MB、边长不超过 4096 的 PNG 图片"
                    raise ValueError(msg)
                image.verify()
    except (OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        msg = "无法读取 PNG 图片, 请重新选择"
        raise ValueError(msg) from exc


def _tail(path: Path, offset: int = 0) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(max(offset, os.fstat(stream.fileno()).st_size - TEXT_LIMIT))
            return stream.read(TEXT_LIMIT).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _object(path: Path) -> dict[str, JsonValue]:
    try:
        return JSON_OBJECT.validate_json(path.read_bytes())
    except (OSError, ValueError):
        return {}


def _workflow_artifact(directory: Path, relative: str, asset: str | None) -> JsonValue:
    path = directory / relative
    try:
        path = (path / asset if asset is not None else path).resolve()
        if path.is_relative_to(directory) and path.is_file() and path.stat().st_size <= MAX_WORKFLOW_DETAIL_BYTES:
            parser = JSON_ARRAY if asset is not None else JSON_OBJECT
            return parser.validate_json(path.read_bytes())
    except (OSError, ValueError):
        return None
    return None


def _candidate_files(value: JsonValue) -> dict[str, JsonValue]:
    """从不完整的旧候选中取回可展示的制品索引."""
    if not isinstance(value, dict):
        return {}
    keys = ("id", "preview_path", "code_path", "render_record_path", "scope")
    return {key: text for key in keys if isinstance(text := value.get(key), str)}


def _archive_details(raw: dict[str, JsonValue], error: ValidationError) -> dict[str, JsonValue]:
    # 嵌套条目缺少必填字段也会使整组材料无法用于结构化展示.
    invalid = {issue["loc"][0] for issue in error.errors(include_input=False) if issue["loc"]}
    details = {key: value for key, value in raw.items() if key not in invalid}
    for key in ("current_candidate", "best_candidate"):
        if key in invalid and (candidate := _candidate_files(raw.get(key))):
            details[key] = candidate
    candidates = raw.get("candidates")
    if "candidates" in invalid and isinstance(candidates, list):
        details["candidates"] = [entry for item in candidates if (entry := _candidate_files(item))]
    return details


def _read_workflow_view(directory: Path, *, for_display: bool = False) -> tuple[dict[str, JsonValue], WorkflowState | None]:
    """只在网页展示时清理旧快照的无效字段; 决策核对原始版本."""
    raw = _object(directory / WORKFLOW_FILE)
    try:
        state = WorkflowState.model_validate(raw)
    except ValidationError as error:
        return (_archive_details(raw, error) if for_display else raw), None
    if Path(state.directory) != directory:
        return raw, None
    visible = _budget_gate_from_history(state)
    if visible.phase != state.phase:
        raw["phase"] = visible.phase
    return raw, visible


def _can_retry_criteria(state: WorkflowState | None) -> bool:
    return state is not None and _criteria_retry_available(state)


def _modified(path: Path | None) -> tuple[int, int] | None:
    try:
        stat = path.stat() if path is not None else None
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size) if stat is not None else None


def _parameter_names(directory: Path, state: dict[str, JsonValue]) -> list[JsonValue]:
    candidate = state.get("current_candidate")
    path = candidate.get("render_record_path") if isinstance(candidate, dict) else None
    record = _workflow_artifact(directory, path, None) if isinstance(path, str) else None
    specs = record.get("parameter_specs") if isinstance(record, dict) else None
    return [spec["name"] for spec in specs if isinstance(spec, dict) and isinstance(spec.get("name"), str)] if isinstance(specs, list) else []


@dataclass(frozen=True)
class ArchivedProcess:
    """已登记的任务退出状态, 没有可操作的子进程句柄."""

    code: int
    active_lock: Path | None = None

    def poll(self) -> int | None:
        """旧服务的 CLI 持锁期间视为在途, 锁随实际进程退出释放."""
        if self.active_lock is not None and self.active_lock.is_file():
            with self.active_lock.open("rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None
        return self.code


INTERRUPTED = -255
LEDGER = ".studio-job"
PROCESS_LOCK = ".studio-process"


@dataclass
class Job:
    """页面提交的独立运行, 退出后可用登记的任务标识继续查看制品."""

    identity: str
    root: Path
    request: Submission
    process: subprocess.Popen[bytes] | ArchivedProcess
    cancelled: bool = False
    decision_log_offset: int | None = None
    request_digest: str = ""
    _saved_exit: tuple[int | None, bool] | None = field(default=None, init=False, repr=False)
    _cached_key: tuple[object, ...] | None = field(default=None, init=False, repr=False)
    _cached_snapshot: dict[str, JsonValue] = field(default_factory=dict, init=False, repr=False)

    def save_exit(self, code: int | None) -> None:
        """登记已确认的退出码, 服务重启后仅恢复制品与人工门禁."""
        if not self.request_digest or self._saved_exit == (code, self.cancelled):
            return
        data = {
            "request": self.request.model_dump(mode="json", exclude_defaults=True),
            "digest": self.request_digest,
            "code": code,
            "cancelled": self.cancelled,
            "decision_log_offset": self.decision_log_offset,
        }
        write_snapshot(self.root / LEDGER, data)
        self._saved_exit = (code, self.cancelled)

    def status(self) -> str:
        """读取进程和业务终态, 保留部分完成与预算耗尽状态."""
        code = self.process.poll()
        self.save_exit(code)
        return self._status(code, self.details() if code is not None and not self.cancelled else {})

    def status_details(self) -> tuple[str, dict[str, JsonValue]]:
        """从一次制品读取返回任务状态和版本, 供工作台和评测登记."""
        code = self.process.poll()
        self.save_exit(code)
        details = self.details()
        return self._status(code, details), details

    def _status(self, code: int | None, details: dict[str, JsonValue]) -> str:
        if self.cancelled:
            return "cancelled"
        if code is None:
            return "settling" if isinstance(self.process, ArchivedProcess) else "running"
        if code == INTERRUPTED:
            return "interrupted"
        if self.request.mode == "workflow":
            return str(details["phase"]) if "phase" in details else "error"
        result = (
            _object(self.root / "stdout.txt").get("status")
            if self.request.mode in {"analyze", "plan", "review", "import"}
            else details.get("stop_reason")
        )
        return str(result) if result and code in (0, 1) else "completed" if code == 0 else "error"

    def details(self) -> dict[str, JsonValue]:
        """读取既有运行快照, 不把候选存在当作已选中."""
        details, _ = self._read_details(self._details_path())
        return details

    def _read_details(self, path: Path | None, *, for_display: bool = False) -> tuple[dict[str, JsonValue], WorkflowState | None]:
        if path is None:
            return {}, None
        if self.request.mode == "workflow":
            return _read_workflow_view(path.parent, for_display=for_display)
        return _object(path), None

    def _details_path(self) -> Path | None:
        if self.request.mode == "workflow":
            directory = self.workflow_directory()
            return directory / WORKFLOW_FILE if directory is not None else None
        return next((self.root / "output").glob("run-*/run.json"), None)

    def workflow_directory(self) -> Path | None:
        """从本任务独占输出目录定位流程快照."""
        matches = tuple((self.root / "output").glob("run-*/workflow.json"))
        return matches[0].parent if len(matches) == 1 and matches[0].resolve().is_relative_to(self.root) else None

    def _workflow_details(
        self, directory: Path, state: dict[str, JsonValue], workflow: WorkflowState | None, code: int | None
    ) -> dict[str, JsonValue]:
        details: dict[str, JsonValue] = {}
        if code is not None:
            details["criteria_retry_available"] = _can_retry_criteria(workflow)
            if state.get("phase") in ("gate_a", "gate_b"):
                # null 表示快照无法校验, 工作台仍可读取已有材料.
                details["review_only_gate"] = workflow.review_only_gate if workflow is not None else None
                details["comparison_only_gate"] = workflow.comparison_only_gate if workflow is not None else None
        if code == WORKFLOW_DECISION_ERROR and self.decision_log_offset is not None:
            failure = _tail(self.root / "stderr.log", self.decision_log_offset).strip().splitlines()
            details["decision_error"] = failure[-1] if failure else "决定未生效, 请核对当前门禁条件"
        for key, asset in (("planning_path", "sketches.json"), ("criteria_path", None)):
            value = state.get(key)
            if not isinstance(value, str):
                continue
            artifact = _workflow_artifact(directory, value, asset)
            if artifact is not None:
                details["sketches" if asset is not None else "criteria"] = artifact
        if state.get("phase") == "gate_b":
            details["parameter_names"] = _parameter_names(directory, state)
            if code is not None and workflow is not None and (acceptance := project_acceptance(workflow.current_candidate)) is not None:
                details["acceptance"] = acceptance.model_dump(mode="json")
        return details

    def report(self) -> Path | None:
        """只定位本任务已发布或通过校验导入的报告目录."""
        if self.request.mode not in {"analyze", "plan", "import"} or self.process.poll() is None:
            return None
        value = _object(self.root / "stdout.txt").get("report_dir")
        if not isinstance(value, str):
            return None
        path = Path(value).resolve()
        return path if path.is_relative_to(self.root) and (path / "manifest.json").is_file() else None

    def packages(self) -> dict[str, Path]:
        """仅从本任务正式发布的记录定位观察和规划, 工作流使用当前已固定的版本."""
        if self.process.poll() is None:
            return {}
        paths = [self.report()]
        if (directory := self.workflow_directory()) is not None:
            state = self.details()
            for key in ("observation_path", "planning_path"):
                relative = state.get(key)
                if isinstance(relative, str):
                    paths.append(directory / relative)
        return {
            p.relative_to(self.root).as_posix(): p
            for path in paths
            if path is not None and (p := path.resolve()).is_relative_to(self.root) and (p / "manifest.json").is_file()
        }

    def package_options(self) -> list[JsonValue]:
        """缺失或损坏的历史材料仍可下载, 仅完整包可供启动下游任务."""
        options: list[JsonValue] = []
        for path in self.packages().values():
            try:
                options.append(package_summary(path, self.root))
            except (OSError, ValueError):
                continue
        return options

    def _downloadable(self, path: Path) -> Path | None:
        if not path.is_file():
            return None
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root) or resolved.suffix not in SUFFIXES:
            return None
        # 交付暂存区可能留有中断时的半包; 列表与直接下载都只呈现发布后的文件.
        for location in (path, resolved):
            if not location.is_relative_to(self.root) or any(part.startswith(".delivery-") for part in location.relative_to(self.root).parts[:-1]):
                return None
        return resolved

    def file(self, relative: str) -> Path:
        """只允许下载本任务可见的制品, 并核对符号链接的实际位置."""
        path = self._downloadable(self.root / relative)
        if path is None:
            msg = "文件不存在或不属于本次任务"
            raise ValueError(msg)
        return path

    def url(self, path: Path) -> str:
        """生成当前任务制品的相对下载地址."""
        return f"/files/{self.identity}/{quote(path.relative_to(self.root).as_posix())}"

    def snapshot(self) -> dict[str, JsonValue]:
        """返回状态、日志与可下载制品, 不传输进程环境变量."""
        code = self.process.poll()
        self.save_exit(code)
        path = self._details_path()
        directory = path.parent if path is not None and self.request.mode == "workflow" else None
        log = self.root / "stderr.log"
        key = self._snapshot_key(code, path, directory, log) if code is not None else None
        if key is not None and key == self._cached_key:
            return self._cached_snapshot
        snapshot = self._read_snapshot(code, path, directory, log)
        self._cached_key = key
        self._cached_snapshot = snapshot if key is not None else {}
        return snapshot

    def _snapshot_key(self, code: int, path: Path | None, directory: Path | None, log: Path) -> tuple[object, ...]:
        trace = directory / "workflow-trace.jsonl" if directory is not None else None
        stdout = self.root / "stdout.txt" if self.request.mode in {"analyze", "plan", "review", "import"} else None
        return (self.process, code, self.cancelled, path, _modified(path), _modified(log), _modified(trace), _modified(stdout))

    def _read_snapshot(self, code: int | None, path: Path | None, directory: Path | None, log: Path) -> dict[str, JsonValue]:
        files: list[JsonValue] = [
            {"name": path.relative_to(self.root).as_posix(), "url": self.url(path)}
            for path in sorted(self.root.rglob("*"))
            if path.suffix in SUFFIXES and self._downloadable(path) is not None
        ]
        details, state = self._read_details(path, for_display=True)
        workflow = self._workflow_details(directory, details, state, code) if directory is not None else {}
        return {
            "id": self.identity,
            "mode": self.request.mode,
            "name": self.request.name,
            "source": self.request.source,
            "source_package": self.request.source_package,
            "packages": self.package_options(),
            "prompt": self.request.prompt,
            "status": self._status(code, details),
            "directory": str(self.root),
            "files": files,
            "log": _tail(log),
            "details": details,
            "workflow": workflow,
            **_report_details(self.report() if self.request.mode == "analyze" else None),
        }

    def stop(self) -> None:
        """终止本任务及其浏览器子进程, 保留已有文件并回收进程."""
        if isinstance(self.process, ArchivedProcess):
            if self.process.poll() is None:
                msg = "原服务已退出, 当前只能等待仍在执行的任务自行结束"
                raise ValueError(msg)
            return
        if self.process.poll() is not None:
            return
        self.cancelled = True
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()
        except ProcessLookupError:
            self.process.wait()
        self.save_exit(self.process.poll())


def _report_sketches(report: Path) -> list[JsonValue]:
    """按正式协议校验包, 观察阶段不读取不存在的草图文件."""
    protocol = _object(report / "manifest.json").get("schema_version")
    if protocol == "scene_observations_v1":
        read_observation_package(report)
        return []
    if protocol == "five_libraries_v1":
        _, libraries = read_report_package(report)
        return [item.model_dump(mode="json", exclude_none=True) for item in libraries.sketches]
    msg = f"无法读取未知分析报告协议: {protocol}"
    raise ValueError(msg)


def _report_details(report: Path | None) -> dict[str, JsonValue]:
    if report is None:
        return {"report": "", "sketches": [], "analysis_protocol": None}
    protocol = _object(report / "manifest.json").get("schema_version")
    try:
        sketches = _report_sketches(report)
        summary = (report / "README.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {"report": "分析报告不完整或无法读取。请查看该任务的归档文件。", "sketches": [], "analysis_protocol": protocol}
    return {"report": summary, "sketches": sketches, "analysis_protocol": protocol}


def _workflow_command(request: Submission, root: Path) -> list[str]:
    command = [sys.executable, "-u", "-m", "shader_deep.cli.workflow", "start", "--output-dir", str(root / "output")]
    for flag, value in (
        ("--max-rounds", request.max_rounds),
        ("--max-scene-attempts", request.max_scene_attempts),
        ("--max-model-calls", request.max_model_calls),
        ("--max-output-tokens", request.max_output_tokens),
        ("--time", request.time),
    ):
        if value is not None:
            command.append(f"{flag}={value}")
    if request.visual_memory is False:
        command.append("--no-visual-memory")
    return [*command, "--", str(root / "reference.png"), request.prompt]


def _render_overrides(request: Submission) -> list[str]:
    overrides = (("--width", request.width), ("--height", request.height), ("--time", request.time))
    return [f"{flag}={value}" for flag, value in overrides if value is not None]


def _planning_command(request: Submission, root: Path, report: Path | None) -> list[str]:
    common = [sys.executable, "-u", "-m"]
    output = ["--output-dir", str(root / "output")]
    if report is None:
        msg = "需要先选择上游报告"
        raise ValueError(msg)
    flags = _render_overrides(request)
    if request.mode == "plan":
        return [*common, "shader_deep.cli.planning", *output, *flags, "--", str(report), request.prompt]
    args = [
        *common,
        "shader_deep.cli.generation",
        *output,
        *flags,
        "--planning-report",
        str(report),
        "--sketch",
        request.sketch,
        "--max-attempts",
        str(request.attempts),
    ]
    if request.visual_memory:
        args.append("--visual-memory")
    if request.alternative is not None:
        args.extend(["--alternative", str(request.alternative)])
    return args


def _command(request: Submission, root: Path, report: Path | None) -> list[str]:
    if request.mode == "workflow":
        return _workflow_command(request, root)
    if request.mode in {"plan", "planned"}:
        return _planning_command(request, root, report)
    common = [sys.executable, "-u", "-m"]
    output = ["--output-dir", str(root / "output")]
    if request.mode == "review":
        return [
            *common,
            "shader_deep.cli.review",
            *output,
            "--task",
            str(root / "review-task.json"),
            "--",
            str(root / "reference.png"),
            str(root / "rendered.png"),
        ]
    module = "analysis" if request.mode == "analyze" else "generation"
    command = [sys.executable, "-u", "-m", f"shader_deep.cli.{module}", "--output-dir", str(root / "output")]
    positionals = [str(root / "reference.png"), request.prompt]
    if report is not None:
        positionals = [request.prompt]
        command.extend(["--report", str(report), "--sketch", request.sketch, f"--background={request.background}"])
        if request.alternative is not None:
            command.extend(["--alternative", str(request.alternative)])
    if request.mode != "analyze":
        command.extend([*_render_overrides(request), "--max-attempts", str(request.attempts)])
        if request.visual_memory:
            command.append("--visual-memory")
    return [*command, "--", *positionals]


class LaunchRejectedError(OSError):
    """固定 CLI 未能创建或执行, 本次请求可以原样重试."""


def _launch(root: Path, args: list[str]) -> subprocess.Popen[bytes]:
    # 父服务突然退出时, 由 CLI 持有相同的打开文件描述; 新服务据此等待实际退出, 不认领旧 PID.
    process = None
    try:
        with (root / PROCESS_LOCK).open("ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (root / "stdout.txt").open("wb") as output, (root / "stderr.log").open("ab") as errors:
                process = subprocess.Popen(  # noqa: S603  # 固定 Python 模块与参数, 不通过 shell.
                    args, stdout=output, stderr=errors, stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=(handle.fileno(),)
                )
    except OSError as exc:
        if process is None:
            msg = "本地进程未能启动, 可以重试提交"
            raise LaunchRejectedError(msg) from exc
        raise
    return process


def _restore_job(path: Path) -> Job:
    record = json.loads(path.read_bytes())
    request = Submission.model_validate(record["request"])
    code = record["code"]
    if code is not None and type(code) is not int:
        msg = "任务退出状态无效"
        raise ValueError(msg)
    process = ArchivedProcess(INTERRUPTED, path.parent / PROCESS_LOCK) if code is None else ArchivedProcess(code)
    job = Job(
        path.parent.name,
        path.parent,
        request,
        process,
        cancelled=record["cancelled"],
        decision_log_offset=record.get("decision_log_offset"),
        request_digest=record["digest"],
    )
    job._saved_exit = (code, job.cancelled)
    return job


def _digest(request: Submission) -> str:
    data = request.model_dump(mode="json", exclude_unset=True)
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Jobs:
    """串行启动本地任务, 互斥保护多个浏览器标签的提交."""

    def __init__(self, root: Path) -> None:
        """恢复已登记任务; 缺少退出凭据的旧进程只显示为中断."""
        self.root = root.resolve()
        self.items: dict[str, Job] = {}
        self.lock = threading.RLock()
        self.closed = False
        for path in sorted(self.root.glob(f"web-*/{LEDGER}"), key=lambda item: item.parent.stat().st_ctime_ns):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            try:
                job = _restore_job(path)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            self.items[job.identity] = job

    def _existing_request(self, request: Submission, digest: str) -> Job | None:
        if not request.client_request_id:
            return None
        for existing in self.items.values():
            if existing.request.client_request_id != request.client_request_id:
                continue
            if existing.request_digest != digest:
                msg = "该提交编号已绑定其他输入"
                raise ValueError(msg)
            return existing
        return None

    def start(self, request: Submission) -> Job:
        """校验输入后启动固定 CLI, 同时最多执行一个任务.

        Args:
            request: 已校验的页面参数.

        Returns:
            可轮询的独立任务.

        Raises:
            ValueError: 已有运行中任务或输入/报告无效.
        """
        with self.lock:
            if self.closed:
                msg = "服务正在关闭, 不再接受新任务"
                raise ValueError(msg)
            digest = _digest(request)
            existing = self._existing_request(request, digest)
            if existing is not None:
                return existing
            if request.mode != "import" and any(job.process.poll() is None for job in self.items.values()):
                msg = "已有任务正在运行, 请等待完成或先停止任务"
                raise ValueError(msg)
            report = self._source(request)
            saved = request.model_copy(update={"image": "", "rendered": "", "package_files": {}})
            if report is not None and request.mode in {"plan", "planned"}:
                saved.source_package = report.relative_to(self.items[request.source].root).as_posix()
                if request.mode == "planned":
                    saved.prompt = (report / "request.txt").read_text(encoding="utf-8").strip()[:PROMPT_LIMIT]
            self.root.mkdir(parents=True, exist_ok=True)
            root = Path(tempfile.mkdtemp(prefix="web-", dir=self.root))
            job = Job(root.name, root, saved, ArchivedProcess(INTERRUPTED, root / PROCESS_LOCK), request_digest=digest)
            try:
                self._prepare(root, request, report)
                command = None if request.mode == "import" else _command(request, root, report)
                job.save_exit(None)
            except BaseException:
                shutil.rmtree(root, ignore_errors=True)
                raise
            # 先发布可去重的登记记录. 跨过派发边界后, 即使回执失败也保留原记录和私有文件.
            self.items[job.identity] = job
            try:
                job.process = ArchivedProcess(0) if command is None else _launch(root, command)
            except OSError as exc:
                if isinstance(exc, LaunchRejectedError) or not (root / PROCESS_LOCK).exists():
                    # 仅确定尚未派发时回退占位. 已跨过进程创建边界的请求继续使用原任务身份.
                    del self.items[job.identity]
                    shutil.rmtree(root, ignore_errors=True)
                raise
            job.save_exit(job.process.poll())
            return job

    @staticmethod
    def _prepare(root: Path, request: Submission, source: Path | None) -> None:
        if request.mode == "import":
            source = import_package(root, request.package_files)
            manifest = _object(source / "manifest.json")
            try:
                ref = "observation/reference.png" if manifest.get("schema_version") == PLANNING else "reference.png"
                _verify_png((source / ref).read_bytes())
                package_summary(source, root)
            except OSError as exc:
                msg = "报告包协议与实际文件不一致"
                raise ValueError(msg) from exc
            write_snapshot(root / "stdout.txt", {"status": manifest.get("status"), "report_dir": str(source)})
        if source is None:
            data = _png(request.image)
        else:
            ref = "observation/reference.png" if _object(source / "manifest.json").get("schema_version") == PLANNING else "reference.png"
            data = (source / ref).read_bytes()
        (root / "reference.png").write_bytes(data)
        if request.mode == "review":
            if request.review_task is None:
                msg = "请提供包含六个维度的评审任务"
                raise ValueError(msg)
            (root / "rendered.png").write_bytes(_png(request.rendered))
            task = ReviewRequest.model_validate(request.review_task)
            (root / "review-task.json").write_text(task.model_dump_json(exclude_none=True), encoding="utf-8")

    def import_directory(self, directory: Path, *, name: str, client_request_id: str = "") -> Job:
        """从服务端已登记的节点材料导入报告, 与用户上传使用同一验证与去重逻辑.

        Args:
            directory: 调用方通过节点登记表验证的包目录.
            name: 展示名称.
            client_request_id: 可重试操作的身份.

        Returns:
            已校验并落盘的任务历史记录.
        """
        files = read_package_upload(directory)
        return self.start(Submission(mode="import", name=name, prompt="导入已发布报告", package_files=files, client_request_id=client_request_id))

    def advance(self, identity: str, decision: bytes) -> None:
        """在当前流程目录提交一次明确门禁动作."""
        with self.lock:
            job = self.items[identity]
            directory = job.workflow_directory()
            phase = job.status()
            if self.closed or job.request.mode != "workflow" or directory is None or phase not in {"gate_a", "gate_b", "blocked"}:
                msg = "当前任务未在人工门禁等待决策"
                raise ValueError(msg)
            if any(item.process.poll() is None for item in self.items.values()):
                msg = "请等待当前运行完成"
                raise ValueError(msg)
            if len(decision) > 256 * 1024:
                msg = "门禁决策超出大小限制"
                raise ValueError(msg)
            state, workflow = _read_workflow_view(directory)
            schema = GateBDecision if phase == "gate_b" else GateADecision
            selected = schema.model_validate_json(decision)
            if selected.expected_revision != state.get("revision"):
                msg = "门禁状态已变化, 请刷新后重新确认"
                raise ValueError(msg)
            if phase == "blocked" and (selected.action != "retry_criteria" or selected.reason is not None):
                msg = "受阻任务仅支持原样重试可恢复的标准草拟"
                raise ValueError(msg)
            if selected.action == "retry_criteria" and not _can_retry_criteria(workflow):
                msg = "当前任务无法重试标准草拟, 请检查运行状态与剩余额度"
                raise ValueError(msg)
            if selected.action == "retry_criteria" and bool(state.get("criteria_path")) != (selected.reason is not None):
                msg = "门禁 A 重新草拟评审标准需要填写原因" if state.get("criteria_path") else "重试失败的标准草拟时无需填写原因"
                raise ValueError(msg)
            with tempfile.NamedTemporaryFile(dir=job.root, suffix=".json", prefix="decision-", delete=False) as record:
                record.write(decision)
            job.decision_log_offset = (job.root / "stderr.log").stat().st_size
            previous_code = job.process.poll()
            job.save_exit(None)
            try:
                job.process = _launch(job.root, [sys.executable, "-u", "-m", "shader_deep.cli.workflow", "advance", str(directory), record.name])
            except BaseException:
                detached = ArchivedProcess(INTERRUPTED, job.root / PROCESS_LOCK)
                if detached.poll() is None:
                    job.process = detached
                else:
                    job.save_exit(previous_code)
                raise
            job.cancelled = False

    def _source(self, request: Submission) -> Path | None:
        if request.mode in {"plan", "planned"}:
            job = self.items.get(request.source)
            paths = job.packages() if job is not None else {}
            expected = OBSERVATION if request.mode == "plan" else PLANNING
            matches = [
                path
                for key, path in paths.items()
                if (not request.source_package or request.source_package == key) and _object(path / "manifest.json").get("schema_version") == expected
            ]
            if len(matches) != 1:
                msg = f"请选择可用的 {expected} 上游报告"
                raise ValueError(msg)
            if request.mode == "planned":
                read_planning_sketch(matches[0], request.sketch, alternative_index=request.alternative)
            else:
                read_observation_package(matches[0])
            return matches[0]
        if request.mode != "report":
            return None
        job = self.items.get(request.source)
        report = job.report() if job is not None else None
        if report is None:
            msg = "请先完成分析, 再选择该分析报告中的草图"
            raise ValueError(msg)
        if _object(report / "manifest.json").get("schema_version") == "scene_observations_v1":
            read_observation_package(report)
            msg = "观察报告尚需 M/S 规划, 不能直接选择草图生成."
            raise ValueError(msg)
        read_sketch(report, request.sketch, alternative=request.alternative)
        return report

    def close(self) -> None:
        """服务器退出时停止仍在运行的任务."""
        with self.lock:
            self.closed = True
            for job in self.items.values():
                if not isinstance(job.process, ArchivedProcess):
                    job.stop()
                job.save_exit(job.process.poll())
