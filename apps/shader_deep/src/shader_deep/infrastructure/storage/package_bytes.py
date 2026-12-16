"""正式文件包的字节身份、路径限制和 JSON 解码."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from pydantic import JsonValue


def content_sha256(contents: Mapping[str, bytes]) -> str:
    """按文件名和长度边界计算字节集合的稳定身份."""
    digest = hashlib.sha256()
    for name in sorted(contents):
        content = contents[name]
        digest.update(name.encode("utf-8") + b"\0" + len(content).to_bytes(8, "big") + content)
    return digest.hexdigest()


def package_asset(directory: Path, name: str, *, allow_internal_links: bool = False) -> Path:
    """定位协议文件并拒绝路径逃逸. 历史读取可允许包内软链接."""
    path = directory / name
    if not path.resolve().is_relative_to(directory.resolve()):
        msg = f"报告文件超出包目录, 路径不合法: {name}"
        raise ValueError(msg)
    if not allow_internal_links:
        for part in (path, *path.parents):
            if part == directory:
                break
            if part.is_symlink():
                msg = f"报告文件路径含符号链接: {name}"
                raise ValueError(msg)
    return path


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            msg = f"JSON 对象键重复: {key}"
            raise ValueError(msg)
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    msg = f"JSON 不允许 {value}"
    raise ValueError(msg)


def parse_json(content: bytes) -> JsonValue:
    """解析正式 JSON 文件, 拒绝重复键与非有限值."""
    return json.loads(content, object_pairs_hook=_unique_object, parse_constant=_nonfinite)
