"""只从参考图整理整图草案, 按冻结来源派生局部评审标准."""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING, Annotated, Generic, Self, TypeVar

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from pydantic import ConfigDict, Field, ValidationError, model_validator

from shader_deep.domain.local_probe import COMPOSITION_VERSIONS, LocalProbeBinding, probe_mechanism_ids, probe_target_refs, validate_patch_fragment
from shader_deep.domain.visual_review import (
    DIMENSION_IDS,
    CheckSource,
    DimensionCriteria,
    MemberId,
    PixelRegion,
    RequiredRegion,
    ReviewCoverage,
    ReviewModel,
    ReviewRequest,
    Text,
)
from shader_deep.infrastructure.llm.budget import budget_active
from shader_deep.infrastructure.llm.client import build_model
from shader_deep.infrastructure.llm.messages import _message
from shader_deep.infrastructure.llm.transport import invoke_with_transport_retry
from shader_deep.infrastructure.storage.generation_planning_inputs import bind_probe_dependencies
from shader_deep.infrastructure.storage.observation_package import ObservationSnapshot, read_observation_snapshot, reference_size

if TYPE_CHECKING:
    from pathlib import Path

    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import HumanMessage

    from shader_deep.domain.scene_observations import SceneObservations
    from shader_deep.domain.scene_planning import RiskProbe
    from shader_deep.domain.visual_review import BoundReviewCriteria
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage

ORGANIZER_PROMPT = (
    "只看本次参考图、E/F/R、上下文备注及用户要求, 为人整理可复核的整图标准。"
    "必须填写工具的六个顶层字段 content、layout、shape、color、surface、relations。"
    "每个字段只选一种形式。有适用要求时写一个带 checks 的对象。每条检查直接写清楚图上什么部位应呈现什么样子, 并附同一行的 source_ref。"
    "例如输入中的 F7 若描述圆形且能看见轮廓, 对应字段可填 "
    '"shape":{"checks":[{"check":"圆的外轮廓连续闭合","source_ref":"F7","region":null,"tolerance":null}]}。'
    "实际提交时使用这张图的事实和输入已有的 E/F/R ID。直接来自用户的要求可用 user_requirement。"
    "check 先写对象与属性, 要求独立对照原图和渲染。例如比较两图中每层弧线沿法向的宽度、两端点的位置。"
    "观察文本中的坐标、宽度、角度、RGB 等均可能是估计, 不把估计或自行设置的容差写成验收标准。"
    "用户确实给出具体数值时, 可直接复制整条要求作为 check。tolerance 仅逐字复制用户给出的容差要求, 含对象、方向及单位; 否则填 null。"
    "region 只用于定位取样区, 为原图左上原点、右下不含的矩形, 无法定位填 null。"
    "某维没有适用检查时只写具体 reason, 例如仅有单个物体时可填 "
    '"relations":{"reason":"画面只有一个独立物体, 没有遮挡或相邻关系可比"}。'
    "每个字段都需写完整的可核查要求或具体排除理由。"
)
_MEMBER_INSTRUCTIONS = (
    "每条检查还须填 member_id。能单独判断的成员与子要求各占一条, 写明具体成员、必要的上下文、适用条件和表现。"
    "member_id 使用该成员在本次观察中的 E 编号, source_ref 沿用直接依据的 E、F、R 或 user_requirement。"
    "例如同一条 R1 同时涉及两个球的透色, 分别列出各球的透色要求和对应窗口, 不把两球的判断合成一条。"
    "一个 check 只写一项能独立变化的要求。同成员同来源同区域还有其他要求时, 逐项写入 additional_checks 数组, 没有填 []。"
    "例如厚板直边、开孔位置、开孔大小各自独立检查。若窗口或维度不同, 另起一行, 不使用同一检查替代。"
    "整组构图关系另列一条, member_id 填 null。不能确定成员时也填 null, 禁止猜测。"
)


class SceneCriteriaDraft(ReviewModel):
    """编译后的六维草案, 也可回读旧版逐维输出."""

    dimensions: Annotated[tuple[DimensionCriteria, ...], Field(min_length=6, max_length=6)]
    required_regions: tuple[RequiredRegion, ...] = Field(default=(), description="顶层数组, 汇总六维检查的参考图矩形。")

    @model_validator(mode="after")
    def _region_bindings(self) -> Self:
        if any(len(row.source_refs) != len(row.required_checks) for row in self.dimensions):
            msg = "每个必查项须提供一个来源"
            raise ValueError(msg)
        checks = {(row.id, check) for row in self.dimensions for check in row.required_checks}
        seen = set()
        for item in self.required_regions:
            key = item.dimension, item.check
            if key not in checks or key in seen:
                msg = "每个区域必须唯一绑定到一个已有必查项"
                raise ValueError(msg)
            seen.add(key)
        return self


class _SceneCheck(ReviewModel):
    """一条参考图可直接核查、可追溯的要求."""

    check: Text
    source_ref: CheckSource
    region: PixelRegion | None
    tolerance: Text | None


class _MemberCheck(_SceneCheck):
    """新工作流为可独立评判的成员增加一列, 旧模型省略时不补猜."""

    member_id: MemberId | None = None
    additional_checks: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if len({self.check, *self.additional_checks}) != 1 + len(self.additional_checks):
            msg = "同一要求不能重复拆成多个检查"
            raise ValueError(msg)
        return self


_Check = TypeVar("_Check", bound=_SceneCheck)


class _Applicable(ReviewModel, Generic[_Check]):
    """该维度有可从参考图复核的检查."""

    checks: Annotated[tuple[_Check, ...], Field(min_length=1)]


class _Excluded(ReviewModel):
    """该维度不适用, 须给出具体原因."""

    reason: Text


class _SceneCriteriaSlots(ReviewModel, Generic[_Check]):
    """填写全部六个视觉维度, 每个维度提交 checks 或 reason."""

    model_config = ConfigDict(title="SceneCriteriaDraft")

    content: _Applicable[_Check] | _Excluded
    layout: _Applicable[_Check] | _Excluded
    shape: _Applicable[_Check] | _Excluded
    color: _Applicable[_Check] | _Excluded
    surface: _Applicable[_Check] | _Excluded
    relations: _Applicable[_Check] | _Excluded

    def compile(self) -> SceneCriteriaDraft:
        """用所属槽绑定每条检查的维度、来源和矩形, 保留原六维冻结合同."""
        dimensions = []
        regions = []
        for identity in DIMENSION_IDS:
            slot: _Applicable[_Check] | _Excluded = getattr(self, identity)
            if isinstance(slot, _Excluded):
                dimensions.append(DimensionCriteria(id=identity, excluded_checks=(slot.reason,)))
                continue
            # 各子要求共享来源、成员与取样框, 通过独立正文冻结为各自的检查键.
            rows = [
                (row, label)
                for row in slot.checks
                for label in ((row.check, *row.additional_checks) if isinstance(row, _MemberCheck) else (row.check,))
            ]
            members = tuple(row.member_id if isinstance(row, _MemberCheck) else None for row, _ in rows)
            checks = tuple(label for _, label in rows)
            # 共享同一要求的成员可以采用相同描述, 通过真实 E 编号分开检查与视图.
            labels = tuple(f"{text} [{member}]" if member and checks.count(text) > 1 else text for text, member in zip(checks, members, strict=True))
            dimensions.append(
                DimensionCriteria(
                    id=identity,
                    required_checks=labels,
                    source_refs=tuple(row.source_ref for row, _ in rows),
                    member_ids=members if any(members) else (),
                    tolerances=tuple(dict.fromkeys(row.tolerance for row in slot.checks if row.tolerance is not None)),
                )
            )
            regions.extend(
                RequiredRegion(dimension=identity, check=text, region=row.region)
                for text, (row, _) in zip(labels, rows, strict=True)
                if row.region is not None
            )
        return SceneCriteriaDraft(dimensions=tuple(dimensions), required_regions=tuple(regions))


class InvalidCriteriaOutputError(ValueError):
    """模型返回的标准无法通过草案结构或业务校验."""


def draft_scene_review_criteria(
    observation_dir: Path | ObservationSnapshot,
    request: str,
    *,
    model: BaseChatModel | None = None,
    previous: ReviewRequest | None = None,
    affected_sources: tuple[str, ...] = (),
    redraft_reason: str | None = None,
    member_checks: bool = False,
) -> ReviewRequest:
    """用一次模型调用生成供门禁 A 审阅和编辑的整图 V2 标准草案.

    Args:
        observation_dir: 已发布的固定观察包目录或来自本轮规划的已校验快照.
        request: 本轮用户要求.
        model: 可注入模型, 省略时读取当前服务配置.
        previous: 观察修订前人工批准的标准或未冻结草案.
        affected_sources: 在旧标准上允许修订或新增检查的来源 ID.
        redraft_reason: 门禁 A 针对参考图标准给出的人工重拟理由.
        member_checks: 新工作流按观察元素拆分可独立判断的成员要求.

    Returns:
        只有合法观察来源的标准草案, 尚未冻结.

    Raises:
        InvalidCriteriaOutputError: 模型返回的草案无法用于当前固定观察.
    """
    if not request.strip():
        msg = "整图标准需要非空用户要求"
        raise ValueError(msg)
    snapshot = observation_dir if isinstance(observation_dir, ObservationSnapshot) else read_observation_snapshot(observation_dir)
    manifest, observations, reference = snapshot.manifest, snapshot.observations, snapshot.reference_bytes
    width, height = reference_size(reference)
    reference_url = "data:image/png;base64," + base64.b64encode(reference).decode("ascii")
    inputs = {
        "observations": observations.model_dump(mode="json"),
        "context_notes": manifest.context_notes,
        "user_request": request,
        "reference_size": {"width": width, "height": height},
    }
    if redraft_reason and redraft_reason.strip():
        inputs["redraft_reason"] = redraft_reason.strip()
    if previous is not None:
        if previous.requirements != request or previous.scope != "scene":
            msg = "旧标准必须属于同一整图要求"
            raise ValueError(msg)
        inputs["revision"] = {
            "affected_sources": list(affected_sources),
            "previous_checks": [
                {"dimension": row.id, "check": text, "source_ref": ref}
                for row in previous.dimensions
                for text, ref in zip(row.required_checks, row.source_refs, strict=True)
                if ref in affected_sources
            ],
            "instruction": "仅输出受影响来源的新增或替换项及区域。未涉及的维度仅填 reason。程序会保留旧标准中无关的检查、区域和人工设置。",
        }
    message = _message(inputs, reference_url)
    organizer = model if model is not None else build_model()
    try:
        draft = _organize(organizer, message, member_checks=member_checks)
        criteria = _compile_criteria(draft, request, previous, set(affected_sources), width, height)
    except (OutputParserException, ValidationError) as exc:
        raise InvalidCriteriaOutputError(str(exc)) from exc
    try:
        validate_criteria_sources(criteria, observations)
    except ValueError as exc:
        raise InvalidCriteriaOutputError(str(exc)) from exc
    return criteria


# 只识别明确的量测语法。数量、源 ID、版本号及 3D 等标签仍按原文比较。
_NUMBER = r"[+-]?\d+(?:\.\d+)?"
_SERIES = rf"{_NUMBER}(?:\s*(?:→|~|\uFF5E|/|至|-)\s*{_NUMBER})*"
_TRIPLE = rf"{_NUMBER}\s*[,，]\s*{_NUMBER}(?:\s*[,，]\s*{_NUMBER}){{0,2}}"  # noqa: RUF001  # 识别全角坐标分隔符.
_MEASUREMENT = re.compile(
    rf"(?P<color>\#[a-f0-9]{{3}}(?:[a-f0-9]{{3}}(?:[a-f0-9]{{2}})?)?(?![a-f0-9])|rgba?\s*[≈=:(（]*\s*{_TRIPLE}[)）]?)"  # noqa: RUF001
    rf"|(?P<point>[（(]\s*(?:约\s*)?{_TRIPLE}\s*[）)])"  # noqa: RUF001  # 左右括号保留中英文位置表示.
    rf"|(?P<axis>(?<![a-z0-9_])[xy])\s*[≈=]?\s*{_SERIES}"
    rf"|(?P<value>{_SERIES})\s*(?P<unit>px|pixels?|像素|°|度|[%％])",  # noqa: RUF001  # 识别全角百分号.
    flags=re.IGNORECASE,
)
_ASSERTION = re.compile(rf"[±≤≥≈=<>]+\s*{_SERIES}|(?:大?约)\s*{_NUMBER}(?:\s*(?:→|~|/|至|-)\s*{_NUMBER})+")
_CLAUSE_END = re.compile(r"[。！？;；!?\n]+|\.(?=\s|$)|[，,](?!\s*[-+]?\d)")  # noqa: RUF001  # 核对原文, 须支持全角标点与数值元组.


def _request_clauses(request: str) -> set[str]:
    """仅认可完整原句或以显式标点分隔的完整要求, 防止在数字或否定词内部命中."""
    return {part.strip() for part in [request, *_CLAUSE_END.split(request)] if part.strip()}


def _compare_value(match: re.Match[str]) -> str:
    if match["color"] is not None:
        return "[两图取色值]"
    if match["point"] is not None:
        return "[两图坐标]"
    if match["axis"] is not None:
        return match["axis"] + "[两图坐标]"
    return f"[两图实测值,{match['unit']}]"


def _reference_check(check: str, claims: set[str]) -> str:
    """保留对象、数量、方向及限定语, 仅将无出处的测量表达转为双图测量."""
    if check in claims:
        return check
    # 先处理有单位的量测和坐标。残留的显式比较式/估值包含裸数时也不沿用。
    pieces = []
    for original in re.split(f"({_CLAUSE_END.pattern})", check):
        part = original
        if part.strip() not in claims:
            part = _MEASUREMENT.sub(_compare_value, part)
            part = _ASSERTION.sub("[两图实测值]", part)
            part = re.sub(r"(?:大?约|[±≤≥≈=<>]+)\s*(?=\[两图)", "", part)
        pieces.append(part)
    compared = "".join(pieces)
    return f"分别对照参考图与候选: {compared}" if compared != check else check


def _ground_draft(draft: SceneCriteriaDraft, request: str) -> SceneCriteriaDraft:
    """仅处理新生成的标准; 人工门禁输入及从磁盘载入的冻结标准保持原义."""
    dimensions = []
    labels = {}
    claims = _request_clauses(request)
    for row in draft.dimensions:
        raw = tuple(_reference_check(check, claims) for check in row.required_checks)
        # 多个不同的估计值有可能指向同一种比较; 保留每项各自的来源与采样区绑定。
        checks = tuple(f"{check} [核查项 {i}]" if raw.count(check) > 1 else check for i, check in enumerate(raw, 1))
        labels.update({(row.id, old): new for old, new in zip(row.required_checks, checks, strict=True)})
        tolerances = tuple(text for text in row.tolerances if text in claims)
        dimensions.append(row.model_copy(update={"required_checks": checks, "tolerances": tolerances}))
    regions = tuple(item.model_copy(update={"check": labels[item.dimension, item.check]}) for item in draft.required_regions)
    return SceneCriteriaDraft(dimensions=tuple(dimensions), required_regions=regions)


def _compile_criteria(
    draft: SceneCriteriaDraft, request: str, previous: ReviewRequest | None, affected: set[str], width: int, height: int
) -> ReviewRequest:
    draft = _ground_draft(draft, request)
    if previous is not None:
        return _merge_criteria(previous, draft, affected, width, height)
    return ReviewRequest(
        scope="scene",
        target="整图",
        requirements=request,
        dimensions=draft.dimensions,
        protocol="visual_review_v2",
        coverage=_scene_coverage(draft.required_regions, width, height),
    )


def _merge_criteria(previous: ReviewRequest, draft: SceneCriteriaDraft, affected: set[str], width: int, height: int) -> ReviewRequest:
    updated = {item.id: item for item in draft.dimensions}
    if updated.keys() != {row.id for row in previous.dimensions}:
        msg = "观察修订的标准草案必须逐一覆盖六个维度"
        raise InvalidCriteriaOutputError(msg)
    dimensions = []
    unchanged = set()
    replacements = set()
    for old in previous.dimensions:
        proposed = updated[old.id]
        kept = [(text, ref) for text, ref in zip(old.required_checks, old.source_refs, strict=True) if ref not in affected]
        added = [(text, ref) for text, ref in zip(proposed.required_checks, proposed.source_refs, strict=True) if ref in affected]
        unchanged.update((old.id, text) for text, _ in kept)
        replacements.update((old.id, text) for text, _ in added)
        if not added and len(kept) == len(old.required_checks):
            dimensions.append(old)
            continue
        dimensions.append(_revised_dimension(old, proposed, kept, added))
    retained = [row for row in previous.coverage.required_regions if (row.dimension, row.check) in unchanged] if previous.coverage else []
    retained.extend(row for row in draft.required_regions if (row.dimension, row.check) in replacements)
    return ReviewRequest.model_validate(
        {
            **previous.model_dump(mode="python"),
            "dimensions": tuple(dimensions),
            "coverage": _scene_coverage(tuple(retained), width, height),
            "samples": tuple(sample for sample in previous.samples if sample.reference_fact is None),
        }
    )


def _revised_dimension(
    old: DimensionCriteria, proposed: DimensionCriteria, kept: list[tuple[str, str]], added: list[tuple[str, str]]
) -> DimensionCriteria:
    checks = (*kept, *added)
    exclusions = old.excluded_checks if kept else proposed.excluded_checks
    if not checks and not exclusions:
        exclusions = old.excluded_checks or ("复核后该维度无适用必查项",)
    tolerances = old.tolerances if kept else ()
    if added:
        tolerances = tuple(dict.fromkeys((*tolerances, *proposed.tolerances)))
    return DimensionCriteria(
        id=old.id,
        required_checks=tuple(text for text, _ in checks),
        source_refs=tuple(ref for _, ref in checks),
        member_ids=_selected_members(old, kept) + _selected_members(proposed, added) if old.member_ids or proposed.member_ids else (),
        excluded_checks=exclusions,
        tolerances=tolerances,
    )


def _scene_coverage(regions: tuple[RequiredRegion, ...], width: int, height: int) -> ReviewCoverage | None:
    if not regions:
        return None
    canvas = PixelRegion(left=0, top=0, right=width, bottom=height)
    if any(not canvas.covers(item.region) for item in regions):
        msg = "整图标准的必查区域须位于固定参考 PNG 内"
        raise InvalidCriteriaOutputError(msg)
    return ReviewCoverage(reference_window=canvas, rendered_window=canvas, required_regions=regions)


def _organize(model: BaseChatModel, message: HumanMessage, *, member_checks: bool) -> SceneCriteriaDraft:
    options = {"method": "function_calling", "strict": True} if isinstance(model, ChatOpenAI) else {}
    schema = _SceneCriteriaSlots[_MemberCheck] if member_checks else _SceneCriteriaSlots[_SceneCheck]
    runner = model.with_structured_output(convert_to_openai_tool(schema, strict=True), **options)
    messages = [SystemMessage(content=ORGANIZER_PROMPT + (_MEMBER_INSTRUCTIONS if member_checks else "")), message]
    output = invoke_with_transport_retry(lambda: runner.invoke(messages), max_retries=2 if budget_active() else 0)
    if isinstance(output, dict) and "dimensions" in output:
        # 既有离线模型或旧集成返回的逐维合同仍须通过原有完整校验.
        return SceneCriteriaDraft.model_validate(output)
    return schema.model_validate(output).compile()


def _selected_members(criterion: DimensionCriteria, rows: list[tuple[str, str]]) -> tuple[str | None, ...]:
    members = dict(zip(criterion.required_checks, criterion.member_ids, strict=False))
    return tuple(members.get(check) for check, _ in rows)


def validate_criteria_sources(request: ReviewRequest, observations: SceneObservations) -> None:
    """校验标准或人工修订中的必查项都能追溯到固定观察或用户要求."""
    allowed = observations.identities | {"user_requirement"}
    owners = {ref: row.id for row in observations.elements for ref in (row.id, *row.feature_ids)}
    related = {item.id: {owners[ref] for ref in item.participants} for item in observations.relations}
    related["user_requirement"] = {item.id for item in observations.elements}
    for item in request.dimensions:
        if len(item.source_refs) != len(item.required_checks) or not set(item.source_refs) <= allowed:
            msg = f"{item.id}: 每个必查项须绑定本轮观察 ID 或 user_requirement"
            raise ValueError(msg)
        for source, member in zip(item.source_refs, item.member_ids, strict=False):
            if member is not None and not (member == owners.get(source) or member in related.get(source, set())):
                msg = f"{item.id}: 成员 {member} 不是来源 {source} 在本轮观察中的所属元素或关系参与者"
                raise ValueError(msg)


def _local_dimension(criterion: DimensionCriteria, source_refs: frozenset[str]) -> DimensionCriteria:
    retained = []
    excluded = list(criterion.excluded_checks)
    for check, source in zip(criterion.required_checks, criterion.source_refs, strict=True):
        if source in source_refs:
            retained.append((check, source))
        else:
            excluded.append(check)
    return DimensionCriteria(
        id=criterion.id,
        required_checks=tuple(check for check, _ in retained),
        source_refs=tuple(source for _, source in retained),
        member_ids=_selected_members(criterion, retained) if criterion.member_ids else (),
        excluded_checks=tuple(excluded),
        tolerances=criterion.tolerances if retained else (),
    )


class NoLocalReviewChecksError(ValueError):
    """当前冻结标准没有覆盖这个局部试验的必查项."""


def derive_local_review_request(
    scene_criteria: BoundReviewCriteria, probe: RiskProbe, observations: SceneObservations, target_region: PixelRegion, *, canvas: PixelRegion
) -> ReviewRequest:
    """从整图已冻结 V2 标准派生试验可查项, 其余明确排除."""
    scene = scene_criteria.request
    if scene.scope != "scene" or scene.protocol != "visual_review_v2":
        msg = "局部标准须从门禁 A 冻结的 V2 整图标准派生"
        raise ValueError(msg)
    validate_criteria_sources(scene, observations)
    sources = probe_target_refs(observations, probe.target_ids)
    if not canvas.covers(target_region):
        msg = "局部试验区域须位于复用的参考像素画布内"
        raise ValueError(msg)
    dimensions = tuple(_local_dimension(item, sources) for item in scene.dimensions)
    if not any(item.required_checks for item in dimensions):
        msg = "当前冻结标准没有覆盖这个局部目标的必查项"
        raise NoLocalReviewChecksError(msg)
    coverage = _local_coverage(scene.coverage, dimensions, target_region, canvas)
    retained = {(item.id, check) for item in dimensions for check in item.required_checks}
    keys = {item.stable_key for item in scene_criteria.checks if (item.dimension, item.check) in retained}
    return ReviewRequest(
        scope="local",
        protocol="visual_review_v2",
        target_kind="element" if probe.target_ids[0].startswith("E") else "feature",
        target=", ".join(probe.target_ids),
        requirements=scene.requirements,
        dimensions=dimensions,
        reference_region=target_region,
        rendered_region=target_region,
        conditions=scene.conditions,
        samples=tuple(
            sample
            for sample in scene.samples
            if target_region.covers(sample.reference_region)
            and target_region.covers(sample.rendered_region)
            and (sample.reference_fact is None or sample.reference_fact.member_key in keys)
        ),
        coverage=coverage,
    )


def _local_coverage(
    scene: ReviewCoverage | None, dimensions: tuple[DimensionCriteria, ...], target: PixelRegion, canvas: PixelRegion
) -> ReviewCoverage:
    inherited = {(item.dimension, item.check): item.region for item in scene.required_regions} if scene is not None else {}
    required = tuple(
        RequiredRegion(dimension=item.id, check=check, region=inherited.get((item.id, check), target))
        for item in dimensions
        for check in item.required_checks
    )
    if any(not canvas.covers(item.region) for item in required):
        msg = "局部试验保留的整图必查区域超出参考像素画布"
        raise ValueError(msg)
    return ReviewCoverage(reference_window=canvas, rendered_window=canvas, required_regions=required)


def bind_local_probe(
    package: PlanningPackage,
    sketch_id: str,
    probe: RiskProbe,
    scene_criteria: BoundReviewCriteria,
    target_region: PixelRegion,
    *,
    alternative_index: int | None = None,
    max_attempts: int = 3,
    solid_rgba: tuple[float, float, float, float] | None = None,
    proxy_context: str | None = None,
    baseline_glsl: str | None = None,
    patch_source: str | None = None,
) -> LocalProbeBinding:
    """以已审定目标和上下文固定试验, 机制与标准从上游制品派生."""
    from shader_deep.workflows.review import freeze_workflow_review  # noqa: PLC0415  # 复用整体工作流的 V2 冻结入口.

    if patch_source is not None:
        validate_patch_fragment(patch_source)
    observations = package.source.observations
    source = package.source
    scheme = package.select(sketch_id, alternative_index=alternative_index)
    methods = probe_mechanism_ids(observations, scheme, probe.target_ids)
    width, height = source.reference_dimensions
    canvas = PixelRegion(left=0, top=0, right=width, bottom=height)
    criteria = freeze_workflow_review(derive_local_review_request(scene_criteria, probe, observations, target_region, canvas=canvas))
    binding = LocalProbeBinding(
        composition_version=COMPOSITION_VERSIONS.get(probe.context_mode),
        **probe.model_dump(),
        planning_sha256=package.content_sha256,
        sketch_id=sketch_id,
        alternative_index=alternative_index,
        mechanism_ids=methods,
        width=width,
        height=height,
        time=package.source.constraints.time,
        target_region=target_region,
        criteria=criteria,
        max_attempts=max_attempts,
        solid_rgba=solid_rgba,
        proxy_context=proxy_context,
        baseline_glsl=baseline_glsl,
        patch_source=patch_source,
    )
    return bind_probe_dependencies(binding, package)
