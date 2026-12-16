"""记录请求装配、SDK 发送边界、工具返回与预算事实, 不保存报文或隐藏推理."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, TypeVar

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tracers.context import register_configure_hook
from langchain_core.utils.function_calling import convert_to_openai_tool

from shader_deep.infrastructure.storage.package_bytes import parse_json

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    import httpx2
    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain_core.messages import BaseMessage
    from langchain_openai import ChatOpenAI

_T = TypeVar("_T")
_WRITE = Lock()
_FILE = "model-trace.jsonl"
_WORKFLOW: ContextVar[Callable[[dict[str, object]], None] | None] = ContextVar("trace_workflow", default=None)
_CALL: ContextVar[RequestEvidence | None] = ContextVar("trace_model_request", default=None)
_INPUT_GUARD: ContextVar[_InputGuard | None] = ContextVar("trace_model_input", default=None)
# 在 LangChain 查询缓存前核对实际传入的消息. 只有当前角色请求注册回调, 不改写模型或共享连接.
register_configure_hook(_INPUT_GUARD, inheritable=False)


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _identity(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", value):
        return value
    return None


def _label(text: str) -> dict[str, object]:
    """只读取程序的图片引用和整数裁剪参数, 不记录整段标签."""
    info: dict[str, object] = {"label_sha256": _digest(text)}
    if text.startswith(("候选预览: ", "起始基线预览: ", "整图候选预览: ")):
        info.update(role="candidate", candidate_id=_identity(text.splitlines()[0].split(": ", 1)[1]))
    elif text.startswith("本轮固定修订基线预览"):
        info["role"] = "baseline"
    elif text.startswith(("参考", "原图", "完整参考图", "REFERENCE")):
        info["role"] = "reference"
    elif text.startswith(("候选", "渲染图", "CANDIDATE")):
        info["role"] = "candidate"
    elif text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return info
        _add_source(info, data)
    return info


def _add_source(info: dict[str, object], data: dict) -> None:
    if "reference_crop_id" in data:
        info["role"] = "reference_crop"
    if data.get("scope") == "whole_scene" or "reference_sha256" in data or "reference_size" in data:
        info["role"] = "reference"
    if isinstance(data.get("same_region"), dict):
        info["role"] = "comparison_crop"
        info["image"] = _identity(data.get("image"))
        info["region"] = {k: v for k, v in data["same_region"].items() if k in {"left", "right", "top", "bottom"} and type(v) is int}
    for key in ("material_id", "reference_crop_id", "record"):
        if item := _identity(data.get(key)):
            info[key] = item
    source = data.get("source")
    if isinstance(source, dict):
        role = source.get("operation") or source.get("role")
        if role == "本轮固定修订基线预览":
            role = "baseline"
        candidate_id = _identity(source.get("candidate_id"))
        info.update(role="candidate" if candidate_id else _identity(role), candidate_id=candidate_id)
    parent = data.get("derived_from")
    if isinstance(parent, dict) and isinstance(parent.get("region"), dict):
        info["parent"] = _identity(parent.get("material_id"))
        info["region"] = {k: v for k, v in parent["region"].items() if k in {"x", "y", "width", "height"} and type(v) is int}


def _image_sha(value: object) -> str | None:
    url = value.get("url") if isinstance(value, dict) else value
    if isinstance(url, str) and url.startswith("data:image/") and ";base64," in url:
        try:
            return hashlib.sha256(base64.b64decode(url.split(",", 1)[1], validate=True)).hexdigest()
        except binascii.Error:
            return None
    return None


def _text_part(text: str) -> dict[str, object]:
    """仅消除 JSON 的排版和键序差异, 保留源码、字符串、数值类型与数组次序."""
    part: dict[str, object] = {"text_sha256": _digest(text)}
    if text.lstrip().startswith(("{", "[")):
        # 非 JSON 正文和带重复键的歧义对象只能逐字匹配.
        with suppress(ValueError):
            part["json_sha256"] = _digest(parse_json(text.encode()))
    return part


def _message(role: str, content: object, tool_call_id: object = None) -> dict[str, object]:
    parts: list[dict[str, object]] = []
    label = ""
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, dict) and block.get("type") == "image_url":
            parts.append({"image_sha256": _image_sha(block.get("image_url")), **_label(label)})
            label = ""
        elif isinstance(block, str) or (isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)):
            label = block if isinstance(block, str) else block["text"]
            parts.append(_text_part(label))
    row: dict[str, object] = {"role": _identity(role), "parts": parts, "tool_call_id": _identity(tool_call_id)}
    if tool_call_id is not None:
        row["tool_call_sha256"] = _digest(tool_call_id)
    return row


def _manifest(messages: Sequence[BaseMessage]) -> list[dict[str, object]]:
    return [_message(m.type, m.content, getattr(m, "tool_call_id", None)) for m in messages]


def _materials(messages: list[dict[str, object]]) -> str:
    """绑定用户和工具的消息边界、回读身份、正文及有序图像, 不比较网关的系统角色或推理格式."""
    rows = []
    for message in messages:
        role = message["role"]
        blocks = message["parts"]
        if not isinstance(blocks, list):
            continue
        parts = []
        for part in blocks:
            if "image_sha256" in part:
                parts.append(("image", part["image_sha256"]))
            elif role in {"user", "human", "tool"}:
                parts.append(("text", part.get("json_sha256", part["text_sha256"])))
        if parts:
            rows.append(("user" if role == "human" else role, message.get("tool_call_sha256"), parts))
    return _digest(rows)


class _InputGuard(BaseCallbackHandler):
    """在本次模型接口检查传入材料, 不把本地调用或缓存记成 HTTP 发送."""

    raise_error = True
    run_inline = True

    def on_chat_model_start(self, serialized: dict, messages: list[list[BaseMessage]], **kwargs: object) -> None:
        """重试、缓存查询和注入模型都须核对实际收到的消息."""
        del serialized, kwargs
        if audit := current_evidence():
            for batch in messages:
                audit.finish = None
                audit.check_materials(_manifest(batch), "model_input")


@contextmanager
def trace_workflow(emit: Callable[[dict[str, object]], None]) -> Iterator[None]:
    """将本阶段的物理回执和各独立运行的索引关联到工作流."""
    token = _WORKFLOW.set(emit)
    stage_token = _CALL.set(RequestEvidence(None, 1, "workflow"))
    try:
        yield
    finally:
        _CALL.reset(stage_token)
        _WORKFLOW.reset(token)


def _write(directory: Path | None, row: dict[str, object]) -> None:
    with _WRITE:
        if directory is not None:
            row.update(role_run=directory.name, logical_id=f"{directory.name}:{row['logical_call']}")
            with (directory / _FILE).open("a", encoding="utf-8") as log:
                log.write(json.dumps(row, ensure_ascii=False) + "\n")
        if (emit := _WORKFLOW.get()) is not None:
            # 长清单保留在子运行, 主追踪只关联索引. 无独立运行的标准和诊断直接记入主追踪.
            if directory is not None:
                row = {**{k: v for k, v in row.items() if k != "messages"}, "trace_sha256": _digest(row)}
                row["evidence_file"] = str(directory / _FILE)
            emit(row)


@dataclass
class RequestEvidence:
    """用装配时固定的材料摘要逐次核对模型接口和原生 SDK 发送边界."""

    directory: Path | None
    logical_call: int
    role: str
    expected_materials: str | None = None
    sends: int = 0
    finish: str | None = None
    boundary: str | None = None

    def emit(self, kind: str, **fields: object) -> None:
        """按逻辑请求追加一个脱敏事件."""
        _write(self.directory, {"role": self.role, "logical_call": self.logical_call, "kind": kind, **fields})

    def check_materials(self, messages: list[dict[str, object]], boundary: str) -> str:
        """发生冲突时只记两份摘要, 不保存可能被替换的标签、正文或图片."""
        self.boundary = None
        actual = _materials(messages)
        if self.expected_materials is not None and actual != self.expected_materials:
            self.emit("material_conflict", boundary=boundary, expected_sha256=self.expected_materials, observed_sha256=actual)
            msg = "模型请求正文、图像或材料身份与装配时不一致"
            raise ValueError(msg)
        self.boundary = boundary
        return actual

    def cache_hit(self) -> None:
        """缓存只能证明本次本地输入已核对, 不追加发送次数."""
        if self.expected_materials is not None and self.boundary != "model_input":
            msg = "缓存回放缺少本次模型输入核验"
            raise ValueError(msg)
        self.boundary = "cache"
        self.emit("cache_hit", physical_attempts=0, material_sha256=self.expected_materials)

    def sending(self, request: httpx2.Request, reservation: int | None) -> None:
        """OpenAI SDK 每次实际调用 HTTP 客户端前核对最终 JSON."""
        payload = json.loads(request.content)
        messages = [_message(m.get("role"), m.get("content"), m.get("tool_call_id")) for m in payload.get("messages", [])]
        material_sha256 = self.check_materials(messages, "sdk_send")
        self.sends += 1
        self.finish = None
        tools = payload.get("tools", [])
        limit = payload.get("max_tokens", payload.get("max_completion_tokens"))
        self.emit(
            "transport_attempt",
            boundary="sdk_send",
            physical_attempt=self.sends,
            reservation=reservation,
            messages=messages,
            material_sha256=material_sha256,
            tools_sha256=_digest(tools),
            output_limit=limit if type(limit) is int else None,
            payload_sha256=_digest(
                (messages, tools, limit, payload.get("model"), payload.get("stream"), [m.get("tool_calls") for m in payload.get("messages", [])])
            ),
        )

    def received(self, response: dict) -> None:
        """识别供应方结束标记, 不将流中的中间块当成功."""
        choices = response.get("choices")
        if choices and (finish := choices[0].get("finish_reason")):
            self.finish = _identity(finish)
            self.emit("response_terminal", physical_attempt=self.sends, finish=self.finish, response_sha256=_digest(response.get("id")))

    def complete(self, response: ModelResponse) -> bool:
        """区分本地返回、带缓存证据的回放和真实 SDK 传输."""
        if self.expected_materials is not None and self.boundary is None:
            msg = "模型回复缺少本次请求的材料核验"
            raise ValueError(msg)
        message = next((m for m in reversed(response.result) if isinstance(m, AIMessage)), None)
        if message is None:
            self.emit("response_unknown")
            msg = "模型没有返回可核实消息"
            raise ModelAPIError(msg)
        finish = message.response_metadata.get("finish_reason") or self.finish
        complete = finish in ("stop", "tool_calls") or (finish is None and self.boundary in {"model_input", "injected_call"})
        status = "complete" if complete else "truncated" if finish == "length" else "unconfirmed"
        self.emit(
            "model_return",
            status=status,
            finish=_identity(finish),
            transport="sdk" if self.boundary == "sdk_send" else "cache" if self.boundary == "cache" else "unknown",
            material_boundary=self.boundary,
            material_sha256=self.expected_materials,
            physical_attempts=self.sends if self.sends or self.boundary == "cache" else None,
            response_sha256=_digest(message.id),
            answer_sha256=_digest(message.text),
            calls=[
                {"name": _identity(call["name"]), "id": _identity(call.get("id")), "arguments_sha256": _digest(call.get("args"))}
                for call in [*message.tool_calls, *message.invalid_tool_calls]
            ],
        )
        if not complete and finish != "length":
            msg = "模型未返回完整响应, 不登记材料呈现"
            if finish is None:
                raise ModelAPIError(msg)
            raise ValueError(msg)
        return complete


@contextmanager
def model_evidence(
    directory: Path, role: str, logical_call: int, request: ModelRequest, attempts: dict[int, int] | None = None
) -> Iterator[RequestEvidence]:
    """把同步或异步角色的装配清单与重试、用量及最终响应关联."""
    messages = _manifest([*([request.system_message] if request.system_message else []), *request.messages])
    audit = RequestEvidence(directory, logical_call, role, _materials(messages))
    if attempts is not None:
        audit.sends = attempts.get(logical_call, 0)
    token = _CALL.set(audit)
    guard_token = _INPUT_GUARD.set(_InputGuard())
    try:
        tools = [convert_to_openai_tool(tool) for tool in request.tools]
        audit.emit(
            "assembled",
            messages=messages,
            material_sha256=audit.expected_materials,
            tools_sha256=_digest(tools),
            tools=[item.get("function", {}).get("name") for item in tools],
        )
        yield audit
    except BaseException as error:
        audit.emit("model_failure", error_type=type(error).__name__, physical_attempts=audit.sends or None)
        raise
    finally:
        if attempts is not None:
            attempts[logical_call] = audit.sends
        _INPUT_GUARD.reset(guard_token)
        _CALL.reset(token)


def current_evidence() -> RequestEvidence | None:
    """无角色包装的标准与诊断请求直接记入本阶段主追踪."""
    return _CALL.get()


@contextmanager
def trace_tool(directory: Path, logical_call: int, call: dict) -> Iterator[Callable[[_T], _T]]:
    """保留同批每次调用、被拒及失败的对应关系."""

    def record(kind: str, **fields: object) -> None:
        _write(
            directory,
            {"kind": kind, "logical_call": logical_call, "tool_call_id": _identity(call.get("id")), "tool": _identity(call.get("name")), **fields},
        )

    def finished(result: _T) -> _T:
        if not isinstance(result, ToolMessage):
            record("tool_return", status="command")
            return result
        data: object = None
        if isinstance(result.content, str) and result.content.startswith("{"):
            try:
                data = json.loads(result.content)
            except ValueError:
                data = None
        details = data if isinstance(data, dict) else {}
        code = _identity(details.get("status") or details.get("code"))
        refused = (
            result.status == "error"
            or (code or "").startswith("invalid_")
            or code in {"already_finished", "continue_refining", "read_limit", "attempt_limit", "rewrite_reason_required", "use_scoped_edit", "error"}
        )
        record(
            "tool_return",
            refused=refused,
            status=result.status,
            code=code,
            candidate_id=_identity(details.get("candidate_id")),
            result_sha256=_digest(result.content),
        )
        return result

    record("tool_call", arguments_sha256=_digest(call.get("args")))
    try:
        yield finished
    except BaseException as error:
        record("tool_failure", error_type=type(error).__name__)
        raise


def attach_transport(model: ChatOpenAI, audit: RequestEvidence, attempt: Callable[[], int | None], *, asynchronous: bool) -> None:
    """只改请求副本的 SDK 发送钩子, 共享连接和调用方客户端均保持原样."""
    # 已进入原生调用, 不能沿用缓存查询前的本地检查或前一次失败的发送证据.
    audit.boundary = None
    root = (model.root_async_client if asynchronous else model.root_client).with_options()
    send = root._send_request

    def observed(request: httpx2.Request, **kwargs: object) -> object:
        audit.sending(request, attempt())
        try:
            return send(request, **kwargs)
        except BaseException as error:
            audit.boundary = None
            audit.emit("transport_failure", physical_attempt=audit.sends, error_type=type(error).__name__)
            raise

    async def async_observed(request: httpx2.Request, **kwargs: object) -> object:
        audit.sending(request, attempt())
        try:
            return await send(request, **kwargs)
        except BaseException as error:
            audit.boundary = None
            audit.emit("transport_failure", physical_attempt=audit.sends, error_type=type(error).__name__)
            raise

    root._send_request = async_observed if asynchronous else observed
    if asynchronous:
        model.root_async_client, model.async_client = root, root.chat.completions
    else:
        model.root_client, model.client = root, root.chat.completions


def observe_injection(messages: Sequence[BaseMessage], reservation: int, output_limit: int) -> None:
    """记录注入模型接口真正收到的材料, 传输次数保持未知."""
    if audit := current_evidence():
        manifest = _manifest(messages)
        digest = audit.check_materials(manifest, "injected_call")
        audit.emit(
            "injected_call", messages=manifest, material_sha256=digest, output_limit=output_limit, reservation=reservation, physical_attempts=None
        )
