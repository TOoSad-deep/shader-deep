"""按预登记题单离线统计视觉修订试点. 不运行模型, 不改变工作流策略."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shader_deep.domain.visual_review import Digest, Text  # noqa: TC001  # 运行时校验输入并生成 JSON Schema.

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

_N = Annotated[int, Field(ge=0)]
_Positive = Annotated[int, Field(gt=0)]
_Category = Literal["translation", "shared_material", "occlusion", "single"]
_Choice = Literal["baseline", "candidate", "tie", "abstain"]
_GenerationArm = Literal["legacy", "verified", "inherited"]
_Path = Literal["autonomous", "probe", "direct"]
_Stage = Literal["gate_a", "generated", "reviewed", "revision"]
_CATEGORIES = ("translation", "shared_material", "occlusion", "single")
_ARMS = ("legacy", "verified", "inherited")
_STAGES = ("gate_a", "generated", "reviewed", "revision")
_REQUIRED_PER_CATEGORY = 3
_REQUIRED_REPEATS = 3
_TESTS = {f"P{priority}-{i}" for priority, count in enumerate((4, 5, 2)) for i in range(1, count + 1)}


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _Budget(_Record):
    calls: _Positive
    output_tokens: _Positive
    renders: _Positive


class _Cost(_Record):
    calls: _N
    output_tokens: _N
    renders: _N
    seconds: float = Field(ge=0)

    def within(self, budget: _Budget) -> bool:
        return self.calls <= budget.calls and self.output_tokens <= budget.output_tokens and self.renders <= budget.renders


class _Case(_Record):
    case_id: Text
    reference_sha256: Digest
    conditions_sha256: Digest = Field(description="固定上游、B、反馈、配置、画布、时刻及预算的摘要")
    category: _Category
    pair_sha256: list[Digest] = Field(min_length=1, description="每个摘要绑定两稿、有效评审包和冻结标准")
    probe: bool = Field(default=False, description="是否另行登记人工指定的试画与直接整图两条路线")


def _unique(values: Iterable[object], label: str) -> None:
    seen = set()
    for value in values:
        if value in seen:
            msg = f"{label}重复: {value}"
            raise ValueError(msg)
        seen.add(value)


class Registration(_Record):
    """在任何试跑前冻结的参考图、条件和全部计划槽位."""

    repeats: _Positive = 3
    stop_rule: Text
    replacement_rule: Text
    budget: _Budget = Field(description="单次运行的资源上限, 两臂共用相同限制")
    cases: list[_Case] = Field(min_length=1)

    @model_validator(mode="after")
    def _independent(self) -> Self:
        _unique((c.case_id for c in self.cases), "题号")
        _unique((c.reference_sha256 for c in self.cases), "参考图")
        _unique((p for c in self.cases for p in c.pair_sha256), "固定候选对")
        return self


class _Blind(_Record):
    source: Literal["external_blind"]
    evidence_sha256: Digest = Field(description="当前独立盲评条目的摘要, 包括本对图像身份和结论")
    choice: Literal["baseline", "candidate", "tie", "unknown"] = Field(description="观察时为 B/C, 执行时为原策略/新策略")
    reason: Text


class _Observation(_Record):
    pair_sha256: Digest
    legacy: _Choice
    proposed: _Choice
    disputed: bool
    external: _Blind | None = None
    extra_cost: _Cost


class _Run(_Record):
    run_id: Text
    status: Literal["completed", "failed", "stopped"]
    cost: _Cost
    reason: Text | None = None

    @model_validator(mode="after")
    def _stop(self) -> Self:
        if self.status != "completed" and not self.reason:
            msg = "失败或中止的运行须给出原因"
            raise ValueError(msg)
        return self


class _Safety(_Record):
    hard_lock_selected: _N
    unchanged_credited: _N
    baseline_lost: _N


class _Slot(_Record):
    case_id: Text
    conditions_sha256: Digest
    repeat: _Positive = Field(description="从 1 开始的预登记重复序号")


class _Generation(_Slot, _Run):
    arm: _GenerationArm
    failures_before_first_valid: _N | None
    regressed: bool | None
    safety: _Safety


class _ExecutionRun(_Run):
    final_sha256: Digest | None = Field(default=None, description="包括保留原稿在内的完整结果")
    lost_required: bool | None = None

    @model_validator(mode="after")
    def _result(self) -> Self:
        complete = self.status == "completed"
        if complete != bool(self.final_sha256) or complete != (self.lost_required is not None):
            msg = "仅完成的执行臂须绑定整图和必要表现的盲评记录"
            raise ValueError(msg)
        return self


class _Execution(_Slot):
    legacy: _ExecutionRun | None = None
    proposed: _ExecutionRun | None = None
    external: _Blind | None = None

    @model_validator(mode="after")
    def _paired(self) -> Self:
        if self.external and not (self.legacy and self.legacy.final_sha256 and self.proposed and self.proposed.final_sha256):
            msg = "只有两侧均有完整结果才能参加配对盲评"
            raise ValueError(msg)
        return self


class _Progress(_Run):
    case_id: Text
    conditions_sha256: Digest
    path: _Path
    reached: _Stage | None
    promoted: bool | None = None
    final_sha256: Digest | None = None

    @model_validator(mode="after")
    def _control(self) -> Self:
        if (self.path == "probe") != (self.promoted is not None) or (self.promoted is False and not self.reason):
            msg = "只对试画路线报告晋升情况, 未晋升时须填写原因"
            raise ValueError(msg)
        if self.status == "completed" and (not self.final_sha256 or self.reached is None):
            msg = "完成的路线必须绑定实际到达阶段和最终整图"
            raise ValueError(msg)
        return self


class _Engineering(_Safety):
    evidence_sha256: Digest
    passed: list[Text] = Field(description="实际通过的回归用例编号, 如 P0-1 至 P2-2")


class Results(_Record):
    """只提交实际执行的记录. 缺失槽位自动保留为未执行."""

    plan_sha256: Digest
    engineering: _Engineering | None = None
    observations: list[_Observation] = Field(default_factory=list)
    generations: list[_Generation] = Field(default_factory=list)
    executions: list[_Execution] = Field(default_factory=list)
    progress: list[_Progress] = Field(default_factory=list)


def _runs(results: Results) -> list[_Run]:
    return [*results.generations, *results.progress, *(r for e in results.executions for r in (e.legacy, e.proposed) if r)]


def _check(plan: Registration, results: Results) -> None:
    cases = {c.case_id: c for c in plan.cases}
    _unique((r.run_id for r in _runs(results)), "运行 ID")
    _unique((r.external.evidence_sha256 for r in (*results.observations, *results.executions) if r.external), "外部盲评条目")
    _unique((o.pair_sha256 for o in results.observations), "候选对结果")
    _unique(((r.case_id, r.repeat, r.arm) for r in results.generations), "生成槽位")
    _unique(((r.case_id, r.repeat) for r in results.executions), "执行槽位")
    _unique(((r.case_id, r.path) for r in results.progress), "推进路线")
    if {row.pair_sha256 for row in results.observations} - {pair for case in plan.cases for pair in case.pair_sha256}:
        msg = "候选对未预登记"
        raise ValueError(msg)
    for row in (*results.generations, *results.executions, *results.progress):
        case = cases.get(row.case_id)
        if not case or row.conditions_sha256 != case.conditions_sha256:
            msg = "题号或冻结条件与登记表不符"
            raise ValueError(msg)
        if isinstance(row, _Progress):
            if row.path != "autonomous" and not case.probe:
                msg = "未登记此题的人工试画对照"
                raise ValueError(msg)
        elif row.repeat > plan.repeats:
            msg = "超出预登记重复次数"
            raise ValueError(msg)


def _cost(costs: Sequence[_Cost]) -> dict[str, float]:
    return {key: sum(getattr(c, key) for c in costs) for key in _Cost.model_fields}


class _Rate(TypedDict):
    numerator: int
    denominator: int
    rate: float | None


def _rate(n: int, total: int) -> _Rate:
    return {"numerator": n, "denominator": total, "rate": n / total if total else None}


def _outcomes(rows: Sequence[_Run], planned: int) -> dict[str, object]:
    totals = Counter(r.status for r in rows)
    return {
        "planned": planned,
        "not_run": planned - len(rows),
        "failed": totals["failed"],
        "stopped": totals["stopped"],
        "completed": _rate(totals["completed"], planned),
        "reasons": dict(Counter(r.reason for r in rows if r.reason)),
        "cost": _cost([r.cost for r in rows]),
    }


def _generation_stats(rows: Sequence[_Generation], planned: int) -> dict[str, object]:
    tested = [r for r in rows if r.failures_before_first_valid is not None]
    judged = [r for r in rows if r.regressed is not None]
    return {
        **_outcomes(rows, planned),
        "failures_before_first_valid": sum(r.failures_before_first_valid or 0 for r in tested),
        "first_valid_observed": len(tested),
        "regressed": _rate(sum(r.regressed is True for r in judged), len(judged)),
        "baseline_retained": _rate(sum(r.safety.baseline_lost == 0 for r in rows), len(rows)),
        "violations": {key: sum(getattr(r.safety, key) for r in rows) for key in _Safety.model_fields},
    }


def _generation(plan: Registration, results: Results, arm: str) -> dict[str, object]:
    rows = [r for r in results.generations if r.arm == arm]
    return {
        **_generation_stats(rows, len(plan.cases) * plan.repeats),
        "cases": {c.case_id: _generation_stats([r for r in rows if r.case_id == c.case_id], plan.repeats) for c in plan.cases},
    }


def _known(rating: _Blind | None) -> bool:
    return rating is not None and rating.choice != "unknown"


def _strategy(rows: Sequence[_Observation], *, proposed: bool) -> dict[str, _Rate]:
    choices = [(r.proposed if proposed else r.legacy, r.external.choice) for r in rows if r.external and _known(r.external)]
    selected = [(a, b) for a, b in choices if a != "abstain"]
    correct = sum(a == b for a, b in selected)
    promoted = sum(a == "candidate" and b == "baseline" for a, b in choices)
    abstained = sum((r.proposed if proposed else r.legacy) == "abstain" for r in rows)
    return {
        "agreement": _rate(correct, len(choices)),
        "decided_agreement": _rate(correct, len(selected)),
        "promoted_regression": _rate(promoted, sum(b == "baseline" for _, b in choices)),
        "decided_promoted_regression": _rate(promoted, sum(b == "baseline" for _, b in selected)),
        "abstained": _rate(abstained, len(rows)),
    }


def _observation(plan: Registration, results: Results) -> tuple[dict[str, object], bool]:
    rows = results.observations
    pairs = {p: case.case_id for case in plan.cases for p in case.pair_sha256}
    known = {r.pair_sha256 for r in rows if _known(r.external)}
    old, new = _strategy(rows, proposed=False), _strategy(rows, proposed=True)
    # 两个策略按同一批盲评记录成对统计, 分母相同, 可以直接比较精确计数.
    agreement = new["agreement"]["numerator"] - old["agreement"]["numerator"]
    regressions = new["promoted_regression"]["numerator"] - old["promoted_regression"]["numerator"]
    passes = (
        len(rows) == len(pairs)
        and {pairs[p] for p in known} == set(pairs.values())
        and bool(old["promoted_regression"]["denominator"])
        and agreement >= 0
        and regressions <= 0
        and (agreement > 0 or regressions < 0)
        and new["abstained"]["numerator"] <= old["abstained"]["numerator"]
    )
    return {
        "planned": len(pairs),
        "not_run": len(pairs) - len(rows),
        "missing_evidence": len(rows) - len(known),
        "disputed": sum(r.disputed for r in rows),
        "legacy": old,
        "proposed": new,
        "extra_cost": _cost([r.extra_cost for r in rows]),
        "unrated_cases": sorted({pairs[p] for p in pairs.keys() - known}),
        "cases": {
            c.case_id: {
                "planned": len(c.pair_sha256),
                "legacy": _strategy([r for r in rows if pairs[r.pair_sha256] == c.case_id], proposed=False),
                "proposed": _strategy([r for r in rows if pairs[r.pair_sha256] == c.case_id], proposed=True),
            }
            for c in plan.cases
        },
    }, passes


def _winner(rows: Sequence[_Execution], repeats: int) -> str:
    votes = Counter(r.external.choice for r in rows if r.external and _known(r.external))
    if votes.total() != repeats:
        return "no_result"
    if votes["baseline"] == votes["candidate"]:
        return "tie"
    return "win" if votes["candidate"] > votes["baseline"] else "loss"


def _execution_arm(plan: Registration, rows: Sequence[_Execution], *, proposed: bool) -> dict[str, object]:
    runs = [r for row in rows if (r := row.proposed if proposed else row.legacy) is not None]
    complete = [r for r in runs if r.status == "completed"]
    planned = len(plan.cases) * plan.repeats
    return {
        **_outcomes(runs, planned),
        "no_result": _rate(planned - len(complete), planned),
        "lost_required": _rate(sum(r.lost_required is True for r in complete), len(complete)),
    }


def _legacy_execution(plan: Registration, results: Results) -> tuple[dict[str, object], bool]:
    rows = results.executions
    outcomes = {c.case_id: _winner([r for r in rows if r.case_id == c.case_id], plan.repeats) for c in plan.cases}
    counts = Counter(outcomes.values())
    old, new = _execution_arm(plan, rows, proposed=False), _execution_arm(plan, rows, proposed=True)
    arms = [(row.legacy, row.proposed) for row in rows]
    fully_run = len(rows) == len(plan.cases) * plan.repeats and all(a and b for a, b in arms)
    blind_missing = sum(bool(r.legacy and r.proposed and r.legacy.final_sha256 and r.proposed.final_sha256 and not _known(r.external)) for r in rows)
    passes = (
        fully_run and not blind_missing and counts["win"] > counts["loss"] and all(_no_worse(old, new, key) for key in ("lost_required", "no_result"))
    )
    return {
        "cases": outcomes,
        **{k: counts[k] for k in ("win", "tie", "loss", "no_result")},
        "legacy": old,
        "proposed": new,
        "missing_blind_ratings": blind_missing,
    }, passes


def _no_worse(old: dict[str, object], new: dict[str, object], key: str) -> bool:
    a, b = old[key], new[key]
    return isinstance(a, dict) and isinstance(b, dict) and a["rate"] is not None and b["rate"] is not None and b["rate"] <= a["rate"]


def _progress(plan: Registration, results: Results, path: str) -> dict[str, object]:
    rows = [r for r in results.progress if r.path == path]
    planned = sum(path == "autonomous" or c.probe for c in plan.cases)
    return {
        **_outcomes(rows, planned),
        "reached": {stage: _rate(sum(r.reached in _STAGES[i:] for r in rows), planned) for i, stage in enumerate(_STAGES)},
        "promoted": _rate(sum(r.promoted is True for r in rows), planned) if path == "probe" else None,
        "finals": {r.case_id: r.final_sha256 for r in rows if r.final_sha256},
    }


def _legacy_engineering(results: Results) -> bool:
    proof = results.engineering
    if not proof or set(proof.passed) != _TESTS or len(proof.passed) != len(_TESTS):
        return False
    safety = [proof, *(r.safety for r in results.generations if r.arm != "legacy")]
    return not any(getattr(row, k) for row in safety for k in _Safety.model_fields)


def evaluate(registration: bytes, results: bytes | None = None) -> dict[str, object]:
    """核对原始登记表和实测记录, 分开给出观察与执行的离线检查结果.

    Args:
        registration: 预登记 JSON 原始字节, 散列必须与结果文件一致.
        results: 结果 JSON 原始字节. 缺省时只检查登记表并列出预期槽位.

    Returns:
        含分子、分母和未执行计数的报告. 分母为零的比例为 null.

    Raises:
        ValueError: 登记或结果不完整、重复、跨组或不符合冻结条件.
    """
    plan = Registration.model_validate_json(registration)
    digest = hashlib.sha256(registration).hexdigest()
    categories = Counter(c.category for c in plan.cases)
    slots = len(plan.cases) * plan.repeats
    report: dict[str, object] = {
        "version": "visual_revision_v1",
        "diagnostic_only": True,
        "plan_sha256": digest,
        "independent_cases": len(plan.cases),
        "categories": dict(categories),
        "slots": {
            "generations": slots * len(_ARMS),
            "observations": sum(len(c.pair_sha256) for c in plan.cases),
            "executions": slots,
            "autonomous": len(plan.cases),
            "probe_controls": 2 * sum(c.probe for c in plan.cases),
        },
    }
    if results is None:
        return report
    data = Results.model_validate_json(results)
    if data.plan_sha256 != digest:
        msg = "结果未绑定这份预登记表的原始字节"
        raise ValueError(msg)
    _check(plan, data)
    observation, observed = _observation(plan, data)
    execution, executed = _legacy_execution(plan, data)
    sample_ready = all(categories[k] >= _REQUIRED_PER_CATEGORY for k in _CATEGORIES) and plan.repeats == _REQUIRED_REPEATS
    within = all(r.cost.within(plan.budget) for r in _runs(data)) and all(o.extra_cost.within(plan.budget) for o in data.observations)
    engineering = _legacy_engineering(data)
    next_step = sample_ready and engineering and within and observed
    attempted = (
        len(data.generations) == slots * len(_ARMS)
        and len(data.progress) == len(plan.cases) + 2 * sum(c.probe for c in plan.cases)
        and len(data.executions) == slots
        and all(row.legacy and row.proposed for row in data.executions)
        and len(data.observations) == sum(len(c.pair_sha256) for c in plan.cases)
    )
    measured = all(any(row.arm == arm and row.regressed is not None for row in data.generations) for arm in _ARMS)
    report.update(
        generations={arm: _generation(plan, data, arm) for arm in _ARMS},
        observations=observation,
        executions=execution,
        progress={k: _progress(plan, data, k) for k in ("autonomous", "probe", "direct")},
        legacy_diagnostics={
            "sample": sample_ready,
            "engineering": engineering,
            "within_budget": within,
            "observation": observed,
            "execution": executed,
            "eligible_for_execution": next_step,
            "all_attempted": attempted,
            "generation_measured": measured,
            "eligible_for_default_review": next_step and executed and attempted and measured,
        },
    )
    # 旧数字仅保留用于复盘, 不得沿用旧工程编号、旧分母或自报摘要放行.
    report["checks"] = {
        "sample": sample_ready,
        "engineering": False,
        "within_budget": within,
        "observation": False,
        "execution": False,
        "eligible_for_execution": False,
        "all_attempted": attempted,
        "generation_measured": all(
            sum(r.arm == arm and r.regressed is not None and r.status == "completed" for r in data.generations) == slots for arm in _ARMS
        ),
        "eligible_for_default_review": False,
    }
    return report


def main(argv: Sequence[str] | None = None) -> None:
    """校验或汇总本地 JSON, 结果写入标准输出."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registration", nargs="?", type=Path)
    parser.add_argument("results", nargs="?", type=Path)
    parser.add_argument("--schema", action="store_true", help="输出登记表和结果 JSON Schema")
    args = parser.parse_args(argv)
    try:
        if args.schema:
            report = {"registration": Registration.model_json_schema(), "results": Results.model_json_schema()}
        elif args.registration:
            report = evaluate(args.registration.read_bytes(), args.results.read_bytes() if args.results else None)
        else:
            parser.error("请指定登记表或 --schema")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
