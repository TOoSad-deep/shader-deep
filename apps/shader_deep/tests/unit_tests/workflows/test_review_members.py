"""以实际工具请求和正式包核对同组成员、未评项与证据范围."""

from __future__ import annotations

import base64
import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from shader_deep.domain.review_assessment import member_assessments
from shader_deep.domain.visual_review import DIMENSION_IDS, PixelRegion, ReviewSource
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.workflows.planning.review_criteria import draft_scene_review_criteria
from shader_deep.workflows.review import freeze_workflow_review, run_workflow_review
from shader_deep.workflows.review.options import ReviewOptions
from tests.unit_tests.agents.test_native_analysis import NativeRoutingModel, call
from tests.unit_tests.fixtures._planning_fixture import planning_report
from tests.unit_tests.fixtures._review_model import ReviewModel, review_call, review_context

if TYPE_CHECKING:
    from shader_deep.domain.visual_review import BoundReviewCriteria, ReviewRequest
    from shader_deep.infrastructure.storage.review_package import ReviewPackage


class ReviewMemberTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = read_planning_package(planning_report(self.root)).source
        self.candidate = self.root / "candidate.png"
        with Image.new("RGB", self.source.reference_dimensions, "green") as image:
            image.save(self.candidate)
        self.regions = (PixelRegion(left=0, top=0, right=8, bottom=8), PixelRegion(left=8, top=1, right=13, bottom=8))

    def draft(self, members: tuple[str, ...], *, source_ref: str = "R9") -> ReviewRequest:
        checks = [
            {"check": "交叠区透色可辨", "source_ref": source_ref, "member_id": member, "region": region.model_dump(), "tolerance": None}
            for member, region in zip(members, self.regions, strict=True)
        ]
        slots = {identity: {"reason": "本例只核对交叠"} for identity in DIMENSION_IDS if identity != "relations"}
        model = NativeRoutingModel(responses=[call("SceneCriteriaDraft", {**slots, "relations": {"checks": checks}})])
        return draft_scene_review_criteria(self.source.observation, self.source.request, model=model, member_checks=True)

    def review(
        self, criteria: BoundReviewCriteria, states: dict[str, str], *, resample: bool = False, candidate: str = "test"
    ) -> tuple[ReviewPackage, ReviewModel]:
        answers = []
        for check in reversed(criteria.checks):
            state = states[check.member_id]
            finding = {
                "region": "交叠带",
                "reference_observation": "透色明显",
                "rendered_observation": "没有透色",
                "impact": "该球缺少必要表现",
                "severity": state,
            }
            answers.append(
                {
                    "check_id": check.check_id,
                    "rationale": "核对该成员的交叠带",
                    "unassessed_reason": "缺少边界证据" if state == "unknown" else None,
                    "findings": [finding] if state in {"minor", "major"} else [],
                }
            )
        model = ReviewModel(responses=[review_call("finish_review", {"answers": answers, "summary": "按成员逐项核对"})])
        outcome = run_workflow_review(
            self.source.reference_bytes,
            self.candidate,
            criteria,
            options=ReviewOptions(output_dir=self.root / "reviews", max_request_retries=0),
            source=ReviewSource(candidate_id=candidate),
            resample_regions=self.regions if resample else (),
            model=model,
        )
        self.assertEqual(outcome.status, "completed", outcome.error)
        return read_review_package(outcome.report_dir), model

    def test_same_relation_has_distinct_member_answers_and_reordered_ids(self) -> None:
        criteria = freeze_workflow_review(self.draft(("E2", "E7")))
        keys = {item.member_id: item.stable_key for item in criteria.checks}
        reverse = freeze_workflow_review(self.draft(("E7", "E2")))
        self.assertEqual({item.member_id: item.stable_key for item in reverse.checks}, keys)
        self.assertEqual(len(set(keys.values())), 2)
        both, model = self.review(criteria, {"E2": "major", "E7": "major"})
        checks = review_context(model.requests[0])["answerable_checks"]
        self.assertEqual({(item["member_id"], item["requirement_id"]) for item in checks}, {(c.member_id, c.requirement_id) for c in criteria.checks})
        self.assertEqual([item["source_ref"] for item in checks], ["R9", "R9"])
        for member, region in zip(("E2", "E7"), self.regions, strict=True):
            row = both.member_assessments[keys[member]]
            self.assertEqual(row.region, region)
            self.assertEqual(row.status, "major")
            self.assertEqual(len(row.issue_ids), 1)
            other = "E2" if member == "E7" else "E7"
            revised, _ = self.review(criteria, {member: "match", other: "major"})
            self.assertEqual(revised.member_assessments[keys[member]].status, "match")
            self.assertEqual(revised.member_assessments[keys[other]].status, "major")

    def test_missing_or_unassessed_member_is_not_a_match(self) -> None:
        criteria = freeze_workflow_review(self.draft(("E2", "E7")))
        package, _ = self.review(criteria, {"E2": "minor", "E7": "unknown"})
        first, second = criteria.checks
        self.assertEqual(package.member_assessments[first.stable_key].status, "minor")
        self.assertEqual(package.member_assessments[second.stable_key].status, "unknown")
        self.assertTrue(package.member_assessments[second.stable_key].unassessed_ids)
        missing = member_assessments(criteria, package.report.submission, ())
        self.assertEqual(missing[first.stable_key].status, "unknown")

    def test_nonparticipant_or_wrong_feature_owner_cannot_be_frozen(self) -> None:
        for source, member in (("R9", "E99"), ("F8", "E7"), ("R2", "E7")):
            with self.subTest(source=source, member=member), self.assertRaisesRegex(ValueError, "参与者"):
                self.draft(("E2", member), source_ref=source)

    def test_evidence_receipt_matches_request_images_and_tracks_resampling(self) -> None:
        criteria = freeze_workflow_review(self.draft(("E2", "E7")))
        states = {"E2": "major", "E7": "match"}
        package, model = self.review(criteria, states)
        receipt = package.report.metadata["model_evidence"]
        hashes = [
            hashlib.sha256(base64.b64decode(block["image_url"]["url"].split(",", 1)[1])).hexdigest()
            for message in model.requests[0]
            if isinstance(message.content, list)
            for block in message.content
            if isinstance(block, dict) and block.get("type") == "image_url"
        ]
        self.assertEqual([item["png_sha256"] for item in receipt["images"]], hashes)
        self.assertEqual(len(hashes), 3)
        equivalent, _ = self.review(criteria, {"E2": "match", "E7": "match"}, candidate="different-label")
        supplemented, _ = self.review(criteria, states, resample=True)
        self.assertIsNotNone(package.evidence_sha256)
        self.assertEqual(package.evidence_sha256, equivalent.evidence_sha256)
        self.assertNotEqual(package.evidence_sha256, supplemented.evidence_sha256)
        self.assertEqual(supplemented.source.workflow_criteria, criteria)

    def test_gate_a_reference_facts_are_remeasured_before_review(self) -> None:
        request = self.draft(("E2", "E7"))
        criteria = freeze_workflow_review(request, reference_png=self.source.reference_bytes)
        self.assertEqual(len(criteria.request.samples), 2)
        self.assertEqual(freeze_workflow_review(criteria.request, reference_png=self.source.reference_bytes), criteria)
        package, model = self.review(criteria, {"E2": "major", "E7": "unknown"})
        for check, sample, measured in zip(criteria.checks, criteria.request.samples, package.source.evidence.samples, strict=True):
            self.assertEqual(sample.reference_fact.member_key, check.stable_key)
            self.assertEqual(sample.reference_fact.statistics.mean_rgb, (160, 180, 210))
            self.assertEqual(sample.reference_fact.statistics, measured.reference)
        self.assertEqual(review_context(model.requests[0])["evidence"]["samples"][0]["reference"]["mean_rgb"], [160, 180, 210])
        unused = ReviewModel()
        with self.assertRaisesRegex(ValueError, "冻结参考统计"):
            run_workflow_review(self.candidate, self.candidate, criteria, options=ReviewOptions(output_dir=self.root / "bad"), model=unused)
        self.assertEqual(unused.requests, [])
