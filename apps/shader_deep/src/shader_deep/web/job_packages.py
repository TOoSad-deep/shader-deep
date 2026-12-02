"""为本地网页接收固定协议文件并列出可继续运行的已发布包."""

from __future__ import annotations

import base64
import binascii
import json
from typing import TYPE_CHECKING

from shader_deep.infrastructure.storage.observation_package import read_observation_package
from shader_deep.infrastructure.storage.planning_inputs import OBSERVATION_FILES, package_asset
from shader_deep.infrastructure.storage.planning_package import PLANNING_FILES, read_planning_package

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic import JsonValue

OBSERVATION = "scene_observations_v1"
PLANNING = "scene_planning_v1"
PACKAGE_LIMIT = 24 * 1024 * 1024
PROMPT_LIMIT = 8000


def read_package_upload(directory: Path) -> dict[str, str]:
    """按正式文件集合读取上游模块登记的包, 拒绝符号链接与超限材料.

    Args:
        directory: 由服务端节点登记表定位的报告目录.

    Returns:
        用于普通导入流程的文件内容映射.

    Raises:
        ValueError: 路径、协议或大小无效.
    """
    manifest = package_asset(directory, "manifest.json")
    if manifest.stat().st_size > PACKAGE_LIMIT:
        msg = "报告清单超出大小限制"
        raise ValueError(msg)
    metadata = json.loads(manifest.read_bytes())
    protocol = metadata.get("schema_version") if isinstance(metadata, dict) else ""
    files = {PLANNING: PLANNING_FILES, OBSERVATION: OBSERVATION_FILES}.get(protocol) if isinstance(protocol, str) else None
    if not files:
        msg = "需要正式观察包或规划包"
        raise ValueError(msg)
    paths = {name: package_asset(directory, name) for name in files}
    if sum(path.stat().st_size for path in paths.values()) > PACKAGE_LIMIT:
        msg = "报告包不能超过 24 MB"
        raise ValueError(msg)
    return {name: base64.b64encode(path.read_bytes()).decode("ascii") for name, path in paths.items()}


def import_package(directory: Path, uploads: dict[str, str]) -> Path:
    """从白名单文件创建并回读一个独立的观察或规划包.

    Args:
        directory: 新任务私有的空目录.
        uploads: 包内相对路径及原始文件的 base64 内容.

    Returns:
        通过正式读取器校验的报告目录.

    Raises:
        ValueError: 上传超限、文件名与协议不符或正式校验失败.
    """
    if set(uploads) not in (set(OBSERVATION_FILES), set(PLANNING_FILES)):
        msg = "请选择已发布观察包或规划包的目录, 检查 manifest.json 和完整协议文件"
        raise ValueError(msg)
    if sum(map(len, uploads.values())) > (PACKAGE_LIMIT + 2) // 3 * 4:
        msg = "报告包不能超过 24 MB"
        raise ValueError(msg)
    report = directory / "report"
    for name, encoded in uploads.items():
        target = report / name
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.write_bytes(base64.b64decode(encoded, validate=True))
        except (binascii.Error, UnicodeError) as exc:
            msg = f"报告文件编码无效: {name}"
            raise ValueError(msg) from exc
    return report


def package_summary(report: Path, root: Path) -> dict[str, JsonValue]:
    """读取正式包身份和可选方案, 用于上游材料选择器.

    Args:
        report: 已登记在本次任务内的报告目录.
        root: 所属任务目录.

    Returns:
        稳定的包内相对路径、协议和草图.

    Raises:
        ValueError: 包不完整或协议不适用.
    """
    metadata = json.loads((report / "manifest.json").read_bytes())
    protocol = metadata.get("schema_version") if isinstance(metadata, dict) else None
    sketches: list[JsonValue] = []
    prompt = ""
    if protocol == PLANNING:
        pack = read_planning_package(report)
        sketches.extend(item.model_dump(mode="json") for item in pack.report.sketches)
        prompt = pack.source.request[:PROMPT_LIMIT]
    elif protocol == OBSERVATION:
        read_observation_package(report)
    else:
        msg = "需要已发布的 scene_observations_v1 或 scene_planning_v1 包"
        raise ValueError(msg)
    return {"path": report.relative_to(root).as_posix(), "protocol": protocol, "sketches": sketches, "prompt": prompt}
