"""记录试点实际送入聊天模型的规划与生成材料指纹."""

from __future__ import annotations

import base64
import binascii
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256
from threading import Lock
from typing import TYPE_CHECKING

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage
from langchain_core.tracers.context import register_configure_hook

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from langchain_core.messages import BaseMessage

_PNG_PREFIX = "data:image/png;base64,"
_PLANNING_BLOCK_COUNT = 2
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _canonical_digest(value: object) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _image_digest(block: object) -> str | None:
    if not isinstance(block, dict) or block.get("type") != "image_url":
        return None
    image = block.get("image_url")
    url = image.get("url") if isinstance(image, dict) else None
    if not isinstance(url, str) or not url.startswith(_PNG_PREFIX):
        return None
    try:
        data = base64.b64decode(url[len(_PNG_PREFIX) :], validate=True)
    except (binascii.Error, ValueError):
        return None
    return sha256(data).hexdigest() if data.startswith(b"\x89PNG\r\n\x1a\n") else None


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _planning_receipt(payload: dict[str, object], blocks: list[str | dict[str, object]]) -> dict[str, object] | None:
    observation = payload.get("observation_sha256")
    notes = payload.get("context_notes")
    if (
        payload.get("scope") != "whole_scene"
        or not isinstance(payload.get("observations"), dict)
        or not isinstance(payload.get("generation_constraints"), dict)
        or not _is_digest(observation)
        or not isinstance(notes, list)
        or not all(isinstance(note, str) for note in notes)
    ):
        return None
    reference = _image_digest(blocks[1]) if len(blocks) == _PLANNING_BLOCK_COUNT else None
    if reference is None:
        return None
    return {
        "stage": "planning",
        "observation_sha256": observation,
        "context_notes_sha256": _canonical_digest(notes),
        "reference_sha256": reference,
    }


def _generation_receipt(payload: dict[str, object]) -> dict[str, object] | None:
    scheme = payload.get("planning_scheme")
    if payload.get("kind") != "generation_task_context" or not isinstance(scheme, dict) or scheme.get("schema_version") != "scene_planning_v1":
        return None
    planning, observation, selected = (scheme.get(key) for key in ("content_sha256", "observation_sha256", "selected"))
    if not _is_digest(planning) or not _is_digest(observation) or not isinstance(selected, dict):
        return None
    return {
        "stage": "generation",
        "planning_sha256": planning,
        "observation_sha256": observation,
        "selected_sha256": _canonical_digest(selected),
    }


def _receipt(message: BaseMessage) -> dict[str, object] | None:
    if not isinstance(message, HumanMessage) or not isinstance(message.content, list) or not message.content:
        return None
    blocks = message.content
    head = blocks[0]
    if not isinstance(head, dict) or head.get("type") != "text" or not isinstance(head.get("text"), str):
        return None
    try:
        payload = json.loads(head["text"])
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if message.id and message.id.startswith("generation-context:"):
        return _generation_receipt(payload)
    return _planning_receipt(payload, blocks)


class _ReceiptHandler(BaseCallbackHandler):
    run_inline = True

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()

    def on_chat_model_start(
        self,
        serialized: dict[str, object],  # noqa: ARG002 回调基类规定的关键字参数.
        messages: list[list[BaseMessage]],
        **_kwargs: object,
    ) -> None:
        """只将程序注入的业务材料指纹追加到运行回执."""
        for batch in messages:
            for message in batch:
                if receipt := _receipt(message):
                    receipt["recorded_at"] = datetime.now(UTC).isoformat()
                    with self._lock, self._path.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(receipt) + "\n")


_handler: ContextVar[_ReceiptHandler | None] = ContextVar("template_reuse_receipt_handler", default=None)
register_configure_hook(_handler, inheritable=True)


@contextmanager
def capture_request_receipts(path: Path) -> Iterator[None]:
    """为当前工作流记录请求摘要, 离开后停止捕获."""
    token = _handler.set(_ReceiptHandler(path))
    try:
        yield
    finally:
        _handler.reset(token)
