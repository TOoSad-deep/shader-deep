"""从本次请求的带标签原图派生同位对照. 资格只在对应响应成功后提交."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from langchain.messages import HumanMessage, ToolMessage
from PIL import Image

from shader_deep.agents.generation.context import REVISION_PREVIEW_LABEL, _candidates, _metadata
from shader_deep.domain.blackboard import read_task
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
from shader_deep.infrastructure.storage.package_bytes import parse_json

if TYPE_CHECKING:
    from langchain.agents.middleware import ModelRequest

    from shader_deep.agents.generation.tools.session import RenderSession
    from shader_deep.domain.visual_review import PixelRegion


def _role(text: str, version: str) -> str | None:
    head = text.partition("\n")[0]
    if head in {f"完整参考图: 目标 {version}", f"参考图: 目标 {version}"}:
        return "reference"
    if head == REVISION_PREVIEW_LABEL:
        return "baseline"
    if head.startswith(("整图候选预览: ", "候选预览: ")):
        return head.split(": ", 1)[1]
    return _memory_role(text)


def _memory_role(text: str) -> str | None:
    try:
        meta = json.loads(text)
    except ValueError:
        return None
    if not isinstance(meta, dict) or "derived_from" in meta:
        return None
    if meta.get("label") == "reference":
        return "reference"
    if meta.get("label") == REVISION_PREVIEW_LABEL:
        return "baseline"
    return meta.get("source", {}).get("candidate_id") if isinstance(meta.get("source"), dict) else None


def _originals(context: HumanMessage, request: ModelRequest, version: str) -> dict[str, bytes]:
    originals: dict[str, bytes] = {}
    for message in request.messages:
        if not isinstance(message, ToolMessage) and message is not context:
            continue
        if not isinstance(message.content, list):
            continue
        for label, block in pairwise(message.content):
            if not isinstance(label, dict) or label.get("type") != "text" or not isinstance(block, dict) or block.get("type") != "image_url":
                continue
            url = block.get("image_url", {}).get("url", "")
            if url.startswith("data:image/png;base64,") and (role := _role(label.get("text", ""), version)):
                if role in {"reference", "baseline"} and message is not context:
                    continue
                if role in originals:
                    msg = "生成请求中同一图像角色重复"
                    raise ValueError(msg)
                originals[role] = base64.b64decode(url.partition(",")[2], validate=True)
    return originals


def reference_identity(session: RenderSession) -> str:
    """从固定原件取得参考身份, 不从待检查的上下文反推."""
    if isinstance(session.inputs, CapturedPlanningInputs):
        return session.inputs.binding.reference_sha256
    if session.memory:
        return session.memory.store.get(session.memory.reference).sha256
    if session.inputs:
        return hashlib.sha256(base64.b64decode(session.inputs.reference_url.partition(",")[2], validate=True)).hexdigest()
    if session.reference_copy is None:
        msg = "生成会话缺少固定参考副本"
        raise ValueError(msg)
    return hashlib.sha256(session.reference_copy.read_bytes()).hexdigest()


def _checked_context(session: RenderSession, request: ModelRequest) -> HumanMessage:
    contexts = [m for m in request.messages if isinstance(m, HumanMessage) and m.id == f"generation-context:{session.task_id}"]
    if len(contexts) != 1 or not isinstance(contexts[0].content, list) or not contexts[0].content:
        msg = "生成请求必须包含唯一的本轮任务上下文"
        raise ValueError(msg)
    meta = contexts[0].content[0]
    if not isinstance(meta, dict) or meta.get("type") != "text" or not isinstance(meta.get("text"), str):
        msg = "生成请求缺少任务正文"
        raise ValueError(msg)
    if session.memory:
        expected = session.memory.context_data()
    else:
        records = read_task(session.state, session.task_id)
        expected = json.loads(_metadata(session.state, records, _candidates(records), session.asset_root, session.inputs))
    actual = parse_json(meta["text"].encode())
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        msg = "生成请求的任务、授权或候选正文与固定材料不符"
        raise ValueError(msg)
    return contexts[0]


def _expected_previews(session: RenderSession, request: ModelRequest, context: HumanMessage) -> set[str]:
    if session.memory and isinstance(context.content, list):
        return session.memory.verified_previews(context.content[1:], list(request.messages)) & session.successful
    if not session.revision:
        return session.successful.copy()
    # 继承模式只常驻本轮最新成功稿, 允许额外补看指定旧稿.
    latest = next((key for key in reversed(session.state["candidates"]) if key in session.successful), None)
    return {key for key in (latest, session.recall_candidate) if key is not None and key in session.successful}


def _verified_preview(session: RenderSession, key: str, digest: str | None) -> bool:
    candidate = session.state["candidates"][key]
    if record := session.verifications.get(key):
        record.read_material(candidate)
        return digest == record.identity["preview_sha256"]
    return bool(candidate.preview_path and digest == hashlib.sha256(Path(candidate.preview_path).read_bytes()).hexdigest())


def _crop(png: bytes, region: PixelRegion) -> dict[str, object]:
    with Image.open(io.BytesIO(png)) as image, image.crop((region.left, region.top, region.right, region.bottom)) as crop, io.BytesIO() as buffer:
        crop.save(buffer, format="PNG")
        return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")}}


def _comparison_crops(session: RenderSession, images: dict[str, bytes], eligible: set[str]) -> list[HumanMessage]:
    revision = session.revision
    if not revision or not revision.policy or not eligible:
        return []
    regions = dict.fromkeys(region for target in revision.policy.targets if target.reliable for region in target.regions)
    blocks: list[str | dict[str, object]] = []
    for region in regions:
        if region.right - region.left == session.options.width and region.bottom - region.top == session.options.height:
            continue
        for key in ("reference", "baseline", *sorted(eligible)):
            label = {"same_region": region.model_dump(), "image": revision.candidate_id if key == "baseline" else key}
            blocks.append({"type": "text", "text": json.dumps(label)})
            blocks.append(_crop(images[key], region))
    return [HumanMessage(content=blocks)] if blocks else []


def comparison_materials(session: RenderSession, request: ModelRequest, reference_sha256: str) -> tuple[set[str], list[HumanMessage], bool]:
    """先校验实际装配的原件, 再为同次呈现的 R、B、C 附上同窗原像素裁片."""
    context = _checked_context(session, request)
    images = _originals(context, request, session.state["tasks"][session.task_id].target_version)
    digests = {key: hashlib.sha256(png).hexdigest() for key, png in images.items()}
    if digests.get("reference") != reference_sha256:
        msg = "生成请求缺少带正确标签的固定参考原图"
        raise ValueError(msg)
    revision = session.revision
    if revision and revision.policy:
        revision.verified_parent()
        if digests.get("baseline") != revision.policy.preview_sha256:
            if session.revision_presented_at is None and "baseline" not in images:
                return set(), [], False
            msg = "生成请求缺少正确的本轮修订起点预览"
            raise ValueError(msg)
    previews = _expected_previews(session, request, context)
    if not all(_verified_preview(session, key, digests.get(key)) for key in previews):
        msg = "生成请求的候选预览缺失或与渲染原件不符"
        raise ValueError(msg)
    if not revision or not revision.policy or not previews:
        return previews, [], bool(revision and revision.policy)
    eligible = {
        key for key in previews if (record := session.verifications.get(key)) and digests.get("reference") == record.evidence.digests.get("reference")
    }
    return eligible, _comparison_crops(session, images, eligible), True
