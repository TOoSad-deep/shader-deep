"""跨阶段控制面公开状态与两道人工作业门禁."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from shader_deep.agents.generation.options import WORKFLOW_SCENE_ATTEMPTS
from shader_deep.domain.local_probe import LocalProbeBinding  # noqa: TC001  # 持久状态需校验局部试验绑定.
from shader_deep.domain.scene_planning import CompositionConfirmation, ObservationRevisionRequest, RiskProbe  # noqa: TC001  # 持久争议和人工试验.
from shader_deep.domain.visual_review import Digest, EvidenceGapKind, FiniteTime, PixelRegion, ReviewModel, ReviewRequest, ReviewVerdict, Text
from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy, RevisionRequest  # noqa: TC001  # 门禁和持久快照需要运行时解析修订约束.
from shader_deep.infrastructure.llm.budget import DEFAULT_OUTPUT_BUDGET, UnconfirmedRequest
from shader_deep.workflows.diagnosis import RevisionRoute  # noqa: TC001  # 反序列化门禁动作需要路由枚举.

if TYPE_CHECKING:
    from collections.abc import Mapping

_Index = Annotated[int, Field(strict=True, ge=0)]
_Channel = Annotated[float, Field(strict=True, ge=0, le=1)]


class _ProbeDecision(ReviewModel):
    """复用规划中一项高风险试验, 显式补齐可比视图和上下文."""

    probe_id: _Index | None = None
    target_region: PixelRegion | None = None
    solid_rgba: tuple[_Channel, _Channel, _Channel, _Channel] | None = None
    proxy_context: Text | None = None
    patch_source: Text | None = None
    expected_revision: _Index | None = None


class PlannedProbeSelection(_ProbeDecision):
    """首轮已批准的局部试验及其固定区域."""

    probe_id: _Index
    target_region: PixelRegion


class ComparisonPlan(ReviewModel):
    """与首个选择对照的另一项整图或局部路线."""

    sketch_id: Text
    alternative_index: _Index | None = None


class ProtectionTransfer(ReviewModel):
    """仅在目标标准确定以后, 对列出的同帧整图范围确认沿用原锁."""

    source_scope_digest: Digest
    expected_lock_digest: Digest
    target_scope_digests: tuple[Digest, ...] = Field(min_length=1, max_length=2)
    mode: Literal["inherit"]
    actor: Text


class ProtectionApproval(ReviewModel):
    """按批准顺序保留各范围的完整锁集合, 空集表示显式解除."""

    scope_digest: Digest
    source_scope_digest: Digest
    source_lock_digest: Digest
    candidate_id: Text
    revision: _Index
    actor: Text
    reason: Text
    locks: tuple[RevisionLock, ...]


class GateADecision(_ProbeDecision):
    """选择整图方案、可选局部试验及人工审核后的冻结标准."""

    action: Literal[
        "generate_scene",
        "run_probe",
        "compare_plans",
        "select_comparison",
        "restore_protected",
        "archive",
        "revise_observation",
        "replan",
        "retry_criteria",
        "retry_observation",
    ]
    run_id: Text | None = None
    sketch_id: Text | None = None
    alternative_index: _Index | None = None
    probes: tuple[PlannedProbeSelection, ...] = Field(default=(), max_length=2)
    comparison_plan: ComparisonPlan | None = None
    composition_confirmations: tuple[CompositionConfirmation, ...] = Field(default=(), max_length=2, exclude_if=lambda value: not value)
    protection_transfer: ProtectionTransfer | None = None
    candidate_id: Text | None = None
    criteria: ReviewRequest | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def _restore_protected(self) -> Self:
        if self.action == "restore_protected":
            required = {"action", "run_id", "candidate_id", "reason", "expected_revision"}
            if self.model_fields_set != required or any(getattr(self, name) is None for name in required):
                msg = "恢复已评起点须绑定原运行、修订号、原稿 ID 和理由"
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _selection(self) -> Self:
        if self.action == "retry_observation" and self.model_fields_set - {"action", "run_id", "expected_revision", "reason"}:
            msg = "Observation retry uses the original reference and remaining workflow budget"
            raise ValueError(msg)
        if self.action == "retry_criteria" and self.model_fields_set - {"action", "run_id", "expected_revision", "reason"}:
            msg = "Criteria retry uses the existing observation, planning and budget"
            raise ValueError(msg)
        if self.composition_confirmations and self.action not in {"run_probe", "generate_scene", "compare_plans"}:
            msg = "仅在选择生成方案时允许确认合成依赖"
            raise ValueError(msg)
        if self.action in {"run_probe", "generate_scene", "compare_plans"} and self.sketch_id is None:
            msg = "Gate A generation requires an explicit sketch_id"
            raise ValueError(msg)
        if self.probes and (
            self.action != "run_probe" or self.probe_id is not None or len({row.probe_id for row in self.probes}) != len(self.probes)
        ):
            msg = "Choose one or two distinct probes using a single selection format"
            raise ValueError(msg)
        if self.action == "run_probe" and not self.probes and (self.probe_id is None or self.target_region is None):
            msg = "A local probe requires probe_id and target_region"
            raise ValueError(msg)
        if self.action == "compare_plans" and (
            self.comparison_plan is None
            or (self.sketch_id, self.alternative_index) == (self.comparison_plan.sketch_id, self.comparison_plan.alternative_index)
        ):
            msg = "A comparison requires two distinct choices"
            raise ValueError(msg)
        if self.action == "select_comparison" and self.candidate_id is None:
            msg = "Select a reviewed candidate from the current comparison"
            raise ValueError(msg)
        return self


class FrameProtection(ReviewModel):
    """首次预览不切换工作流指针, 二次确认引用这次预览和完整目标范围."""

    mode: Literal["preview", "rebind"]
    preview_id: Text | None = None
    target_scope_digest: Digest | None = None

    @model_validator(mode="after")
    def _bind(self) -> Self:
        if (self.mode == "rebind") != bool(self.preview_id) or (self.mode == "rebind") != bool(self.target_scope_digest):
            msg = "重绑须同时指定预览 ID 与目标范围"
            raise ValueError(msg)
        return self


class GateBDecision(_ProbeDecision):
    """接受、修订、改派、回滚或归档, 由控制面校验可执行路线."""

    action: Literal["accept", "revise", "reroute", "rollback", "archive", "retry_review", "retry_diagnosis", "keep_baseline"]
    run_id: Text | None = None
    expected_best_candidate_id: Text | None = None
    expected_lock_digest: Digest | None = None
    expected_scope_digest: Digest | None = None
    frame_protection: FrameProtection | None = None
    pending_review_candidate_id: Text | None = None
    revision_request: RevisionRequest | None = None
    route: RevisionRoute | None = None
    candidate_id: Text | None = None
    reason: Text | None = None
    time: FiniteTime | None = None
    disputed_ids: tuple[Text, ...] = ()
    parameter_names: tuple[Text, ...] = ()
    probe_override: RiskProbe | None = None

    @model_validator(mode="after")
    def _revision(self) -> Self:
        if self.frame_protection and ((self.action, self.route) != ("reroute", "evidence_gap") or self.time is None):
            msg = "跨帧保护只适用于指定时刻的人工补证"
            raise ValueError(msg)
        if self.expected_best_candidate_id is not None and (self.action != "rollback" or self.candidate_id is not None):
            msg = "默认回滚与指定候选互斥, 只有默认回滚能填写 expected_best_candidate_id"
            raise ValueError(msg)
        if self.action == "keep_baseline":
            required = {"action", "candidate_id", "pending_review_candidate_id", "expected_revision", "reason"}
            if self.model_fields_set - {"run_id"} != required or any(getattr(self, name) is None for name in required):
                msg = "保留起点须指定本轮起点、待评候选、门禁修订号和理由"
                raise ValueError(msg)
        elif self.pending_review_candidate_id is not None:
            msg = "仅保留起点时可指定待评候选"
            raise ValueError(msg)
        if self.revision_request is not None and self.action not in {"revise", "reroute"}:
            msg = "只有修订和改派可指定修订要求"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _selection(self) -> Self:
        if self.action in {"retry_review", "retry_diagnosis"} and self.model_fields_set - {"action", "run_id", "candidate_id", "expected_revision"}:
            msg = "重试只使用当前候选、原帧和已冻结标准"
            raise ValueError(msg)
        if self.action == "reroute" and (self.route is None or self.reason is None):
            msg = "Manual rerouting requires route and reason"
            raise ValueError(msg)
        if self.action == "revise" and self.route is not None:
            msg = "Use reroute with a reason to override the recommended revision"
            raise ValueError(msg)
        if self.parameter_names and (self.action, self.route) != ("reroute", "numeric_tuning"):
            msg = "显式参数仅用于人工改派数值调参"
            raise ValueError(msg)
        if self.action in {"accept", "rollback"} and self.model_fields_set - {
            "action",
            "run_id",
            "candidate_id",
            "reason",
            "expected_revision",
            "expected_best_candidate_id",
        }:
            msg = "采用或回滚只能指定原视图、目标与理由, 不可附带新的修订条件"
            raise ValueError(msg)
        if len(set(self.parameter_names)) != len(self.parameter_names):
            msg = "人工调参的参数名不可重复"
            raise ValueError(msg)
        if self.probe_id is not None and self.probe_override is not None:
            msg = "Select an existing planned probe or provide a new probe binding"
            raise ValueError(msg)
        if (self.probe_id is not None or self.probe_override is not None) and self.target_region is None:
            msg = "A local probe requires target_region"
            raise ValueError(msg)
        return self


def _unambiguous_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        msg = "门禁决定含重复 JSON 字段, 请明确唯一的对象和条件"
        raise ValueError(msg)
    return values


def decode_gate_decision(phase: str, payload: Mapping[str, object] | str | bytes) -> GateADecision | GateBDecision:
    """按阶段检查请求字段, 此步骤不校验运行身份或决定是否可执行."""
    # 跨门禁重放仍须能解析原操作, 是否获准由运行锁中的记录判断.
    raw = json.loads(payload, object_pairs_hook=_unambiguous_fields) if isinstance(payload, (str, bytes)) else payload
    action = raw.get("action") if isinstance(raw, dict) else None
    gate_b = action in ("accept", "revise", "reroute", "rollback", "retry_review", "retry_diagnosis", "keep_baseline")
    if action == "archive":
        # 归档后只剩 blocked. 两份合法合同的默认空列表不同, 仍须按原合同校验整个对象.
        b_only = GateBDecision.model_fields.keys() - GateADecision.model_fields.keys()
        gate_b = phase == "gate_b" or (phase == "blocked" and isinstance(raw, dict) and not b_only.isdisjoint(raw))
    schema = GateBDecision if gate_b else GateADecision
    return schema.model_validate_json(payload) if isinstance(payload, (str, bytes)) else schema.model_validate(payload)


class WorkflowCandidate(ReviewModel):
    """实际候选与评审制品的不可变相对索引."""

    id: Text
    native_id: Text
    task_id: Text
    planning_path: Text
    observation_path: Text
    planning_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    observation_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    scene_criteria_path: Text
    scene_draft_path: Text | None = None
    scene_criteria_sha256: Digest
    sketch_id: Text
    alternative_index: _Index | None = None
    run_path: Text
    code_path: Text
    preview_path: Text
    render_record_path: Text | None = None
    render_record_sha256: Digest | None = None
    selected_receipt_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    generation_operation_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    promoted_from_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    baked_code_path: Text | None = None
    baked_code_sha256: Digest | None = None
    code_sha256: Digest
    preview_sha256: Digest
    vista_record: Text | None = None
    vista_review_record: Text | None = None
    vista_diagnosis_record: Text | None = None
    review_path: Text | None = None
    diagnosis_path: Text | None = None
    diagnosis_sha256: Digest | None = None
    scope: Literal["local", "scene"]
    verdict: ReviewVerdict | None = None
    criteria_sha256: Digest
    review_sha256: Digest | None = None
    major_issues: tuple[Text, ...] = ()
    matched_checks: tuple[Text, ...] = ()
    regressions: tuple[Text, ...] = ()
    remaining_issues: tuple[Text, ...] = ()
    supplemented_review_path: Text | None = None
    evidence_gaps: dict[str, EvidenceGapKind] = Field(default_factory=dict)
    minor_issue_count: _Index = 0
    objective_error: Annotated[float, Field(ge=0, le=1)] | None = None
    objective_run: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    optimization_regions: tuple[PixelRegion, ...] = ()
    inherited_soft_sources: dict[Text, tuple[Text, ...]] = Field(default_factory=dict, exclude_if=lambda value: not value)
    visual_decision: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda value: value is None)
    time: FiniteTime
    probe: LocalProbeBinding | None = None


AttemptStop = Literal["model_limit", "attempt_limit", "workflow_limit", "technical", "kept", "bottleneck"]


class TargetOutcome(ReviewModel):
    """同一冻结检查的两份正式状态和本次可核实的结果."""

    key: Text
    before: Text
    after: Text | None = None
    result: Literal["failed", "progress", "resolved", "unknown", "disputed", "equal", "kept", "technical", "exhausted", "bottleneck"]


class ProtectedFramePreview(ReviewModel):
    """待确认的另一帧原件, 不进入正式候选和排序."""

    candidate: WorkflowCandidate
    source_id: Text
    source_lock_digest: Digest
    target_scope_digest: Digest
    revision: _Index


class WorkflowAttempt(ReviewModel):
    """为同一稳定必查项保留独立修订的结果."""

    operation_id: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    outcomes: tuple[TargetOutcome, ...] = Field(default=(), exclude_if=lambda value: not value)
    stop_reason: AttemptStop | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    source_review_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    result_review_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    issue_keys: tuple[Text, ...]
    route: RevisionRoute
    unresolved_keys: tuple[Text, ...]
    structure_bottleneck: bool = False
    automatic: bool = False
    candidate_id: Text | None = None
    criteria_sha256: Digest | None = None
    source_candidate_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    parent_index: _Index | None = Field(default=None, exclude_if=lambda value: value is None)


class VerifiedProbe(ReviewModel):
    """人工晋升的片段以及它依赖的观察和方法内容身份."""

    candidate_id: Text
    dependencies: dict[str, Digest]


class ObservationCascade(ReviewModel):
    """一次复核所参照的旧制品及需更新的目标和必查项."""

    observation_path: Text
    previous_planning_path: Text
    previous_planning_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    previous_criteria_path: Text | None = None
    frozen_criteria_sha256: Digest | None = None
    affected_sources: tuple[Text, ...]
    affected_checks: tuple[Text, ...]
    affected_planning_targets: dict[str, tuple[Text, ...]] = Field(default_factory=dict)
    affected_criteria_sources: tuple[Text, ...] = ()
    changed_metadata: tuple[Text, ...] = ()


WorkflowStage = Literal[
    "observe_reference", "plan_scene", "draft_review_criteria", "gate_a", "generate_shader", "review_candidate", "diagnose_candidate", "gate_b"
]


class RevisionOperation(ReviewModel):
    """一次同条件修订的原始选择及重启所需的登记信息."""

    id: Digest
    route: Literal["code_structure", "numeric_tuning"]
    started_revision: _Index
    automatic: bool = Field(default=False, exclude_if=lambda value: not value)
    attempt_index: _Index | None = None
    best_candidate_id: Text | None = None
    manual_best_candidate_id: Text | None = None
    baseline_optimization: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda value: value is None)
    review_attempt_path: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    report_path: Text | None = None
    manifest_sha256: Digest | None = None
    generation_path: Text | None = None
    last_decision: Digest | None = None


class GateResult(ReviewModel):
    """原决定交还门禁时的独立结果, 后续操作不能用新稿或新余额替代."""

    revision: _Index
    phase: Literal["gate_a", "gate_b", "completed", "blocked"]
    round: _Index
    candidate_id: Text | None
    review_sha256: Digest | None
    pending_review_candidate_id: Text | None
    comparison_candidate_ids: tuple[Text, ...]
    observation_path: Text | None
    planning_path: Text | None
    criteria_path: Text | None
    delivery_path: Text | None
    reason: str | None
    remaining_model_calls: _Index
    remaining_output_tokens: _Index
    remaining_total_tokens: _Index | None


class GateAuthorization(ReviewModel):
    """同一次提交的完整身份, 随门禁动作首次改变状态时一同持久化."""

    run_id: Text
    expected_revision: _Index
    action: Text
    candidate_id: Text | None
    payload_sha256: Digest
    actor: Literal["human", "autonomy"]
    result: GateResult | None = Field(default=None, exclude_if=lambda value: value is None)


class WorkflowState(ReviewModel):
    """工作流快照, 记录固定输入、预算、门禁与可回读制品."""

    schema_version: Literal["shader_workflow_v1", "shader_workflow_v2"] = "shader_workflow_v1"
    template_reuse_pilot: bool = Field(default=False, strict=True)
    runtime_protocol: Literal["round3/A/1"] | None = None
    previous_snapshot_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    migrated_from: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    revision: _Index = 0
    gate_authorizations: tuple[GateAuthorization, ...] = Field(default=(), exclude_if=lambda value: not value)
    directory: Text
    phase: Literal["gate_a", "gate_b", "completed", "blocked"] = "gate_a"
    reference_path: Text = "reference.png"
    reference_sha256: Digest
    vista_reference_record: Text | None = None
    vista_history_record: Text | None = None
    request: Text
    width: Annotated[int, Field(strict=True, gt=0)]
    height: Annotated[int, Field(strict=True, gt=0)]
    time: FiniteTime = 0.0
    visual_memory: bool = False
    revision_mode: Literal["legacy", "observe", "enforce"] = Field(default="legacy", exclude_if=lambda value: value == "legacy")
    allow_revision_patch: bool = Field(default=True, strict=True, exclude_if=lambda enabled: enabled)
    observe_comparison: bool = Field(default=True, strict=True, exclude_if=lambda value: value)
    blind_review: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    protection_history: tuple[ProtectionApproval, ...] = Field(default=(), exclude_if=lambda value: not value)
    protection_scope: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    protection_preview: ProtectedFramePreview | None = Field(default=None, exclude_if=lambda value: value is None)
    # 沿用已有快照字段名. 起点属于跨阶段探索, 无锁时同样登记, 不能据此推断硬保护.
    protection_fallback_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    revision_policy: RevisionPolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    revision_baseline_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    revision_candidate_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    pending_review_candidate_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    revision_operation: RevisionOperation | None = Field(default=None, exclude_if=lambda value: value is None)
    revision_status: Literal["generating", "pending", "reviewed", "kept", "unreviewed", "failed"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    strict_adoption: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    autonomous: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    autonomy_status: Literal["running", "stopped", "cancelled"] | None = Field(default=None, exclude_if=lambda value: value is None)
    autonomy_reason: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    autonomy_run_id: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    autonomy_started_revision: _Index | None = Field(default=None, exclude_if=lambda value: value is None)
    autonomy_steps: tuple[Digest, ...] = Field(default=(), exclude_if=lambda value: not value)
    observation_retry_available: bool = False
    round: _Index = 0
    max_rounds: Annotated[int, Field(strict=True, ge=1, le=5)] = 4
    max_scene_attempts: Annotated[int, Field(strict=True, ge=1)] = WORKFLOW_SCENE_ATTEMPTS
    max_model_calls: Annotated[int, Field(strict=True, ge=1)] = 100
    remaining_model_calls: _Index
    max_output_tokens: Annotated[int, Field(strict=True, gt=0)] = DEFAULT_OUTPUT_BUDGET
    remaining_output_tokens: _Index = DEFAULT_OUTPUT_BUDGET
    max_total_tokens: Annotated[int, Field(strict=True, gt=0)] | None = None
    remaining_total_tokens: _Index | None = None
    model_context_tokens: Annotated[int, Field(strict=True, gt=0)] | None = None
    reported_input_tokens: _Index = 0
    reported_output_tokens: _Index = 0
    request_attempts: _Index = 0
    unconfirmed_requests: _Index = 0
    unconfirmed_request_details: tuple[UnconfirmedRequest, ...] = Field(default=(), exclude_if=lambda value: not value)
    budget_stop: Text | None = None
    observation_path: Text | None = None
    observation_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    observation_versions: tuple[Text, ...] = ()
    changed_observation_ids: tuple[Text, ...] = ()
    observation_cascades: tuple[ObservationCascade, ...] = ()
    planning_path: Text | None = None
    composition_confirmations: tuple[CompositionConfirmation, ...] = Field(default=(), exclude_if=lambda value: not value)
    planning_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    criteria_path: Text | None = None
    frozen_criteria_path: Text | None = None
    frozen_criteria_sha256: Digest | None = None
    observation_rechecks: _Index = 0
    observation_revision_request: ObservationRevisionRequest | None = None
    sketch_id: Text | None = None
    alternative_index: _Index | None = None
    pending_probe: LocalProbeBinding | None = None
    queued_probes: tuple[LocalProbeBinding, ...] = ()
    probe_batch_time: FiniteTime | None = Field(default=None, exclude_if=lambda value: value is None)
    comparison_path: Text | None = None
    comparison_candidate_ids: tuple[Text, ...] = ()
    candidates: tuple[WorkflowCandidate, ...] = ()
    current_candidate: WorkflowCandidate | None = None
    best_candidate: WorkflowCandidate | None = None
    verified_probes: tuple[VerifiedProbe, ...] = ()
    attempts: tuple[WorkflowAttempt, ...] = ()
    attempt_index: _Index | None = Field(default=None, exclude_if=lambda value: value is None)
    escalations: tuple[Text, ...] = ()
    optimization: dict[str, JsonValue] | None = None
    delivery_path: Text | None = None
    manual_best_candidate_id: Text | None = None
    reason: str | None = None
    inflight: str | None = None
    pending_stage: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def model_budget_available(self) -> bool:
        """剩余额度是否允许至少一个逻辑调用和请求预留."""
        return (
            not self.budget_stop
            and self.remaining_model_calls > 0
            and self.remaining_output_tokens > 0
            and (
                self.remaining_total_tokens is None
                or (self.model_context_tokens is not None and self.remaining_total_tokens >= self.model_context_tokens)
            )
        )

    @property
    def _settled_without_budget(self) -> bool:
        return not self.model_budget_available and not self.inflight and not self.pending_stage and self.pending_probe is None

    def _reviewed_scene(self, candidate: WorkflowCandidate | None) -> bool:
        return bool(
            candidate
            and candidate.scope == "scene"
            and candidate.probe is None
            and candidate.review_path
            and candidate.review_sha256
            and candidate.verdict
            and candidate.scene_criteria_path == self.frozen_criteria_path
            and candidate.scene_criteria_sha256 == self.frozen_criteria_sha256
            and candidate.planning_path == self.planning_path
            and candidate.planning_sha256 == self.planning_sha256
            and candidate.observation_path == self.observation_path
            and candidate.observation_sha256 == self.observation_sha256
            and (candidate.planning_sha256 is None or self.planning_sha256 is None or candidate.planning_sha256 == self.planning_sha256)
        )

    @property
    def exploration_origin_id(self) -> str | None:
        """跨阶段沿用最初登记的整图, 局部结果和中途选中的对照稿不替换起点."""
        if self.protection_fallback_id:
            return self.protection_fallback_id
        current = self.current_candidate
        return current.id if current and self._reviewed_scene(current) else None

    @property
    def review_only_gate(self) -> bool:
        """额度无法支持模型请求时, 当前已评审整图仍可由人决定交付或归档."""
        return self._settled_without_budget and self._reviewed_scene(self.current_candidate)

    @property
    def comparison_only_gate(self) -> bool:
        """已评审整图对照耗尽额度后, 只允许选择对照结果或归档."""
        if not self._settled_without_budget or not self.comparison_path or not self.comparison_candidate_ids:
            return False
        reviewed = {item.id for item in self.candidates if self._reviewed_scene(item)}
        return reviewed.issuperset(self.comparison_candidate_ids)

    def escalation_routes(self) -> dict[str, tuple[RevisionRoute, RevisionRoute]]:
        """按当前候选、标准和仍未解决的检查项恢复有效升级路线."""
        candidate = self.current_candidate
        if candidate is None:
            return {}
        if self.attempt_index is None:
            return _legacy_escalations(self.attempts, candidate, self.escalations)
        return _escalations_for(_attempt_path(self.attempts, self.attempt_index, candidate), candidate)


def _attempt_path(attempts: tuple[WorkflowAttempt, ...], index: int, candidate: WorkflowCandidate) -> tuple[WorkflowAttempt, ...]:
    """从活动游标沿修订来源回溯, 跳过其他分支上的尝试."""
    path = []
    identity = candidate.id
    while 0 <= index < len(attempts):
        attempt = attempts[index]
        if (
            (attempt.candidate_id or attempt.source_candidate_id) != identity
            or attempt.source_candidate_id is None
            or attempt.criteria_sha256 != candidate.criteria_sha256
        ):
            break
        path.append(attempt)
        if attempt.parent_index is None or attempt.parent_index >= index:
            break
        identity, index = attempt.source_candidate_id, attempt.parent_index
    return tuple(reversed(path))


def _legacy_escalations(
    attempts: tuple[WorkflowAttempt, ...], candidate: WorkflowCandidate, displayed: tuple[str, ...]
) -> dict[str, tuple[RevisionRoute, RevisionRoute]]:
    """旧记录缺少修订来源, 仅保留当前快照已有的升级建议."""
    if not displayed or not attempts or attempts[-1].candidate_id != candidate.id:
        return {}
    history = tuple(attempt for attempt in attempts if attempt.criteria_sha256 in (None, candidate.criteria_sha256))
    routes = _escalations_for(history, candidate)
    return {key: pair for key, pair in routes.items() if f"{key}: {pair[0]} → {pair[1]}" in displayed}


def _escalations_for(history: tuple[WorkflowAttempt, ...], candidate: WorkflowCandidate) -> dict[str, tuple[RevisionRoute, RevisionRoute]]:
    escalated = {}
    for key in dict.fromkeys((*candidate.major_issues, *candidate.remaining_issues)):
        route = _issue_escalation(history, key)
        if route is not None:
            escalated[key] = route
    return escalated


def _issue_escalation(history: tuple[WorkflowAttempt, ...], key: str) -> tuple[RevisionRoute, RevisionRoute] | None:
    """同一问题持续存在时保留升级, 直到解决或再次升级."""
    switch: tuple[RevisionRoute, RevisionRoute] | None = None
    previous = None
    previous_manual = None
    for attempt in history:
        if key not in attempt.issue_keys:
            continue
        outcome = next((row.result for row in attempt.outcomes if row.key == key), None)
        if outcome is None and (attempt.operation_id or attempt.outcomes):
            # 仅无逐项记录的旧协议允许按未解决清单推断.
            continue
        if outcome in {"unknown", "disputed", "equal", "technical", "kept", "exhausted"}:
            continue
        if outcome == "progress":
            previous, previous_manual = None, None
            continue
        if key not in attempt.unresolved_keys:
            previous, previous_manual, switch = None, None, None
            continue
        if attempt.route == "code_structure" and previous_manual == attempt.route:
            switch = ("code_structure", "planning_limit")
        elif switch is None and attempt.route == "numeric_tuning" and (attempt.structure_bottleneck or previous == attempt.route):
            switch = ("numeric_tuning", "code_structure")
        previous = attempt.route
        if not attempt.automatic:
            previous_manual = attempt.route
    return switch
