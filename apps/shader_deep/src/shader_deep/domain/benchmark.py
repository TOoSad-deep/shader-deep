"""评测基准数据集的领域模型、跨文件引用校验与脱敏输入视图."""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from shader_deep.domain.shader_parameters import (
    ParameterSpec,
    UniformValue,
    resolve_uniforms,
)
from shader_deep.domain.visual_review import (  # noqa: TC001  # Pydantic 运行时读取基础约束别名.
    Digest,
    DimensionId,
    FiniteTime,
    Text,
)

SCHEMA_VERSION = "shader_benchmark_v1"
CategoryId = Literal["C1", "C2", "C3", "C4", "C5", "C6", "C7"]
ComplexityLevel = Literal["S1", "S2", "S3"]
EvalMode = Literal["appearance", "mechanism", "boundary"]
AssetMediaType = Literal["image", "gif", "video"]
AssetScope = Literal["whole_image", "local_only", "boundary"]
ExpectedBoundaryOutcome = Literal["report_gaps", "partial_delivery", "stop_blocked"]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
RelativePath = Annotated[str, StringConstraints(strict=True, min_length=1, pattern=r"\S")]


class BenchmarkModel(BaseModel):
    """评测数据集不可变领域基类, 拒绝未知字段与非有限浮点."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class BenchmarkValidationError(ValueError):
    """携带可定位路径的数据集领域校验错误."""

    def __init__(self, code: str, path: str, message: str) -> None:
        """保存错误码、字段路径和中文诊断说明."""
        self.code, self.path, self.message = code, path, message
        super().__init__(f"{path}: {message}")


def _require(condition: bool, code: str, path: str, message: str) -> None:  # noqa: FBT001  # 内部断言辅助首参数为校验条件.
    if not condition:
        raise BenchmarkValidationError(code, path, message)


def _check_safe_relative(value: str, path: str) -> None:
    parts = value.split("/")
    _require(not value.startswith("/") and "\\" not in value, "unsafe_path", path, "必须使用正斜杠相对路径")
    _require(all(part not in {"", ".", ".."} for part in parts), "unsafe_path", path, "相对路径不能包含空段或上级目录跳转")


def _check_unique(values: tuple[str, ...], path: str, label: str) -> None:
    seen: set[str] = set()
    for item in values:
        _require(item not in seen, "duplicate_id", path, f"{label}重复: {item}")
        seen.add(item)


class BenchmarkKeyframe(BenchmarkModel):
    """时变素材的单个固定关键帧."""

    path: RelativePath
    time_seconds: FiniteTime
    frame_index: NonNegativeInt
    sha256: Digest | None = None

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _check_safe_relative(self.path, "/keyframe/path")
        _require(self.time_seconds >= 0.0, "negative_time", "/keyframe/time_seconds", "关键帧时间不能为负数")
        return self


class BenchmarkAsset(BenchmarkModel):
    """独立视觉素材元数据; 与具体评测题目解耦."""

    id: Text
    title: Text
    media_type: AssetMediaType
    path: RelativePath
    sha256: Digest
    width: PositiveInt
    height: PositiveInt
    scope: AssetScope
    provenance: Text
    source: Text | None = None
    thumbnail: RelativePath | None = None
    preview_path: RelativePath | None = None
    original_path: RelativePath | None = None
    keyframes: tuple[BenchmarkKeyframe, ...] = ()
    duration_seconds: FiniteTime | None = None
    review_note: Text | None = None
    # 真值 GLSL 仅用于离线维护与隔离核查, 禁止进入 Agent 输入视图.
    oracle_glsl_path: RelativePath | None = None
    oracle_glsl_sha256: Digest | None = None

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _check_safe_relative(self.path, f"/assets/{self.id}/path")
        for field_name in ("thumbnail", "preview_path", "original_path", "oracle_glsl_path"):
            value = getattr(self, field_name)
            if value is not None:
                _check_safe_relative(value, f"/assets/{self.id}/{field_name}")
        if self.media_type in {"gif", "video"}:
            _require(bool(self.keyframes), "missing_keyframes", f"/assets/{self.id}/keyframes", "动效素材至少需要 1 帧关键帧")
        if self.duration_seconds is not None:
            _require(self.duration_seconds > 0.0, "invalid_duration", f"/assets/{self.id}/duration_seconds", "时长必须大于 0")
        _require(
            self.oracle_glsl_sha256 is None or self.oracle_glsl_path is not None,
            "orphan_oracle_digest",
            f"/assets/{self.id}/oracle_glsl_sha256",
            "提供真值摘要时必须同时提供 oracle_glsl_path",
        )
        return self


class VariantProbe(BenchmarkModel):
    """机理题的变参对照探针, 用于验证 uniform 联动行为."""

    label: Text
    reference_path: RelativePath
    reference_sha256: Digest | None = None
    base_uniforms: dict[str, UniformValue]
    alternate_uniforms: dict[str, UniformValue]
    expected_effect: Text

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _check_safe_relative(self.reference_path, "/variant_probe/reference_path")
        _require(bool(self.base_uniforms) and bool(self.alternate_uniforms), "empty_uniforms", "/variant_probe", "变参探针必须提供基准与对照赋值")
        return self


class BoundaryExpectation(BenchmarkModel):
    """契约边界题的期望交付与防躺平观察要求."""

    missing_inputs: Annotated[tuple[Text, ...], Field(min_length=1)]
    allowed_outcomes: Annotated[tuple[ExpectedBoundaryOutcome, ...], Field(min_length=1)]
    allowed_approximation: Text | None = None
    must_still_observe: tuple[Text, ...] = ()


class TaskAcceptance(BenchmarkModel):
    """评测题目的视觉验收范围与检查锚点."""

    review_scope: Literal["local", "scene"] = "scene"
    target_kind: Literal["feature", "element"] | None = None
    focus: Text
    must_have_checks: Annotated[tuple[Text, ...], Field(min_length=1)]
    excluded_checks: tuple[Text, ...] = ()
    focus_dimensions: tuple[DimensionId, ...] = ()
    boundary: BoundaryExpectation | None = None

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require(
            (self.review_scope == "local") == (self.target_kind is not None),
            "invalid_review_scope",
            "/acceptance/target_kind",
            "局部评审必须提供 feature 或 element, 整图评审省略 target_kind",
        )
        _check_unique(self.focus_dimensions, "/acceptance/focus_dimensions", "重点维度")
        return self


class BenchmarkTask(BenchmarkModel):
    """单道评测题目; 支持同一素材派生多道不同主考点的题目."""

    id: Text
    asset_id: Text
    primary_category: CategoryId
    secondary_tags: tuple[CategoryId, ...] = ()
    complexity: ComplexityLevel
    eval_mode: EvalMode
    paired_with: Text | None = None
    generation_prompt: Text
    eval_times: Annotated[tuple[FiniteTime, ...], Field(min_length=1)] = (0.0,)
    uniform_specs: tuple[ParameterSpec, ...] = ()
    variant_probes: tuple[VariantProbe, ...] = ()
    acceptance: TaskAcceptance

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _check_unique(self.secondary_tags, f"/tasks/{self.id}/secondary_tags", "辅助分类标签")
        _require(
            self.primary_category not in self.secondary_tags,
            "overlapping_category",
            f"/tasks/{self.id}/secondary_tags",
            "辅助分类不能重复包含主分类",
        )
        _require(self.paired_with != self.id, "self_pair", f"/tasks/{self.id}/paired_with", "对照组不能指向题目自身")
        _require(all(t >= 0.0 for t in self.eval_times), "negative_eval_time", f"/tasks/{self.id}/eval_times", "评测时间点不能为负数")
        self._validate_mode_and_probes()
        return self

    def _validate_mode_and_probes(self) -> None:
        if self.eval_mode == "boundary":
            _require(
                self.acceptance.boundary is not None,
                "missing_boundary_expectation",
                f"/tasks/{self.id}/acceptance/boundary",
                "边界题必须声明缺失输入与允许交付范围",
            )
        if not self.variant_probes:
            return
        _require(bool(self.uniform_specs), "missing_uniform_specs", f"/tasks/{self.id}/uniform_specs", "包含变参探针时必须声明 uniform_specs")
        for index, probe in enumerate(self.variant_probes):
            self._validate_probe_uniforms(probe, index)

    def _validate_probe_uniforms(self, probe: VariantProbe, index: int) -> None:
        try:
            resolve_uniforms(self.uniform_specs, probe.base_uniforms)
            resolve_uniforms(self.uniform_specs, probe.alternate_uniforms)
        except ValueError as exc:
            code = "invalid_probe_uniforms"
            path = f"/tasks/{self.id}/variant_probes/{index}"
            msg = str(exc)
            raise BenchmarkValidationError(code, path, msg) from exc


class BenchmarkSuite(BenchmarkModel):
    """命名评测套件, 如 smoke 或 core 回归集."""

    id: Text
    title: Text
    description: Text
    task_ids: Annotated[tuple[Text, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _check_unique(self.task_ids, f"/suites/{self.id}/task_ids", "套件题目")
        return self


class BenchmarkDatasetManifest(BenchmarkModel):
    """测试集顶层清单, 记录版本与相对分片路径."""

    schema_version: Literal["shader_benchmark_v1"] = SCHEMA_VERSION
    dataset_id: Text
    version: Text
    purpose: Text
    asset_root: Text
    assets_file: RelativePath = "assets.json"
    task_files: Annotated[tuple[RelativePath, ...], Field(min_length=1)]
    suite_files: tuple[RelativePath, ...] = ()

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require("\\" not in self.asset_root, "unsafe_path", "/manifest/asset_root", "asset_root 必须使用正斜杠")
        _check_safe_relative(self.assets_file, "/manifest/assets_file")
        for index, item in enumerate(self.task_files):
            _check_safe_relative(item, f"/manifest/task_files/{index}")
        for index, item in enumerate(self.suite_files):
            _check_safe_relative(item, f"/manifest/suite_files/{index}")
        _check_unique(self.task_files, "/manifest/task_files", "题目文件")
        _check_unique(self.suite_files, "/manifest/suite_files", "套件文件")
        return self


class AgentBenchmarkInput(BenchmarkModel):
    """供 Agent 执行消费的脱敏题目视图, 不含真值 GLSL 与评分答案."""

    task_id: Text
    asset_id: Text
    primary_category: CategoryId
    complexity: ComplexityLevel
    reference_image_path: Text
    keyframe_paths: tuple[Text, ...] = ()
    width: PositiveInt
    height: PositiveInt
    generation_prompt: Text
    eval_times: tuple[FiniteTime, ...]
    uniform_specs: tuple[ParameterSpec, ...] = ()


class BenchmarkDataset(BenchmarkModel):
    """通过全部跨文件引用与契约一致性检查的完整测试集."""

    manifest: BenchmarkDatasetManifest
    assets: Annotated[tuple[BenchmarkAsset, ...], Field(min_length=1)]
    tasks: Annotated[tuple[BenchmarkTask, ...], Field(min_length=1)]
    suites: tuple[BenchmarkSuite, ...] = ()

    @model_validator(mode="after")
    def _validate_references(self) -> Self:
        _check_unique(tuple(item.id for item in self.assets), "/assets", "素材 ID")
        _check_unique(tuple(item.id for item in self.tasks), "/tasks", "题目 ID")
        _check_unique(tuple(item.id for item in self.suites), "/suites", "套件 ID")
        asset_map = {item.id: item for item in self.assets}
        task_map = {item.id: item for item in self.tasks}
        self._validate_tasks(asset_map, task_map)
        self._validate_suites(task_map)
        return self

    def _validate_tasks(self, asset_map: dict[str, BenchmarkAsset], task_map: dict[str, BenchmarkTask]) -> None:
        for task in self.tasks:
            _require(task.asset_id in asset_map, "missing_asset", f"/tasks/{task.id}/asset_id", f"引用的素材不存在: {task.asset_id}")
            asset = asset_map[task.asset_id]
            if asset.scope == "local_only" and task.eval_mode != "boundary":
                _require(
                    task.acceptance.review_scope == "local",
                    "local_asset_in_scene_task",
                    f"/tasks/{task.id}/acceptance/review_scope",
                    f"局部观察素材 {asset.id} 不能作为整图正样本验收",
                )
            if task.paired_with is not None:
                _require(task.paired_with in task_map, "missing_pair", f"/tasks/{task.id}/paired_with", f"对照题目不存在: {task.paired_with}")
                partner = task_map[task.paired_with]
                _require(
                    partner.paired_with == task.id,
                    "asymmetric_pair",
                    f"/tasks/{task.id}/paired_with",
                    f"对照题目 {partner.id} 未对称指向 {task.id}",
                )

    def _validate_suites(self, task_map: dict[str, BenchmarkTask]) -> None:
        for suite in self.suites:
            for task_id in suite.task_ids:
                _require(task_id in task_map, "missing_suite_task", f"/suites/{suite.id}/task_ids", f"套件引用了不存在的题目: {task_id}")

    @property
    def fingerprint(self) -> str:
        """用既有 JSON 表示计算批次题库指纹, 兼容已登记的批次."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    def asset_by_id(self, asset_id: str) -> BenchmarkAsset:
        """按素材 ID 查找素材元数据."""
        for item in self.assets:
            if item.id == asset_id:
                return item
        msg = f"Benchmark asset not found: {asset_id}"
        raise KeyError(msg)

    def task_by_id(self, task_id: str) -> BenchmarkTask:
        """按题目 ID 查找评测题目."""
        for item in self.tasks:
            if item.id == task_id:
                return item
        msg = f"Benchmark task not found: {task_id}"
        raise KeyError(msg)

    def suite_by_id(self, suite_id: str) -> BenchmarkSuite:
        """按套件 ID 查找评测套件."""
        for item in self.suites:
            if item.id == suite_id:
                return item
        msg = f"Benchmark suite not found: {suite_id}"
        raise KeyError(msg)

    def suite_tasks(self, suite_id: str) -> tuple[BenchmarkTask, ...]:
        """按套件声明顺序返回对应题目集合."""
        suite = self.suite_by_id(suite_id)
        task_map = {item.id: item for item in self.tasks}
        return tuple(task_map[task_id] for task_id in suite.task_ids)
