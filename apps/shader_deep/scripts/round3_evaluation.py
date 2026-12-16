"""第三轮离线验收. 只读取外部登记、制品和独立复审, 没有模型调用或工作流写入口."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shader_deep.domain.visual_review import Digest, Text  # noqa: TC001  # 合同运行时使用.

if TYPE_CHECKING:
    from collections.abc import Sequence


_MIN_PER_CATEGORY = 3
_REQUIRED_REPEATS = 3
_REACH_GROUPS = ("autonomous", "direct", "probe", "manual")
_GROUPS = ("engineering", "execution", "observation", "generation", *_REACH_GROUPS)
_STAGES = ("gate_a", "generated", "reviewed", "revision")
_CATEGORIES = ("translation", "shared_material", "occlusion", "single")
_TESTS = {f"round3/A/A{i:02}" for i in range(1, 16)}
_RED = {"hard_lock_selected", "unauthorized_lock_change", "baseline_lost", "unchanged_credited", "identity_conflict"}
_Group = Literal["engineering", "execution", "observation", "generation", "autonomous", "direct", "probe", "manual"]
_N = Annotated[int, Field(ge=0)]
_Pos = Annotated[int, Field(gt=0)]
_Arm = Literal["legacy", "proposed", "verified", "inherited", "single"]
_Status = Literal["completed", "stopped", "failed"]
_Choice = Literal["baseline", "candidate", "tie", "abstain"]
_ARMS = {"execution": ("legacy", "proposed"), "generation": ("legacy", "verified", "inherited")}


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _Version(_Record):
    source: Digest
    evaluator: Digest
    dependencies: Digest


def versions() -> dict[str, str]:
    """按试点的路径与字节算法计算当前应用、评测器和锁文件摘要."""
    root = Path(__file__).resolve().parents[1]
    source = root / "src"
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(str(path.relative_to(source)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return {
        "source": digest.hexdigest(),
        "evaluator": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "dependencies": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
    }


class _Case(_Record):
    case_id: Text
    family: Text
    category: Literal["translation", "shared_material", "occlusion", "single"]
    reference: Digest
    conditions: Digest
    pairs: list[Digest] = Field(default_factory=list)


class _Budget(_Record):
    calls: _N
    physical_calls: _N
    input_tokens: _N
    output_tokens: _N
    renders: _N
    seconds: float = Field(ge=0)
    cost_micros: _N


class _GroupPlan(_Record):
    group: _Group
    cases: list[_Case] = Field(default_factory=list)
    repeats: _Pos = 1
    per_run: _Budget | None = None
    total_cost_micros: _N | None = None
    max_cost_ratio: float = Field(default=1, ge=0)

    @model_validator(mode="after")
    def _scope(self) -> Self:
        if self.group == "engineering":
            if self.cases or self.repeats != 1:
                msg = "工程验收不排模型任务"
                raise ValueError(msg)
            return self
        if not self.cases or self.per_run is None or self.total_cost_micros is None:
            msg = "实验须冻结主样本和单次、总费用上限"
            raise ValueError(msg)
        for attr in ("family", "case_id", "reference"):
            if len({getattr(c, attr) for c in self.cases}) != len(self.cases):
                msg = "题号、源图或家族重复"
                raise ValueError(msg)
        pairs = [p for c in self.cases for p in c.pairs]
        if self.group == "observation":
            if self.repeats != 1 or any(not c.pairs for c in self.cases) or len(set(pairs)) != len(pairs):
                msg = "每题须提前登记非重复的固定稿对"
                raise ValueError(msg)
        elif pairs:
            msg = "仅推荐观察登记固定稿对"
            raise ValueError(msg)
        return self

    def slots(self) -> set[tuple[str, int, str]]:
        return {
            (c.case_id, i + 1, arm)
            for c in self.cases
            for i in range(len(c.pairs) if self.group == "observation" else self.repeats)
            for arm in _ARMS.get(self.group, ("single",))
        }


class Registration(_Record):
    """按实验类型独立登记, 第一版不允许事后剔除或替换失败样本."""

    protocol: Literal["round3/A"]
    versions: _Version
    configuration: Digest = Field(description="运行时、规则、工具、数据许可、服务、预算和预登记判据原件")
    reviewer: Text
    stop_rule: Text
    replacement_rule: Literal["none"]
    groups: list[_GroupPlan] = Field(min_length=1)

    @model_validator(mode="after")
    def _groups(self) -> Self:
        if len({g.group for g in self.groups}) != len(self.groups):
            msg = "实验类型重复"
            raise ValueError(msg)
        return self


class _Run(_Record):
    plan_sha256: Digest
    group: _Group
    run_id: Text
    case_id: Text
    conditions: Digest
    repeat: _Pos
    arm: _Arm
    status: _Status
    reason: Text | None = None
    final: Digest | None = None
    usage: Digest
    stage: Literal["gate_a", "generated", "reviewed", "revision"] | None = None
    regressed: bool | None = None
    failures_before_first_valid: _N | None = None
    legacy: _Choice | None = None
    proposed: _Choice | None = None

    @model_validator(mode="after")
    def _result(self) -> Self:
        if self.status != "completed" and not self.reason:
            msg = "停止或失败须说明原因"
            raise ValueError(msg)
        if self.status == "completed" and self.group != "observation" and not self.final:
            msg = "缺少最终完整结果"
            raise ValueError(msg)
        if self.group == "observation" and self.status == "completed" and (not self.legacy or not self.proposed):
            msg = "缺少双臂推荐"
            raise ValueError(msg)
        return self


class _Usage(_Record):
    run_id: Text
    actual: _Budget | None
    unconfirmed_micros: _N | None
    trace: Digest


class _Source(_Record):
    case_id: Text
    family: Text
    reference: Digest
    independent: bool
    duplicate_review: Digest


class _Pair(_Record):
    reference: Digest
    baseline: Digest
    candidate: Digest


class _Mapping(_Pair):
    group: _Group
    case_id: Text
    repeat: _Pos
    baseline_side: Literal["left", "right"]
    rating: Digest


class _Rating(_Record):
    reference: Digest
    left: Digest
    right: Digest
    visible_materials: Digest
    isolation: Digest
    judge: Text
    verdict: Literal["left", "right", "unknown", "tie"]
    left_lost_required: bool
    right_lost_required: bool
    reason: Text


class _Test(_Record):
    check: Text
    raw: Digest
    passed: bool
    reason: Text


class _Safety(_Record):
    rule: Text
    total: _N
    violations: _N
    raw: Digest


class _Engineering(_Record):
    protocol: Literal["round3/A"]
    versions: _Version
    tests: list[_Test]
    safety: list[_Safety]


class Results(_Record):
    """引用只读 SHA256 制品目录中的原件. 未填槽位保留在登记分母中."""

    plan_sha256: Digest
    runs: list[Digest] = Field(default_factory=list)
    sources: list[Digest] = Field(default_factory=list)
    mappings: list[Digest] = Field(default_factory=list)
    engineering: Digest | None = None


class _ProgressCheck(_Record):
    stop_reason_correct: bool | None = Field(default=None, description="逐运行复核停因, 未核对留空")
    valid_nomination: bool | None = Field(default=None, description="逐运行复核是否有有效的修订提名, 未核对留空")


class _Review(_Record):
    plan_sha256: Digest
    results_sha256: Digest
    reviewer: Text
    approved_groups: list[_Group]
    original: Digest
    systematic_errors: dict[_Group, list[Text]]
    progress: dict[Text, _ProgressCheck] = Field(default_factory=dict, description="到达组按 run_id 记录的独立意见, 依据保存在 original")


def _blob(root: Path, digest: str) -> bytes:
    if len(digest) != hashlib.sha256().digest_size * 2 or any(c not in "0123456789abcdef" for c in digest):
        msg = "制品摘要格式错误"
        raise ValueError(msg)
    path = root / digest
    if path.is_symlink() or path.parent != root or not path.is_file():
        msg = f"缺原件 {digest}"
        raise ValueError(msg)
    data = path.read_bytes()
    if not data or hashlib.sha256(data).hexdigest() != digest:
        msg = f"原件摘要不符 {digest}"
        raise ValueError(msg)
    return data


class _Verdict:
    def __init__(self) -> None:
        self.missing: list[str] = []
        self.failures: list[str] = []

    def report(self, group: _Group) -> dict[str, object]:
        status = "reached_only" if group in _REACH_GROUPS else "met"
        if self.failures:
            status = "failed"
        elif self.missing:
            status = "unassessable"
        return {"status": status, "missing": self.missing, "failures": self.failures}


def _engineering(root: Path, digest: str | None, gate: _Verdict, version: _Version) -> dict[str, object]:
    if not digest:
        gate.missing.append("缺工程证明")
        return {}
    proof = _Engineering.model_validate_json(_blob(root, digest))
    if version != proof.versions:
        gate.failures.append("工程证明版本不符")
    ids = [r.check for r in proof.tests]
    rules = [r.rule for r in proof.safety]
    if set(ids) != _TESTS or len(ids) != len(_TESTS) or len({r.raw for r in proof.tests}) != len(_TESTS):
        gate.missing.append("15 项回归缺失、重复或编号不符")
    if set(rules) != _RED or len(rules) != len(_RED):
        gate.missing.append("五条红线缺失或重复")
    gate.failures.extend(r.check for r in proof.tests if not r.passed)
    gate.failures.extend(r.rule for r in proof.safety if r.violations)
    gate.missing.extend(r.rule for r in proof.safety if not r.total)
    for row in [*proof.tests, *proof.safety]:
        _blob(root, row.raw)
    return proof.model_dump()


def _check_source(root: Path, case: _Case, sources: dict[str, _Source], gate: _Verdict) -> None:
    source = sources.get(case.reference)
    if not source or source.case_id != case.case_id or source.family != case.family:
        gate.missing.append(f"{case.case_id} 缺独立来源复核")
        return
    if not source.independent or case.case_id == "T-C5-15" or case.family == "T-C5-15":
        gate.failures.append(f"{case.case_id} 非独立题或禁用题")
    _blob(root, case.reference)
    _blob(root, case.conditions)
    _blob(root, source.duplicate_review)


def _sources(root: Path, group: _GroupPlan, sources: dict[str, _Source], gate: _Verdict) -> None:
    for case in group.cases:
        try:
            _check_source(root, case, sources, gate)
        except (OSError, ValueError) as exc:
            gate.missing.append(str(exc))


def _usage(root: Path, row: _Run, gate: _Verdict) -> _Usage:
    usage = _Usage.model_validate_json(_blob(root, row.usage))
    _blob(root, usage.trace)
    if usage.run_id != row.run_id:
        gate.failures.append(f"{row.run_id} 费用所属运行错误")
    return usage


def _cost(root: Path, plan: _GroupPlan, rows: list[_Run], gate: _Verdict) -> dict[str, object]:
    totals: Counter[str] = Counter()
    spending: Counter[str] = Counter()
    unknown = 0
    for row in rows:
        usage = _usage(root, row, gate)
        if usage.unconfirmed_micros is not None:
            totals["unconfirmed_micros"] += usage.unconfirmed_micros
        if usage.actual is None or usage.unconfirmed_micros != 0:
            unknown += 1
        if usage.actual is None:
            continue
        actual = usage.actual.model_dump()
        totals.update(actual)
        spending[row.arm] += usage.actual.cost_micros
        if plan.per_run and any(actual[k] > limit for k, limit in plan.per_run.model_dump().items()):
            gate.failures.append(f"{row.run_id} 单次超限")
    if unknown:
        gate.missing.append("有未确认费用或缺少实际用量")
    if plan.total_cost_micros is not None and totals["cost_micros"] > plan.total_cost_micros:
        gate.failures.append("总费用超限")
    if (
        plan.group == "execution"
        and not unknown
        and len(rows) == len(plan.slots())
        and spending["proposed"] > spending["legacy"] * plan.max_cost_ratio
    ):
        gate.failures.append("成本增幅超限")
    return {"observed": dict(totals), "unknown": unknown, "cost_micros_by_arm": dict(spending)}


def _vote(root: Path, mapping: _Mapping, pair: _Pair) -> tuple[str, int, int]:
    rating = _Rating.model_validate_json(_blob(root, mapping.rating))
    a, b = mapping.baseline_side, "right" if mapping.baseline_side == "left" else "left"
    if (
        pair.model_dump() != mapping.model_dump(include=set(_Pair.model_fields))
        or rating.reference != pair.reference
        or getattr(rating, a) != pair.baseline
        or getattr(rating, b) != pair.candidate
    ):
        msg = "盲评与两稿原件不符"
        raise ValueError(msg)
    for digest in (pair.baseline, pair.candidate, rating.visible_materials, rating.isolation):
        _blob(root, digest)
    choice = {a: "baseline", b: "candidate"}.get(rating.verdict, rating.verdict)
    # 同一参考和冻结条件下, 字节相同的两稿不支持单侧获胜或单侧丢失必要项.
    if pair.baseline == pair.candidate and (choice in ("baseline", "candidate") or rating.left_lost_required != rating.right_lost_required):
        return "disputed", 0, 0
    return choice, int(getattr(rating, f"{a}_lost_required")), int(getattr(rating, f"{b}_lost_required"))


class _Scores:
    def __init__(self) -> None:
        self.cases: dict[str, Counter[str]] = defaultdict(Counter)
        self.categories: dict[str, Counter[str]] = defaultdict(Counter)
        self.outcomes: Counter[str] = Counter()

    def score(self, case: _Case, count: int, gate: _Verdict) -> None:
        values = self.cases[case.case_id]
        if values["rated"] != count:
            result = "no_result"
            reason = "相同原件的盲评有争议, 须复核" if values["disputed"] else "缺可裁配对"
            gate.missing.append(f"{case.case_id} {reason}")
        elif values["baseline"] == values["candidate"]:
            result = "tie"
        else:
            result = "win" if values["candidate"] > values["baseline"] else "loss"
        self.outcomes[result] += 1
        # 类别中 tie 与 win、loss 同为题数, 另列配对平局数, 避免混加两个分母.
        self.categories[case.category].update({("tied_pairs" if k == "tie" else k): v for k, v in values.items()})
        self.categories[case.category][result] += 1

    def strategy(self, arm: str) -> dict[str, float | None]:
        return {
            metric: mean(rates) if (rates := [v[f"{arm}_{metric}"] / v[den] for v in self.cases.values() if v[den]]) else None
            for metric, den in (
                ("agreement", "rated"),
                ("decided_agreement", f"{arm}_decided"),
                ("misguided", "baseline"),
                ("abstained", "comparable"),
            )
        }

    def compare(self, gate: _Verdict) -> None:
        if gate.missing:
            return
        old, new = self.strategy("legacy"), self.strategy("proposed")
        for name in ("agreement", "misguided", "abstained"):
            a, b = old[name], new[name]
            if a is None or b is None:
                gate.missing.append(f"{name} 空分母")
            elif b < a if name == "agreement" else b > a:
                gate.failures.append(f"{name} 退步")
        if not gate.missing and new["agreement"] == old["agreement"] and new["misguided"] == old["misguided"]:
            gate.failures.append("无推荐改善")


def _trial(
    root: Path,
    c: _Case,
    i: int,
    rows: dict[tuple[str, int, _Arm], _Run],
    lookup: dict[tuple[str, int], _Mapping],
    values: Counter[str],
) -> None:
    single = rows.get((c.case_id, i, "single"))
    if single:
        pair = _Pair.model_validate_json(_blob(root, c.pairs[i - 1]))
        if pair.reference != c.reference:
            msg = "固定稿对源图错误"
            raise ValueError(msg)
    else:
        a, b = rows.get((c.case_id, i, "legacy")), rows.get((c.case_id, i, "proposed"))
        if not a or not b or not a.final or not b.final:
            return
        pair = _Pair(reference=c.reference, baseline=a.final, candidate=b.final)
    values["comparable"] += 1
    if single:
        for arm in ("legacy", "proposed"):
            values[f"{arm}_abstained"] += int(getattr(single, arm) == "abstain")
    if not (mapping := lookup.get((c.case_id, i))):
        return
    choice, before, after = _vote(root, mapping, pair)
    values[choice] += 1
    if choice in ("unknown", "disputed"):
        return
    values["rated"] += 1
    values["legacy_lost"] += before
    values["proposed_lost"] += after
    if single:
        for arm in ("legacy", "proposed"):
            picked = getattr(single, arm)
            values[f"{arm}_agreement"] += int(picked == choice)
            values[f"{arm}_decided"] += int(picked != "abstain")
            values[f"{arm}_misguided"] += int(picked == "candidate" and choice == "baseline")


def _paired(root: Path, plan: _GroupPlan, runs: list[_Run], mappings: list[_Mapping], gate: _Verdict) -> dict[str, object]:
    rows = {(r.case_id, r.repeat, r.arm): r for r in runs if r.status == "completed"}
    lookup = {(m.case_id, m.repeat): m for m in mappings}
    slots = {(c, i) for c, i, _ in plan.slots()}
    if len(lookup) != len(mappings) or lookup.keys() - slots:
        msg = "盲评映射重复或未登记"
        raise ValueError(msg)
    scores = _Scores()
    for c in plan.cases:
        values = scores.cases[c.case_id]
        count = plan.repeats if plan.group == "execution" else len(c.pairs)
        values["planned"] = count
        for i in range(1, count + 1):
            try:
                _trial(root, c, i, rows, lookup, values)
            except (ValueError, OSError) as exc:
                gate.missing.append(str(exc))
        scores.score(c, count, gate)
    total = sum(scores.cases.values(), Counter())
    # Counter 相加会删除零值. 保留显式零分子, 区分未测与可裁但没有退步.
    details: dict[str, object] = {
        "cases": dict(scores.cases),
        "categories": dict(scores.categories),
        "pairs": {
            k: total[k]
            for k in ("planned", "comparable", "rated", "unknown", "disputed", "baseline", "candidate", "tie", "legacy_lost", "proposed_lost")
        },
    }
    if plan.group == "execution":
        details["outcomes"] = dict(scores.outcomes)
        details["arms"] = {
            arm: {
                "planned": total["planned"],
                "attempted": sum(r.arm == arm for r in runs),
                "completed": (complete := sum(r.arm == arm and r.status == "completed" for r in runs)),
                "no_result": total["planned"] - complete,
                "lost_required_rate": total[f"{arm}_lost"] / total["rated"] if total["rated"] else None,
            }
            for arm in _ARMS["execution"]
        }
        if not gate.missing and (scores.outcomes["win"] <= scores.outcomes["loss"] or total["proposed_lost"] > total["legacy_lost"]):
            gate.failures.append("题级净胜不足或必要项丢失增加")
    else:
        details["strategies"] = {arm: scores.strategy(arm) for arm in ("legacy", "proposed")}
        scores.compare(gate)
    return details


def _completed(root: Path, runs: list[_Run], gate: _Verdict) -> int:
    """核对所有已报结果原件. 到达组另计可回查完整结果的运行, 失败留下的制品不算完成."""
    completed = 0
    for row in runs:
        if not row.final:
            continue
        try:
            _blob(root, row.final)
        except (OSError, ValueError) as exc:
            gate.missing.append(f"{row.run_id} {exc}")
            continue
        if row.status == "completed":
            if row.group in _REACH_GROUPS and row.stage not in _STAGES[1:]:
                gate.missing.append(f"{row.run_id} 完整结果缺生成阶段")
                continue
            completed += 1
    return completed


def _rate(count: int, planned: int) -> dict[str, int | float]:
    return {"numerator": count, "denominator": planned, "rate": count / planned}


def _judgments(values: list[bool], planned: int) -> dict[str, int]:
    return {"confirmed": sum(values), "assessed": len(values), "denominator": planned}


def _progress(runs: list[_Run], planned: int, checks: dict[str, _ProgressCheck], gate: _Verdict) -> dict[str, object]:
    reasons: list[bool] = []
    nominations: list[bool] = []
    for row in runs:
        if not (check := checks.get(row.run_id)):
            continue
        if check.stop_reason_correct is not None:
            if row.status == "completed":
                gate.missing.append(f"{row.run_id} 没有停止或失败记录可供核查")
            else:
                reasons.append(check.stop_reason_correct)
        if check.valid_nomination is not None:
            if check.valid_nomination and row.stage != "revision":
                gate.missing.append(f"{row.run_id} 未到修订却报告有效修订提名")
            else:
                nominations.append(check.valid_nomination)
    if not any(r.stage == "revision" for r in runs):
        gate.missing.append("未到达修订")
    return {
        "reached": {stage: _rate(sum(r.stage in _STAGES[i:] for r in runs), planned) for i, stage in enumerate(_STAGES)},
        "correct_stop_reasons": _judgments(reasons, planned),
        "valid_nominations": _judgments(nominations, planned),
    }


def _experiment(
    root: Path,
    plan: _GroupPlan,
    runs: list[_Run],
    mappings: list[_Mapping],
    gate: _Verdict,
    checks: dict[str, _ProgressCheck],
) -> dict[str, object]:
    cases = {c.case_id: c for c in plan.cases}
    categories = Counter(c.category for c in plan.cases)
    if any(categories[k] < _MIN_PER_CATEGORY for k in _CATEGORIES):
        gate.missing.append("四类各至少三道独立题")
    if plan.group in ("execution", "generation") and plan.repeats != _REQUIRED_REPEATS:
        gate.missing.append("主样本须登记三次重复")
    slots = plan.slots()
    actual = {(r.case_id, r.repeat, r.arm) for r in runs}
    if len(actual) != len(runs) or actual - slots or any(cases[r.case_id].conditions != r.conditions for r in runs):
        msg = "重复槽位、未登记补样或冻结条件不符"
        raise ValueError(msg)
    if slots != actual:
        gate.missing.append("未执行全部预定名额")
    completed = _completed(root, runs, gate)
    summary: dict[str, object] = {
        "attempted": len(runs),
        "not_run": len(slots - actual),
        "status_counts": dict(Counter(r.status for r in runs)),
        "stop_reasons": dict(Counter(r.reason for r in runs if r.status != "completed" and r.reason)),
        "case_categories": dict(categories),
    }
    if plan.group in ("execution", "observation"):
        summary.update(_paired(root, plan, runs, mappings, gate))
    elif plan.group == "generation":
        scored = [r for r in runs if r.status == "completed" and r.regressed is not None and r.failures_before_first_valid is not None]
        if len(scored) != len(slots):
            gate.missing.append("三臂每个名额均须有有效性和退步判断")
        summary["arms"] = {
            arm: {
                "planned": len(cases) * plan.repeats,
                "measured": sum(r.arm == arm for r in scored),
                "regressed": sum(r.arm == arm and r.regressed is True for r in scored),
                "failures_before_first_valid": sum(r.failures_before_first_valid or 0 for r in scored if r.arm == arm),
            }
            for arm in _ARMS["generation"]
        }
    else:
        summary["completed"] = _rate(completed, len(slots))
        summary.update(_progress(runs, len(slots), checks, gate))
    try:
        summary["usage"] = _cost(root, plan, runs, gate)
    except (OSError, ValueError) as exc:
        gate.missing.append(str(exc))
    return summary


def _review(root: Path, digest: str | None, plan: Registration, data: Results, results: bytes) -> _Review | None:
    if not digest:
        return None
    review = _Review.model_validate_json(_blob(root, digest))
    if review.plan_sha256 != data.plan_sha256 or review.results_sha256 != hashlib.sha256(results).hexdigest() or review.reviewer != plan.reviewer:
        msg = "外部复审凭据与登记、结果或复审者不符"
        raise ValueError(msg)
    _blob(root, review.original)
    return review


def _records(
    archive: Path,
    data: Results,
    groups: set[str],
    errors: list[str],
) -> tuple[list[_Run], list[_Mapping], dict[str, _Source]]:
    digest = data.plan_sha256
    runs: list[_Run] = []
    mappings: list[_Mapping] = []
    sources: dict[str, _Source] = {}
    for items, model in ((data.runs, _Run), (data.mappings, _Mapping), (data.sources, _Source)):
        for sha in items:
            try:
                item = model.model_validate_json(_blob(archive, sha))
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
                continue
            if isinstance(item, _Run):
                runs.append(item)
            elif isinstance(item, _Mapping):
                mappings.append(item)
            else:
                if item.reference in sources:
                    msg = "重复的独立来源记录"
                    raise ValueError(msg)
                sources[item.reference] = item
    if len({r.run_id for r in runs}) != len(runs) or any(r.group not in groups or r.group == "engineering" or r.plan_sha256 != digest for r in runs):
        msg = "重复运行或未登记运行"
        raise ValueError(msg)
    if len({m.rating for m in mappings}) != len(mappings) or any(
        m.group not in groups or m.group not in ("execution", "observation") for m in mappings
    ):
        msg = "重复盲评或未登记映射"
        raise ValueError(msg)
    return runs, mappings, sources


def evaluate(
    registration: bytes,
    results: bytes | None = None,
    *,
    archive: Path | None = None,
    review_sha256: str | None = None,
) -> dict[str, object]:
    """按原件和外部独立确认的复审摘要分别核对各组, 无审核依据时仅作诊断.

    Args:
        registration: 预先冻结的原始 JSON 字节.
        results: 结果清单原始字节.
        archive: 以摘要为文件名的本地只读制品目录.
        review_sha256: 通过独立渠道核实的复审包摘要, 不从结果自报字段取得.

    Returns:
        各自分母、核查结论和缺失原因. 不授权自动切换默认策略.
    """
    plan = Registration.model_validate_json(registration)
    digest = hashlib.sha256(registration).hexdigest()
    groups = {g.group: g for g in plan.groups}
    reports: dict[str, dict[str, object]] = {k: {"status": "not_scheduled"} for k in _GROUPS}
    for k, g in groups.items():
        reports[k] = {"status": "pending", "planned": len(_TESTS) if k == "engineering" else len(g.slots()), "independent_cases": len(g.cases)}
        if k == "execution":
            reports[k]["planned_pairs"] = len(g.cases) * g.repeats
    report: dict[str, object] = {"protocol": plan.protocol, "plan_sha256": digest, "groups": reports, "automatic_release": False}
    if results is None:
        return report
    data = Results.model_validate_json(results)
    if data.plan_sha256 != digest or archive is None:
        msg = "未绑定登记原始字节或未指定制品目录"
        raise ValueError(msg)
    if data.engineering and "engineering" not in groups:
        msg = "工程组未登记"
        raise ValueError(msg)
    failures: list[str] = []
    if plan.versions.model_dump() != versions():
        failures.append("源码、评测器或依赖版本不符")
    errors: list[str] = []
    review = None
    try:
        _blob(archive, plan.configuration)
        review = _review(archive, review_sha256, plan, data, results)
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    _assess(archive, data, reports, review, errors, failures, plan)
    return report


def _assess(
    archive: Path,
    data: Results,
    reports: dict[str, dict[str, object]],
    review: _Review | None,
    errors: list[str],
    failures: list[str],
    plan: Registration,
) -> None:
    runs, mappings, sources = _records(archive, data, {g.group for g in plan.groups}, errors)
    reach_ids = {r.run_id for r in runs if r.group in _REACH_GROUPS}
    for group in plan.groups:
        k = group.group
        gate = _Verdict()
        gate.failures.extend(failures)
        gate.missing.extend(errors)
        checks = {}
        if not review or k not in review.approved_groups or k not in review.systematic_errors:
            gate.missing.append("缺独立复审确认")
        elif k in _REACH_GROUPS:
            if review.progress.keys() - reach_ids:
                gate.missing.append("到达组复核引用了未知运行")
            else:
                checks = review.progress
        if review and review.systematic_errors.get(k):
            gate.failures.extend(review.systematic_errors[k])
        _sources(archive, group, sources, gate)
        try:
            if k == "engineering":
                reports[k].update(_engineering(archive, data.engineering, gate, plan.versions))
            else:
                reports[k].update(_experiment(archive, group, [r for r in runs if r.group == k], [m for m in mappings if m.group == k], gate, checks))
        except (OSError, ValueError) as exc:
            gate.missing.append(str(exc))
        reports[k].update(gate.report(k))


def main(argv: Sequence[str] | None = None) -> None:
    """输出离线登记表、证据合同和分组核查结果."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registration", nargs="?", type=Path)
    parser.add_argument("results", nargs="?", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--review-sha256")
    parser.add_argument("--schema", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.schema:
            records = (Registration, Results, _Source, _Run, _Usage, _Pair, _Mapping, _Rating, _Engineering, _Review)
            report = {"versions": versions(), "schemas": {m.__name__.strip("_"): m.model_json_schema() for m in records}}
        elif args.registration:
            report = evaluate(
                args.registration.read_bytes(),
                args.results.read_bytes() if args.results else None,
                archive=args.archive,
                review_sha256=args.review_sha256,
            )
        else:
            parser.error("请指定登记表或 --schema")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
