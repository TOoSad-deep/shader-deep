"""继续探索的显式意图、交付来源和人工画法确认."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from shader_deep.domain.visual_review import Digest, FiniteTime, ReviewModel, Text

ExplorationRelationship = Literal["same_implementation", "different_implementation", "unconfirmed"]
ConfirmedRelationship = Literal["same_implementation", "different_implementation"]
_Note = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=4096)]
_Positive = Annotated[int, Field(strict=True, gt=0)]


class ExplorationBudget(ReviewModel):
    """独立探索可为本轮设置的预算上限; 省略字段使用工作流默认值."""

    max_rounds: Annotated[int, Field(strict=True, ge=1, le=5)] | None = None
    max_scene_attempts: _Positive | None = None
    max_model_calls: _Positive | None = None
    max_output_tokens: _Positive | None = None
    max_total_tokens: _Positive | None = None
    model_context_tokens: _Positive | None = None

    @model_validator(mode="after")
    def _paired_token_limits(self) -> Self:
        if (self.max_total_tokens is None) != (self.model_context_tokens is None):
            msg = "总 token 上限需要同时填写所有参与模型的上下文容量"
            raise ValueError(msg)
        return self


class ExplorationPlan(ReviewModel):
    """人从原规划中明确选定的执行方案."""

    sketch_id: Text
    alternative_index: Annotated[int, Field(strict=True, ge=0)] | None = None


class ExplorationRequest(ReviewModel):
    """一次主动继续探索的意图; 重试同一提交时复用 request_id."""

    request_id: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    relationship: ExplorationRelationship
    intention: _Note
    budget: ExplorationBudget = Field(default_factory=ExplorationBudget)
    selection: ExplorationPlan | None = None
    strict_adoption: bool = Field(default=False, strict=True)
    autonomous: bool = Field(default=False, strict=True)


class ExplorationFrame(ReviewModel):
    """原交付预览的实际观看条件."""

    width: _Positive
    height: _Positive
    time: FiniteTime


class ExplorationSource(ReviewModel):
    """已核验且在子运行固定的原交付身份."""

    directory: Text
    candidate_id: Text
    group_id: Digest | None = None
    version_id: Digest
    frame: ExplorationFrame
    acceptance_sha256: Digest
    acceptance_reason: str | None = None
    code_sha256: Digest
    parameters_sha256: Digest
    preview_sha256: Digest
    review_sha256: Digest
    criteria_sha256: Digest
    reference_sha256: Digest
    observation_sha256: Digest
    planning_sha256: Digest
    sketch_id: Text
    alternative_index: Annotated[int, Field(strict=True, ge=0)] | None = None


class ExplorationClassification(ReviewModel):
    """人在已交付候选上确认与原实现方式的关系."""

    relationship: ConfirmedRelationship
    reason: _Note
    expected_candidate_id: Text


class ExplorationGroup(ReviewModel):
    """已确认的实现方式与参数版本, 或保留待人裁定的候选."""

    relationship: ExplorationRelationship = "unconfirmed"
    group_id: Digest | None = None
    candidate_id: Text | None = None
    version_id: Digest | None = None
    version_kind: Literal["parameter_version", "implementation_revision", "same_version", "new_implementation"] | None = None
    reason: _Note | None = None

    @model_validator(mode="after")
    def _confirmed_fields(self) -> Self:
        values = (self.group_id, self.version_id, self.version_kind, self.reason)
        if self.relationship == "unconfirmed":
            if any(value is not None for value in values):
                msg = "待确认关系不能带入已确认画法或版本"
                raise ValueError(msg)
        elif self.candidate_id is None or any(value is None for value in values):
            msg = "画法确认需要对应候选、画法、版本和理由"
            raise ValueError(msg)
        return self


class ExplorationStatus(ReviewModel):
    """继续探索的可读来源、当前进度与人工分组."""

    request: ExplorationRequest
    source: ExplorationSource
    selection: ExplorationPlan
    group: ExplorationGroup
    phase: Literal["gate_a", "gate_b", "completed", "blocked"]
    reason: str | None = None
    selected_candidate_id: Text | None = None
    delivered_candidate_id: Text | None = None
