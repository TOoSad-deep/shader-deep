"""只绑定回环地址的本地 HTTP 界面, 限制来源、请求大小和文件范围."""

from __future__ import annotations

import fcntl
import hmac
import json
import secrets
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from langsmith.utils import tracing_is_enabled
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shader_deep.domain.exploration import ExplorationClassification, ExplorationRequest
from shader_deep.domain.visual_review import ReviewValidationError
from shader_deep.infrastructure.llm.client import model_configuration_status
from shader_deep.web.bench import Bench
from shader_deep.web.canvas import CanvasRuns
from shader_deep.web.jobs import ANALYSIS_PERSPECTIVES_MIGRATION, Jobs, Submission
from shader_deep.workflows.optimization_workflow.query import candidate_assessment, preview_protection

ASSETS = Path(__file__).parent / "assets"
STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
MAX_BODY = 34 * 1024 * 1024


class _CanvasImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    port: Literal["obs", "plan"]
    client_request_id: str = Field(default="", max_length=128)


class _WorkflowRevision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)


def _validation_message(error: ValidationError) -> str:
    """门禁校验显示有限字段错误, 不回传填写的值或完整异常."""
    issues = error.errors(include_input=False, include_url=False)
    if error.title in {"GateADecision", "GateBDecision"}:
        messages = []
        for issue in issues[:3]:
            location = issue["loc"][:-1] if issue["type"] == "extra_forbidden" else issue["loc"]
            path = ".".join(map(str, location)) or "决定"
            cause = issue.get("ctx", {}).get("error")
            message = issue["msg"]
            if isinstance(cause, ReviewValidationError) and cause.code == "conflicting_check":
                message = f"{cause.path} 同一检查项不能同时列为必查和排除"
            messages.append(f"{path} · {message}")
        return "门禁参数无效。 " + " / ".join(messages)
    for issue in issues:
        if issue["loc"] == () and issue["type"] == "value_error" and str(issue.get("ctx", {}).get("error", "")) == ANALYSIS_PERSPECTIVES_MIGRATION:
            return ANALYSIS_PERSPECTIVES_MIGRATION
    if issues and error.title != "Submission":
        issue = issues[0]
        field = ".".join(map(str, issue["loc"]))[:100] or "请求"
        return f"{field} · {issue['msg'][:240]}"
    return "参数无效, 请检查图片、要求和数值范围"


class LocalServer(ThreadingHTTPServer):
    """持有任务会话和页面操作令牌的本机服务器."""

    def __init__(self, port: int, directory: Path) -> None:
        """绑定本机端口, 输出制品只写入明确目录."""
        super().__init__(("127.0.0.1", port), Handler, bind_and_activate=False)
        self._resources = ExitStack()
        self._resources.callback(super().server_close)
        try:
            self.server_bind()
            self.origin = f"http://127.0.0.1:{self.server_port}"
            self.token = secrets.token_urlsafe(32)
            self.directory = directory.resolve()
            self._lock_directory()
            self.jobs = Jobs(self.directory)
            self._resources.callback(self.jobs.close)
            self.canvas = CanvasRuns(self.directory / "canvas")
            self._resources.callback(self.canvas.close)
            self.bench = Bench(self.jobs)
            self._resources.callback(self.bench.close)
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def _lock_directory(self) -> None:
        """同一输出目录仅由一个服务调度或恢复任务."""
        self.directory.mkdir(parents=True, exist_ok=True)
        lock = self._resources.enter_context((self.directory / ".studio.lock").open("a"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            msg = f"另一个工作台正在使用此输出目录: {self.directory}"
            raise OSError(msg) from error

    def server_close(self) -> None:
        """依次停止派发、回收工作进程、关闭监听并释放目录锁."""
        self._resources.close()


class Handler(BaseHTTPRequestHandler):
    """使用固定路由提供页面、任务快照与本会话制品."""

    server: LocalServer

    def setup(self) -> None:
        """限制客户端上传和请求的等待时间."""
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002  # 保留标准库覆盖方法的参数名.
        """轮询不写访问日志, 业务日志由子进程保留."""

    def _send(self, status: int, body: bytes, content: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
            "img-src 'self' blob: data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        self._write_response_body(body)

    def _write_response_body(self, body: bytes) -> None:
        try:
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 页面刷新或关闭会取消进行中的轮询, 此时没有连接可接收另一份错误响应.
            self.close_connection = True

    def _json(self, status: int, value: object) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _allowed(self) -> bool:
        return self.headers.get("Host") == self.server.origin.removeprefix("http://")

    def do_GET(self) -> None:
        """读取界面及快照, 不启动任何模型任务."""
        if not self._allowed():
            self._json(403, {"error": "请使用服务器显示的本机地址"})
            return
        try:
            self._get(unquote(urlsplit(self.path).path))
        except (KeyError, OSError):
            self._json(404, {"error": "页面、任务或文件不存在"})
        except ValueError as error:
            self._json(404, {"error": str(error)})

    def _page(self, path: str) -> None:
        if path == "/classic":
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self._write_response_body(b"")
            return
        page = (ASSETS / "studio.html").read_text(encoding="utf-8").replace("__TOKEN__", self.server.token)
        self._send(200, page.encode(), "text/html; charset=utf-8")

    def _get(self, path: str) -> None:
        if path in {"/", "/studio-v2.html", "/classic"}:
            self._page(path)
            return
        if path.count("/") == 1 and Path(path).suffix in STATIC_TYPES:
            asset = ASSETS / path[1:]
            self._send(200, asset.read_bytes(), STATIC_TYPES[asset.suffix])
            return
        match path.split("/")[1:]:
            case ["api", "environment"]:
                self._json(200, {"model": model_configuration_status(), "tracing": bool(tracing_is_enabled()), "output": str(self.server.directory)})
            case ["api", "jobs", *resource]:
                self._jobs_get(resource)
            case ["files", identity, *parts] if parts:
                self._artifact(self.server.jobs.items[identity].file("/".join(parts)))
            case ["api", "canvas", "runs"]:
                self._json(200, self.server.canvas.list_runs())
            case ["api", "canvas", "runs", identity]:
                self._json(200, self.server.canvas.snapshot(identity))
            case ["canvas-files", identity, node, port]:
                self._artifact(self.server.canvas.file(identity, node, port))
            case ["api", "bench", *resource]:
                self._bench_get(resource)
            case _:
                self._json(404, {"error": "页面不存在"})

    def _jobs_get(self, resource: list[str]) -> None:
        match resource:
            case []:
                with self.server.jobs.lock:
                    records = [job.snapshot() for job in reversed(self.server.jobs.items.values())]
                self._json(200, records)
            case [identity, "candidates", candidate_id, "assessment"]:
                state = self.server.jobs.items[identity].workflow_state()
                self._json(200, candidate_assessment(state, candidate_id))
            case _:
                self._json(404, {"error": "页面不存在"})

    def _bench_get(self, resource: list[str]) -> None:
        match resource:
            case ["catalog"]:
                self._json(200, self.server.bench.catalog())
            case ["batches"]:
                self._json(200, self.server.bench.batches())
            case ["batches", identity, "compare", baseline]:
                self._json(200, self.server.bench.compare(identity, baseline))
            case ["batches", identity, "reference", task]:
                self._send(200, self.server.bench.batch_reference(identity, task), "image/png")
            case ["batches", identity, "reference", task, index] if index.isdecimal():
                self._send(200, self.server.bench.batch_reference(identity, task, int(index)), "image/png")
            case ["batches", identity, "reference", task, "probe", index] if index.isdecimal():
                self._send(200, self.server.bench.batch_probe(identity, task, int(index)), "image/png")
            case ["reference", task]:
                self._send(200, self.server.bench.reference(task), "image/png")
            case ["reference", task, index] if index.isdecimal():
                self._send(200, self.server.bench.reference(task, int(index)), "image/png")
            case ["reference", task, "probe", index] if index.isdecimal():
                self._send(200, self.server.bench.probe(task, int(index)), "image/png")
            case _:
                self._json(404, {"error": "页面不存在"})

    def _artifact(self, path: Path) -> None:
        content = "image/png" if path.suffix == ".png" else "text/plain; charset=utf-8"
        self._send(200, path.read_bytes(), content)

    def do_POST(self) -> None:
        """要求页面令牌与同源请求后, 才能启动或停止任务."""
        token = self.headers.get("X-Shader-Token", "")
        if not self._allowed() or self.headers.get("Origin") != self.server.origin:
            self._json(403, {"error": "页面会话已失效, 请刷新页面"})
            return
        if not hmac.compare_digest(token.encode("utf-8"), self.server.token.encode("ascii")):
            self._json(403, {"code": "stale_session", "error": "页面会话已失效, 请刷新页面"})
            return
        try:
            self._post(self._request_body())
        except ValidationError as error:
            self._json(400, {"error": _validation_message(error)})
        except (ValueError, KeyError) as exc:
            self._json(400, {"error": str(exc)})
        except OSError:
            self._json(500, {"error": "本地文件或进程启动失败, 请检查输出目录权限"})

    def _request_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= MAX_BODY or self.headers.get("Content-Type") != "application/json":
            msg = "请求格式错误或图片过大"
            raise ValueError(msg)
        return self.rfile.read(length)

    def _post(self, body: bytes) -> None:
        match urlsplit(self.path).path.split("/")[1:]:
            case ["api", "jobs"]:
                job = self.server.jobs.start(Submission.model_validate_json(body))
                self._json(201, {"id": job.identity})
            case ["api", "stop", identity]:
                with self.server.jobs.lock:
                    self.server.jobs.items[identity].stop()
                self._json(200, {"ok": True})
            case ["api", "advance", identity]:
                replay = self.server.jobs.advance(identity, body)
                self._json(200 if replay else 202, {"ok": True, **(replay or {})})
            case ["api", "canvas", *resource]:
                self._canvas_post(resource, body)
            case ["api", ("explore" | "autonomy" | "protection-preview") as service, *resource]:
                self._workflow_control_post(service, resource, body)
            case ["api", "bench", "batches"]:
                self._json(201, self.server.bench.start(body))
            case ["api", "bench", "batches", identity, "grade"]:
                self._json(200, self.server.bench.grade(identity, body))
            case ["api", "bench", "batches", identity, "grade", "check"]:
                self.server.bench.check_grade(identity, body)
                self._json(200, {"ok": True})
            case ["api", "bench", "batches", identity, "stop"]:
                self._json(200, self.server.bench.stop(identity))
            case _:
                self._json(404, {"error": "操作不存在"})

    def _canvas_post(self, resource: list[str], body: bytes) -> None:
        match resource:
            case ["runs"]:
                self._json(201, self.server.canvas.start(body))
            case ["runs", identity, "stop"]:
                self._json(200, self.server.canvas.stop(identity))
            case ["runs", identity, "nodes", node, "import"]:
                request = _CanvasImport.model_validate_json(body)
                package = self.server.canvas.package(identity, node, request.port)
                job = self.server.jobs.import_directory(package, name=f"{identity}/{node}", client_request_id=request.client_request_id)
                self._json(201, {"id": job.identity})
            case _:
                self._json(404, {"error": "操作不存在"})

    def _workflow_control_post(self, service: str, resource: list[str], body: bytes) -> None:
        match service, resource:
            case "protection-preview", [identity]:
                with self.server.jobs.lock:
                    state = self.server.jobs.items[identity].workflow_state()
                if not state or len(body) > 256 * 1024:
                    msg = "工作流状态无效或门禁决定过大"
                    raise ValueError(msg)
                self._json(200, preview_protection(state, body))
            case "explore", [identity]:
                job = self.server.jobs.explore(identity, ExplorationRequest.model_validate_json(body))
                self._json(201, {"id": job.identity})
            case "explore", [identity, "classify"]:
                self.server.jobs.classify_exploration(identity, ExplorationClassification.model_validate_json(body))
                self._json(200, {"ok": True})
            case "autonomy", [identity, "run" | "cancel" as action]:
                request = _WorkflowRevision.model_validate_json(body)
                control = self.server.jobs.run_autonomy if action == "run" else self.server.jobs.cancel_autonomy
                control(identity, request.expected_revision)
                self._json(202, {"ok": True})
            case _:
                self._json(404, {"error": "操作不存在"})
