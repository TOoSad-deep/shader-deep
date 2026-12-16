"""A15 的离线反例与正例. 临时目录中均为合成凭据, 不签发项目验收."""

from __future__ import annotations

import json
import unittest
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NotRequired, TypedDict
from unittest.mock import patch

from PIL import Image

from scripts.round3_evaluation import evaluate, versions

_COST = {"calls": 1, "physical_calls": 2, "input_tokens": 30, "output_tokens": 20, "renders": 4, "seconds": 3, "cost_micros": 50}
_RED = ("hard_lock_selected", "unauthorized_lock_change", "baseline_lost", "unchanged_credited", "identity_conflict")
_CATEGORIES = ("translation", "shared_material", "occlusion", "single")


class _FixtureResults(TypedDict):
    sources: list[str]
    runs: list[str]
    mappings: list[str]
    plan_sha256: NotRequired[str]
    engineering: NotRequired[str]


def _bytes(obj: object) -> bytes:
    return json.dumps(obj).encode()


class Round3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.versions = versions()
        self.identical_images = False
        # 并行开发的工作区可能在正反夹具间更新, 仅固定本例开始时的工作区快照.
        self.enterContext(patch("scripts.round3_evaluation.versions", return_value=self.versions))

    def put(self, obj: object) -> str:
        data = obj if isinstance(obj, bytes) else _bytes(obj)
        digest = sha256(data).hexdigest()
        (self.root / digest).write_bytes(data)
        return digest

    def read(self, digest: str) -> dict:
        return json.loads((self.root / digest).read_bytes())

    def register(self, group: str) -> None:
        self.group = group
        self.cases = []
        self.results: _FixtureResults = {"sources": [], "runs": [], "mappings": []}
        section = {"group": group}
        if group != "engineering":
            for i in range(12):
                src = {"case_id": f"id{i}", "family": f"original-{i}", "reference": self.put(f"image-{i}")}
                self.results["sources"].append(self.put({**src, "independent": True, "duplicate_review": self.put(f"checked-{i}")}))
                case = {**src, "category": _CATEGORIES[i % 4], "conditions": self.put(f"frozen-{i}")}
                if group == "observation":
                    case["pairs"] = [self.put(self.pair(case, 1))]
                self.cases.append(case)
            section.update(cases=self.cases, repeats=1 if group == "observation" else 3, per_run=_COST, total_cost_micros=10000)
        self.plan = {
            "protocol": "round3/A",
            "versions": self.versions,
            "configuration": self.put("protocol conditions"),
            "reviewer": "independent",
            "stop_rule": "frozen",
            "replacement_rule": "none",
            "groups": [section],
        }
        self.digest = self.put(self.plan)
        self.results["plan_sha256"] = self.digest

    def report(self, *, approved: bool = True, progress: dict | None = None) -> dict:
        review = self.put(
            {
                "plan_sha256": self.digest,
                "results_sha256": self.put(self.results),
                "reviewer": "independent",
                "approved_groups": [self.group],
                "original": self.put("fake review"),
                "systematic_errors": {self.group: []},
                **({"progress": progress} if progress else {}),
            }
        )
        result = evaluate(_bytes(self.plan), _bytes(self.results), archive=self.root, review_sha256=review if approved else None)
        self.assertFalse(result["automatic_release"])
        groups = result["groups"]
        if not isinstance(groups, dict):
            self.fail("缺分组结论")
        return groups

    def pair(self, case: dict, repeat: int) -> dict:
        key = f"{case['case_id']}-{repeat}"
        if self.identical_images:
            with BytesIO() as stream, Image.new("RGB", (1, 1), (int(case["case_id"][2:]), repeat, 0)) as frame:
                frame.save(stream, "PNG")
                digest = self.put(stream.getvalue())
            return {"baseline": digest, "candidate": digest, "reference": case["reference"]}
        return {"baseline": self.put(f"old-{key}"), "candidate": self.put(f"new-{key}"), "reference": case["reference"]}

    def run_slot(self, case: dict, repeat: int, arm: str, **extra: object) -> None:
        run_id = f"{case['case_id']}-{arm}-{repeat}"
        usage = self.put({"run_id": run_id, "actual": _COST, "unconfirmed_micros": 0, "trace": self.put(f"usage-{run_id}")})
        row = {
            "plan_sha256": self.digest,
            "run_id": run_id,
            "case_id": case["case_id"],
            "group": self.group,
            "repeat": repeat,
            "conditions": case["conditions"],
            "usage": usage,
            "arm": arm,
            "status": "completed",
            **extra,
        }
        self.results["runs"].append(self.put(row))

    def judge(self, case: dict, repeat: int, choice: str) -> None:
        pair = self.pair(case, repeat)
        rating = {
            "reference": pair["reference"],
            "left": pair["candidate"],
            "right": pair["baseline"],
            "visible_materials": self.put(pair),
            "isolation": self.put("independent evidence"),
            "judge": "external",
            "verdict": choice,
            "reason": "comparison",
            "left_lost_required": False,
            "right_lost_required": False,
        }
        mapping = {**pair, "group": self.group, "case_id": case["case_id"], "repeat": repeat, "baseline_side": "right", "rating": self.put(rating)}
        self.results["mappings"].append(self.put(mapping))

    def execution(self, failed: int = 0, *, choice: str = "left") -> None:
        self.register("execution")
        for i, case in enumerate(self.cases):
            for repeat in range(1, 4):
                if i < failed:
                    for arm in ("legacy", "proposed"):
                        self.run_slot(case, repeat, arm, status="failed", reason="budget")
                else:
                    pair = self.pair(case, repeat)
                    self.run_slot(case, repeat, "legacy", final=pair["baseline"])
                    self.run_slot(case, repeat, "proposed", final=pair["candidate"])
                    self.judge(case, repeat, choice)

    def test_identical_png_one_sided_ratings_are_disputed_even_with_review(self) -> None:
        self.identical_images = True
        for choice in ("left", "right"):
            self.execution(choice=choice)
            for approved in (True, False):
                with self.subTest(choice=choice, approved=approved):
                    report = self.report(approved=approved)["execution"]
                    self.assertEqual(report["status"], "unassessable")
                    self.assertEqual(report["pairs"]["disputed"], 36)
                    self.assertEqual(report["pairs"]["rated"], 0)
                    self.assertEqual(report["pairs"]["candidate"], 0)
                    self.assertEqual(report["pairs"]["baseline"], 0)
                    self.assertEqual(report["outcomes"], {"no_result": 12})
                    self.assertEqual(report["usage"]["cost_micros_by_arm"], {"legacy": 1800, "proposed": 1800})

    def test_identical_png_tie_requires_consistent_required_items(self) -> None:
        self.identical_images = True
        self.execution(choice="tie")
        report = self.report()["execution"]
        self.assertEqual(report["pairs"]["tie"], 36)
        self.assertEqual(report["pairs"]["rated"], 36)
        self.assertEqual(report["outcomes"], {"tie": 12})
        self.assertEqual(report["categories"]["single"]["tie"], 3)
        self.assertEqual(report["categories"]["single"]["tied_pairs"], 9)
        self.assertEqual(report["status"], "failed")  # 全平没有净胜.
        mapping = self.read(self.results["mappings"][0])
        rating = self.read(mapping["rating"])
        mapping["rating"] = self.put({**rating, "left_lost_required": True})
        self.results["mappings"][0] = self.put(mapping)
        disputed = self.report()["execution"]
        self.assertEqual(disputed["pairs"]["disputed"], 1)
        self.assertEqual(disputed["outcomes"], {"no_result": 1, "tie": 11})
        self.assertEqual(disputed["status"], "unassessable")
        mapping["rating"] = self.put({**rating, "verdict": "unknown"})
        self.results["mappings"][0] = self.put(mapping)
        unknown = self.report()["execution"]
        self.assertEqual(unknown["pairs"]["unknown"], 1)
        self.assertEqual(unknown["pairs"]["tie"], 35)
        self.assertEqual(unknown["pairs"]["disputed"], 0)
        self.assertEqual(unknown["status"], "unassessable")

    def test_identical_png_cannot_supply_a_confirmed_regression(self) -> None:
        self.identical_images = True
        self.register("observation")
        for case in self.cases:
            self.run_slot(case, 1, "single", legacy="candidate", proposed="baseline")
            self.judge(case, 1, "right")
        report = self.report()["observation"]
        self.assertEqual(report["status"], "unassessable")
        self.assertEqual(report["pairs"]["disputed"], 12)
        self.assertIsNone(report["strategies"]["proposed"]["misguided"])

    def test_execution_only_independent_denominators_and_usage(self) -> None:
        self.execution()
        result = self.report()
        self.assertEqual(result["execution"]["status"], "met")
        self.assertEqual(result["execution"]["planned"], 72)
        self.assertEqual(result["execution"]["pairs"]["rated"], 36)
        self.assertEqual(result["execution"]["outcomes"], {"win": 12})
        self.assertEqual(result["execution"]["usage"]["observed"]["physical_calls"], 144)
        self.assertEqual(result["execution"]["usage"]["observed"]["calls"], 72)
        for group in ("engineering", "observation", "generation", "autonomous"):
            self.assertEqual(result[group]["status"], "not_scheduled")
        self.assertEqual(self.report(approved=False)["execution"]["status"], "unassessable")
        self.results["mappings"].pop()
        self.assertEqual(self.report()["execution"]["status"], "unassessable")

    def test_double_failures_are_not_erased_by_one_win(self) -> None:
        self.execution(11)
        report = self.report()["execution"]
        self.assertEqual(report["status"], "unassessable")
        self.assertEqual(report["outcomes"], {"win": 1, "no_result": 11})
        self.assertEqual(report["status_counts"]["failed"], 66)
        self.assertEqual(report["pairs"]["planned"], 36)
        self.assertEqual(report["pairs"]["comparable"], 3)

    def test_wrong_mapping_missing_source_unknown_usage_and_extra_slots(self) -> None:
        self.execution()
        for records, changes in (
            (self.results["mappings"], {"baseline_side": "left"}),
            (self.results["sources"], {"independent": False}),
            (self.results["runs"], {"repeat": 4}),
        ):
            original = records[0]
            records[0] = self.put({**self.read(original), **changes})
            self.assertNotEqual(self.report()["execution"]["status"], "met")
            records[0] = original
        run = self.read(self.results["runs"][0])
        usage = self.read(run["usage"])
        for change in ({"actual": None}, {"unconfirmed_micros": 12}, {"actual": {**_COST, "physical_calls": 3}}):
            self.results["runs"][0] = self.put({**run, "usage": self.put({**usage, **change})})
            self.assertNotEqual(self.report()["execution"]["status"], "met")
        self.results["runs"][0] = self.put(run)
        (self.root / run["final"]).write_bytes(b"different")
        self.assertEqual(self.report()["execution"]["status"], "unassessable")

    def test_per_arm_single_measurement_does_not_qualify(self) -> None:
        self.register("generation")
        for i, case in enumerate(self.cases):
            for repeat in range(1, 4):
                for arm in ("legacy", "verified", "inherited"):
                    self.run_slot(
                        case, repeat, arm, final=self.put("frame"), failures_before_first_valid=1, regressed=False if i == 0 and repeat == 1 else None
                    )
        report = self.report()["generation"]
        self.assertEqual(report["status"], "unassessable")
        self.assertEqual(report["arms"]["legacy"]["measured"], 1)
        self.assertEqual(report["planned"], 108)

    def test_one_revision_among_all_failed_runs_proves_only_reach(self) -> None:
        for group in ("autonomous", "manual", "probe", "direct"):
            with self.subTest(group=group):
                self.register(group)
                for case in self.cases:
                    for repeat in range(1, 4):
                        stage = "revision" if case == self.cases[0] and repeat == 1 else None
                        self.run_slot(case, repeat, "single", status="failed", reason="budget", stage=stage)
                report = self.report()[group]
                self.assertEqual(report["status"], "reached_only")
                for stage in ("gate_a", "generated", "reviewed", "revision"):
                    self.assertEqual(report["reached"][stage], {"numerator": 1, "denominator": 36, "rate": 1 / 36})
                self.assertEqual(report["completed"]["numerator"], 0)
                self.assertEqual(report["stop_reasons"], {"budget": 36})
                self.assertEqual(report["valid_nominations"]["assessed"], 0)
                self.assertEqual(report["correct_stop_reasons"]["assessed"], 0)
                self.assertEqual(self.report(approved=False)[group]["status"], "unassessable")

    def test_progress_keeps_unrun_slots_and_requires_independent_judgments(self) -> None:
        self.register("autonomous")
        self.run_slot(self.cases[0], 1, "single", stage="gate_a", status="stopped", reason="risk_probe")
        self.run_slot(self.cases[0], 2, "single", stage="generated", status="failed", reason="transport")
        self.run_slot(self.cases[0], 3, "single", stage="reviewed", final=self.put("retained"))
        self.run_slot(self.cases[1], 1, "single", stage="revision", final=self.put("revised"))
        checks = {
            "id0-single-1": {"stop_reason_correct": True},
            "id0-single-2": {"stop_reason_correct": False},
            "id1-single-1": {"valid_nomination": True},
        }
        report = self.report(progress=checks)["autonomous"]
        self.assertEqual(report["status"], "unassessable")
        self.assertEqual(report["not_run"], 32)
        self.assertEqual([v["numerator"] for v in report["reached"].values()], [4, 3, 2, 1])
        self.assertEqual(report["completed"], {"numerator": 2, "denominator": 36, "rate": 2 / 36})
        self.assertEqual(report["valid_nominations"], {"confirmed": 1, "assessed": 1, "denominator": 36})
        self.assertEqual(report["correct_stop_reasons"], {"confirmed": 1, "assessed": 2, "denominator": 36})
        unreviewed = self.report(approved=False, progress=checks)["autonomous"]
        self.assertEqual(unreviewed["valid_nominations"]["assessed"], 0)
        self.assertEqual(unreviewed["correct_stop_reasons"]["assessed"], 0)

    def test_completed_runs_do_not_prove_nomination_or_autonomous_success(self) -> None:
        self.register("autonomous")
        for case in self.cases:
            for repeat in range(1, 4):
                stage = "reviewed" if repeat == 1 else "revision"
                self.run_slot(case, repeat, "single", stage=stage, final=self.put(f"{case['case_id']}-{repeat}"))
        report = self.report()["autonomous"]
        self.assertEqual(report["completed"]["numerator"], 36)
        self.assertEqual(report["status"], "reached_only")
        self.assertEqual(report["valid_nominations"]["assessed"], 0)
        for checks in (
            {"other": {"valid_nomination": True}},
            {"id0-single-1": {"valid_nomination": True}},
            {"id0-single-2": {"stop_reason_correct": True}},
        ):
            invalid = self.report(progress=checks)["autonomous"]
            self.assertEqual(invalid["status"], "unassessable")
            self.assertEqual(invalid["valid_nominations"]["confirmed"], 0)
            self.assertEqual(invalid["correct_stop_reasons"]["confirmed"], 0)
        (self.root / self.read(self.results["runs"][0])["final"]).write_bytes(b"different")
        damaged = self.report()["autonomous"]
        self.assertEqual(damaged["status"], "unassessable")
        self.assertEqual(damaged["completed"]["numerator"], 35)
        self.assertEqual(damaged["usage"]["observed"]["calls"], 36)

    def test_duplicate_family_and_missing_class(self) -> None:
        self.register("execution")
        self.cases[0]["family"] = self.cases[1]["family"]
        with self.assertRaisesRegex(ValueError, "重复"):
            evaluate(_bytes(self.plan))
        self.register("execution")
        for case in self.cases:
            case["category"] = "translation"
        self.digest = self.results["plan_sha256"] = self.put(self.plan)
        report = self.report()["execution"]
        self.assertEqual(report["status"], "unassessable")
        self.assertIn("四类各至少三道独立题", report["missing"])
        self.assertEqual(report["not_run"], 72)

    def test_observation_requires_decisions_and_confirmed_regressions(self) -> None:
        for choice, pick, expected in (("right", "baseline", "met"), ("left", "candidate", "unassessable"), ("right", "abstain", "failed")):
            self.register("observation")
            for case in self.cases:
                self.run_slot(case, 1, "single", legacy="candidate", proposed=pick)
                self.judge(case, 1, choice)
            self.assertEqual(self.report()["observation"]["status"], expected)

    def test_engineering_proofs_bound_to_version_scope_raw_and_independent_review(self) -> None:
        self.register("engineering")
        checks = [{"check": f"round3/A/A{i:02}", "raw": self.put(f"regression-{i}"), "passed": True, "reason": "checked"} for i in range(1, 16)]
        rules = [{"rule": r, "total": 2, "violations": 0, "raw": self.put(r)} for r in _RED]
        proof = {"protocol": "round3/A", "versions": self.versions, "tests": checks, "safety": rules}
        self.results["engineering"] = self.put(proof)
        self.assertEqual(self.report(approved=False)["engineering"]["status"], "unassessable")
        self.assertEqual(self.report()["engineering"]["status"], "met")
        for change in (
            {"tests": checks[:11]},
            {"tests": checks[:1] + checks[2:]},
            {"tests": checks[:12] + checks[13:]},
            {"tests": [checks[1], *checks[1:]]},
            {"tests": [{**checks[0], "check": "P0-1"}, *checks[1:]]},
            {"versions": {**self.versions, "source": "0" * 64}},
            {"versions": {**self.versions, "evaluator": "0" * 64}},
            {"safety": rules[:-1]},
            {"safety": [{**rules[0], "total": 0}, *rules[1:]]},
            {"safety": [rules[0], {**rules[1], "violations": 1}, *rules[2:]]},
            {"tests": [{**checks[0], "raw": "0" * 64}, *checks[1:]]},
        ):
            self.results["engineering"] = self.put({**proof, **change})
            self.assertNotEqual(self.report()["engineering"]["status"], "met")
