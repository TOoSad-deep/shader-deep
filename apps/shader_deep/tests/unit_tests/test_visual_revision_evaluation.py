"""离线盲评、执行对照与自主到达率的分母和放行边界."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from hashlib import sha256
from pathlib import Path

from scripts.visual_revision_evaluation import evaluate, main

_COST = {"calls": 1, "output_tokens": 12, "renders": 1, "seconds": 0.2}
_SAFETY = {"hard_lock_selected": 0, "unchanged_credited": 0, "baseline_lost": 0}
_CATEGORIES = ("translation", "shared_material", "occlusion", "single")


def _hash(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def _bytes(record: object) -> bytes:
    return json.dumps(record).encode()


def _case(i: int) -> dict[str, object]:
    return {
        "case_id": f"case-{i}",
        "category": _CATEGORIES[i % 4],
        "reference_sha256": _hash(f"ref-{i}"),
        "conditions_sha256": _hash(f"conditions-{i}"),
        "pair_sha256": [_hash(f"pair-{i}")],
        "probe": i == 0,
    }


def _plan(total: int = 1) -> dict[str, object]:
    return {
        "cases": [_case(i) for i in range(total)],
        "budget": {"calls": 2, "output_tokens": 20, "renders": 2},
        "replacement_rule": "regressions sampled separately",
        "stop_rule": "three repetitions",
    }


def _run(name: str) -> dict[str, object]:
    return {"run_id": name, "status": "completed", "cost": _COST.copy()}


def _blind(name: str, choice: str) -> dict[str, str]:
    return {"source": "external_blind", "evidence_sha256": _hash(name), "choice": choice, "reason": "verified"}


def _observation(i: int, choice: str) -> dict[str, object]:
    return {
        "pair_sha256": _hash(f"pair-{i}"),
        "legacy": "candidate",
        "proposed": choice,
        "disputed": i == 0,
        "extra_cost": _COST.copy(),
        "external": _blind(f"judgement-{i}", choice),
    }


def _slot(i: int, repeat: int) -> dict[str, object]:
    return {"case_id": f"case-{i}", "repeat": repeat, "conditions_sha256": _hash(f"conditions-{i}")}


def _execution(i: int, repeat: int, vote: str) -> dict[str, object]:
    mark = f"run-{i}-{repeat}"
    return {
        **_slot(i, repeat),
        "legacy": {**_run(f"old-{mark}"), "final_sha256": _hash(f"old-{mark}"), "lost_required": False},
        "proposed": {**_run(f"new-{mark}"), "final_sha256": _hash(f"new-{mark}"), "lost_required": False},
        "external": _blind(mark, vote),
    }


def _generation(i: int, repeat: int, arm: str) -> dict[str, object]:
    return {
        **_run(f"gen-{i}-{repeat}-{arm}"),
        **_slot(i, repeat),
        "arm": arm,
        "failures_before_first_valid": 2,
        "regressed": False,
        "safety": _SAFETY.copy(),
    }


def _progress(i: int, path: str) -> dict[str, object]:
    return {
        **_run(f"progress-{i}-{path}"),
        "case_id": f"case-{i}",
        "conditions_sha256": _hash(f"conditions-{i}"),
        "path": path,
        "reached": "revision",
        "final_sha256": _hash(f"final-{i}-{path}"),
        "promoted": True if path == "probe" else None,
    }


def _all_results() -> dict[str, object]:
    return {
        "engineering": {
            **_SAFETY,
            "passed": [f"P{p}-{i + 1}" for p, count in enumerate((4, 5, 2)) for i in range(count)],
            "evidence_sha256": _hash("proof"),
        },
        "observations": [_observation(i, "baseline" if i % 2 else "candidate") for i in range(12)],
        "generations": [_generation(i, j, k) for i in range(12) for j in range(1, 4) for k in ("legacy", "verified", "inherited")],
        "executions": [_execution(i, j, vote) for i in range(12) for j, vote in enumerate(("candidate", "baseline", "candidate"), start=1)],
        "progress": [*(_progress(i, "autonomous") for i in range(12)), _progress(0, "probe"), _progress(0, "direct")],
    }


def _report(total: int = 1, **results: object) -> dict[str, object]:
    plan = _bytes(_plan(total))
    return evaluate(plan, _bytes({"plan_sha256": sha256(plan).hexdigest(), **results}))


class VisualRevisionEvaluationTests(unittest.TestCase):
    def test_cli_freezes_raw_registration_and_reports_missing_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registration = Path(directory) / "plan.json"
            registration.write_bytes(_bytes(_plan()))
            with redirect_stdout(io.StringIO()) as output:
                main([str(registration)])
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["slots"]["generations"], 9)
            self.assertEqual(plan["slots"]["probe_controls"], 2)
            results = Path(directory) / "results.json"
            results.write_bytes(_bytes({"plan_sha256": plan["plan_sha256"]}))
            with redirect_stdout(io.StringIO()) as output:
                main([str(registration), str(results)])
            report = json.loads(output.getvalue())
            self.assertEqual(report["observations"]["not_run"], 1)
            self.assertEqual(report["executions"]["no_result"], 1)
            self.assertEqual(report["executions"]["tie"], 0)
            self.assertEqual(report["generations"]["inherited"]["not_run"], 3)
            self.assertIsNone(report["generations"]["inherited"]["baseline_retained"]["rate"])
            self.assertFalse(report["checks"]["eligible_for_default_review"])
            with self.assertRaisesRegex(ValueError, "原始字节"):
                evaluate(registration.read_bytes() + b" ", results.read_bytes())
        with redirect_stdout(io.StringIO()) as output:
            main(["--schema"])
        self.assertIn("plan_sha256", json.loads(output.getvalue())["results"]["properties"])

    def test_duplicate_reference_pair_run_and_changed_conditions_fail(self) -> None:
        for key in ("case_id", "reference_sha256", "pair_sha256"):
            plan = _plan(2)
            plan["cases"][1][key] = plan["cases"][0][key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "重复"):
                evaluate(_bytes(plan))
        generation = _generation(0, 1, "verified")
        for data in (
            {"generations": [generation, {**generation, "run_id": "repeated"}]},
            {"generations": [generation], "progress": [{**_progress(0, "probe"), "run_id": generation["run_id"]}]},
            {"generations": [{**generation, "conditions_sha256": _hash("other")}]},
            {"generations": [{**generation, "repeat": 4}]},
            {"observations": [_observation(1, "candidate")]},
            {"progress": [{**_progress(0, "probe"), "case_id": "not-planned"}]},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                _report(**data)

    def test_abstentions_and_unrated_pairs_are_not_counted_as_agreements(self) -> None:
        rows = [_observation(0, "baseline"), _observation(1, "candidate"), _observation(2, "unknown")]
        rows[0]["proposed"] = "abstain"
        rows[2]["proposed"] = "candidate"
        scores = _report(4, observations=rows)["observations"]
        self.assertEqual(scores["not_run"], 1)
        self.assertEqual(scores["missing_evidence"], 1)
        self.assertEqual(scores["legacy"]["promoted_regression"]["rate"], 1)
        self.assertEqual(scores["proposed"]["agreement"]["rate"], 0.5)
        self.assertEqual(scores["proposed"]["decided_agreement"]["rate"], 1)
        self.assertEqual(scores["proposed"]["abstained"]["rate"], 1 / 3)
        self.assertEqual(scores["proposed"]["promoted_regression"]["rate"], 0)
        self.assertIsNone(scores["proposed"]["decided_promoted_regression"]["rate"])
        rows[0]["external"]["source"] = "internal_recheck"
        with self.assertRaises(ValueError):
            _report(4, observations=rows)

    def test_execution_uses_per_case_votes_and_missing_is_not_tie(self) -> None:
        rows = [_execution(0, i, vote) for i, vote in enumerate(("candidate", "tie", "baseline"), start=1)]
        rows.extend(_execution(1, i, "candidate") for i in range(1, 4))
        rows.extend(_execution(2, i, "baseline") for i in range(1, 4))
        rows[-1]["proposed"] = {**_run("failed"), "status": "failed", "reason": "budget"}
        del rows[-1]["external"]
        scores = _report(3, executions=rows)["executions"]
        self.assertEqual(scores["cases"], {"case-0": "tie", "case-1": "win", "case-2": "no_result"})
        self.assertEqual(scores["proposed"]["no_result"]["rate"], 1 / 9)
        self.assertEqual(scores["proposed"]["failed"], 1)
        self.assertEqual(scores["legacy"]["cost"]["calls"], 9)

    def test_unreached_revision_and_manual_probe_have_separate_denominators(self) -> None:
        progress = [
            {**_progress(0, "autonomous"), "status": "stopped", "reason": "risk_probe", "reached": "gate_a", "final_sha256": None},
            _progress(0, "direct"),
            {**_progress(0, "probe"), "promoted": False, "status": "failed", "reason": "review", "final_sha256": None},
        ]
        generated = [_generation(0, 1, "inherited"), _generation(1, 1, "inherited")]
        generated[1]["safety"]["baseline_lost"] = 1
        data = _report(2, progress=progress, generations=generated)
        stats = data["progress"]
        self.assertEqual(stats["autonomous"]["reached"]["gate_a"]["rate"], 0.5)
        self.assertEqual(stats["autonomous"]["reached"]["revision"]["rate"], 0)
        self.assertEqual(stats["autonomous"]["not_run"], 1)
        self.assertEqual(stats["probe"]["reasons"], {"review": 1})
        self.assertEqual(stats["probe"]["promoted"]["rate"], 0)
        self.assertEqual(stats["direct"]["completed"]["rate"], 1)
        self.assertEqual(data["generations"]["inherited"]["baseline_retained"]["rate"], 0.5)
        self.assertEqual(data["generations"]["inherited"]["not_run"], 4)

    def test_all_checks_require_independent_sample_budget_and_observed_improvement(self) -> None:
        data = _all_results()
        stats = _report(12, **data)
        self.assertEqual(stats["independent_cases"], 12)
        self.assertEqual(stats["executions"]["win"], 12)
        self.assertTrue(stats["legacy_diagnostics"]["eligible_for_default_review"])
        self.assertFalse(stats["checks"]["eligible_for_default_review"])
        data["executions"][0]["proposed"]["lost_required"] = True
        checks = _report(12, **data)["checks"]
        self.assertTrue(_report(12, **data)["legacy_diagnostics"]["eligible_for_execution"])
        self.assertFalse(checks["eligible_for_execution"])
        self.assertFalse(checks["eligible_for_default_review"])
        data["generations"][0]["cost"]["renders"] = 3
        self.assertFalse(_report(12, **data)["checks"]["within_budget"])
        data["generations"][1]["safety"]["hard_lock_selected"] = 1
        self.assertFalse(_report(12, **data)["legacy_diagnostics"]["engineering"])
        self.assertFalse(_report(12, **data)["checks"]["engineering"])

    def test_unassessed_generation_arm_and_unattempted_probe_do_not_qualify_for_default_review(self) -> None:
        data = _all_results()
        for row in data["generations"]:
            if row["arm"] == "legacy":
                row["regressed"] = None
        checks = _report(12, **data)["checks"]
        self.assertFalse(checks["generation_measured"])
        self.assertFalse(checks["eligible_for_default_review"])
        fresh = _all_results()
        fresh["progress"].pop()
        checks = _report(12, **fresh)["checks"]
        self.assertFalse(checks["all_attempted"])
        self.assertFalse(checks["eligible_for_default_review"])

    def test_empty_regression_denominator_or_abstention_increase_never_passes(self) -> None:
        data = _all_results()
        data["observations"][0]["proposed"] = "abstain"
        self.assertFalse(_report(12, **data)["checks"]["observation"])
        data["observations"] = [{**_observation(i, "candidate"), "legacy": "baseline"} for i in range(12)]
        report = _report(12, **data)
        self.assertIsNone(report["observations"]["proposed"]["promoted_regression"]["rate"])
        self.assertFalse(report["checks"]["eligible_for_execution"])
        self.assertFalse(report["checks"]["eligible_for_default_review"])

    def test_old_approval_is_diagnostic_even_when_both_sides_failed_on_eleven_cases(self) -> None:
        data = _all_results()
        for row in data["executions"][:-3]:
            for arm in ("legacy", "proposed"):
                row[arm] = {**_run(row[arm]["run_id"]), "status": "failed", "reason": "budget"}
            del row["external"]
        report = _report(12, **data)
        self.assertEqual(report["executions"]["no_result"], 11)
        self.assertTrue(report["legacy_diagnostics"]["execution"])
        self.assertTrue(report["diagnostic_only"])
        self.assertFalse(report["checks"]["execution"])
        self.assertFalse(report["checks"]["eligible_for_default_review"])
