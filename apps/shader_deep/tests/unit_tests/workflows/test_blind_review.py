"""匿名复核走正式报告包和真实预算包装, 只替换最末端的无网络模型."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from shader_deep.domain.visual_review import PixelRegion, RequiredRegion, ReviewCoverage, ReviewSource
from shader_deep.domain.visual_revision import RevisionPolicy, RevisionTarget
from shader_deep.imaging.visual_revision import verify_revision
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.revision_receipt import seal_receipt
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.optimization_workflow.blind_review import compare_disputes
from shader_deep.workflows.optimization_workflow.candidates import _finish_comparison, _review_findings
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
from shader_deep.workflows.optimization_workflow.stages import _Context
from shader_deep.workflows.optimization_workflow.storage import read_workflow
from shader_deep.workflows.review import ReviewOptions, freeze_workflow_review, run_workflow_review
from tests.unit_tests.fixtures._review_fixture import review_request
from tests.unit_tests.fixtures._review_model import ReviewModel, review_call
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.infrastructure.test_config import OPENROUTER
from tests.unit_tests.infrastructure.test_openrouter_transport import _response

if TYPE_CHECKING:
    import httpx2
    from langchain_core.messages import AIMessage
    from pydantic import JsonValue

    from shader_deep.infrastructure.storage.review_package import ReviewPackage

_FRAME = PixelRegion(left=0, top=0, right=12, bottom=8)
_ROI = PixelRegion(left=2, top=1, right=6, bottom=7)
_EXTRA = PixelRegion(left=7, top=2, right=10, bottom=4)
_HIDDEN_NOTE = "版本-GLSL-自检-12.34分"
_BLIND = "shader_deep.workflows.optimization_workflow.blind_review"


def _reply(identity: str = "Q1") -> AIMessage:
    item = {"id": identity, "choice": "甲", "location": "左下", "reason": "圆弧连续"}
    reply = review_call("BlindComparison", {"items": [item]})
    return reply.model_copy(update={"usage_metadata": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20}})


class BlindReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.reference = self.root / "reference.png"
        self.code = self.root / "shader.glsl"
        self.code.write_text(_HIDDEN_NOTE, encoding="utf-8")
        self.paths = (self.root / "first.png", self.root / "second.png")
        for path, color in zip((self.reference, *self.paths), ("red", "blue", "lime"), strict=True):
            metadata = PngInfo()
            metadata.add_text("Comment", _HIDDEN_NOTE)
            with Image.new("RGB", (12, 8), color) as image:
                image.save(path, pnginfo=metadata)
        task = review_request(required=("shape", "color"))
        checks = tuple(
            dim.model_copy(update={"source_refs": ("R1",), "member_ids": ("E3",)}) if dim.required_checks else dim for dim in task.dimensions
        )
        required = RequiredRegion(dimension="shape", check="符合参考表现", region=_ROI)
        coverage = ReviewCoverage(reference_window=_FRAME, rendered_window=_FRAME, required_regions=(required,))
        self.criteria = freeze_workflow_review(task.model_copy(update={"protocol": "visual_review_v2", "dimensions": checks, "coverage": coverage}))
        self.disputes = {self.criteria.checks[0].stable_key: _HIDDEN_NOTE}
        self.baseline, self.first = self._report(self.paths[0])
        self.candidate, self.second = self._report(self.paths[1])
        self.model = ReviewModel(responses=[_reply(), _reply(), _reply(), _reply()])
        self.context = _Context(
            save_fixture(
                WorkflowState(
                    schema_version="shader_workflow_v2",
                    runtime_protocol="round3/A/1",
                    directory=str(self.root),
                    request="复刻画面",
                    width=12,
                    height=8,
                    reference_sha256=hashlib.sha256(self.reference.read_bytes()).hexdigest(),
                    remaining_model_calls=4,
                    blind_review=True,
                    revision_mode="enforce",
                )
            ),
            self.model,
        )

    def _report(self, path: Path, *, sample: bool = False, missing: bool = False) -> tuple[WorkflowCandidate, ReviewPackage]:
        identity = f"{path.stem}-{_HIDDEN_NOTE}"
        answers = [{"check_id": row.check_id, "rationale": _HIDDEN_NOTE, "findings": []} for row in self.criteria.checks]
        if missing:
            answers[0]["findings"] = [
                {"region": "上方", "reference_observation": "有轮廓", "rendered_observation": "缺口", "severity": "major", "impact": "圆形不完整"}
            ]
        independent = ReviewModel(responses=[review_call("finish_review", {"answers": answers, "summary": _HIDDEN_NOTE, "limitations": []})])
        outcome = run_workflow_review(
            self.reference,
            path,
            self.criteria,
            source=ReviewSource(candidate_id=identity),
            options=ReviewOptions(output_dir=self.root / "reports", max_request_retries=0),
            resample_regions=(_EXTRA,) if sample else (),
            rendered_time=1.0,
            model=independent,
        )
        self.assertEqual(outcome.status, "completed", outcome.error)
        package = read_review_package(outcome.report_dir)
        candidate = WorkflowCandidate(
            id=identity,
            native_id=path.stem,
            task_id="task",
            planning_path="planning",
            observation_path="observation",
            scene_criteria_path="criteria",
            scene_criteria_sha256=self.criteria.criteria_sha256,
            sketch_id="S1",
            run_path="run",
            code_path="shader.glsl",
            preview_path=path.name,
            code_sha256=hashlib.sha256(self.code.read_bytes()).hexdigest(),
            preview_sha256=package.manifest.files["rendered.png"],
            scope="scene",
            criteria_sha256=self.criteria.criteria_sha256,
            review_sha256=package.content_sha256,
            review_path=str(package.directory.relative_to(self.root)),
            verdict=package.report.verdict,
            time=1.0,
        )
        return candidate, package

    def _compare(self) -> dict[str, JsonValue]:
        return compare_disputes(self.context, self.baseline, self.candidate, self.disputes, reports=(self.first, self.second))

    def test_anonymous_symmetric_payload_mapping_and_cached_replay_even_without_budget(self) -> None:
        self.context.update(remaining_model_calls=1)
        with patch(f"{_BLIND}.secrets.randbelow", return_value=0):
            decision = self._compare()
        self.assertEqual(decision["status"], "completed", decision)
        self.assertEqual(decision["items"][next(iter(self.disputes))]["choice"], "candidate")
        messages = self.model.requests[0]
        self.assertNotIn(_HIDDEN_NOTE, str(messages))
        content = messages[-1].content
        payload = json.loads(content[0]["text"])
        self.assertEqual(payload["checks"][0]["region"], _ROI.model_dump())
        actual = []
        for block in content:
            if block["type"] == "image_url":
                image_bytes = base64.b64decode(block["image_url"]["url"].split(",")[1])
                with Image.open(BytesIO(image_bytes)) as image:
                    self.assertNotIn("Comment", image.info)
                    actual.append((image.size, image.getpixel((0, 0))))
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
        self.assertEqual(actual, [(size, pixel) for size in [(12, 8), (4, 6)] for pixel in colors])
        saved = read_workflow(self.root)
        self.assertEqual((saved.remaining_model_calls, saved.request_attempts, saved.reported_output_tokens), (0, 1, 8))
        self.context = _Context(saved, self.model)
        self.assertEqual(self._compare(), decision)
        reversed_result = compare_disputes(self.context, self.candidate, self.baseline, self.disputes, reports=(self.second, self.first))
        self.assertEqual(reversed_result["key"], decision["key"])
        self.assertEqual(reversed_result["items"][next(iter(self.disputes))]["choice"], "baseline")
        self.assertEqual(len(self.model.requests), 1)

    def test_supplemented_evidence_new_member_and_new_model_do_not_reuse_result(self) -> None:
        original = self._compare()
        self.candidate, self.second = self._report(self.paths[1], sample=True)
        supplemented = self._compare()
        self.assertNotEqual(original["key"], supplemented["key"])
        payload = json.loads(self.model.requests[-1][-1].content[0]["text"])
        self.assertEqual([stats[0]["region"] for stats in payload["samples"].values()], [_EXTRA.model_dump()] * 3)
        self.assertEqual(len({tuple(stats[0]["mean_rgb"]) for stats in payload["samples"].values()}), 3)
        self.disputes = {self.criteria.checks[1].stable_key: _HIDDEN_NOTE}
        changed = self._compare()
        self.assertNotEqual(changed["key"], supplemented["key"])
        self.model.name = "another-configuration"
        self.assertNotEqual(self._compare()["key"], changed["key"])
        self.assertEqual((self.context.state.request_attempts, self.context.state.remaining_model_calls), (4, 0))

    def test_budget_and_switch_do_not_send_or_claim_a_key(self) -> None:
        initial = self.context.state
        for config in ({"blind_review": False}, {"revision_mode": "legacy"}, {"revision_mode": "observe"}):
            self.context = _Context(initial.model_copy(update=config), self.model)
            self.assertEqual(self._compare()["status"], "disabled")
        self.context = _Context(initial.model_copy(update={"remaining_output_tokens": 0}), self.model)
        self.assertEqual(self._compare()["status"], "unavailable")
        self.assertFalse((self.root / "blind_reviews").exists())
        self.assertEqual((self.context.state.remaining_model_calls, len(self.model.requests)), (4, 0))

    def test_process_interruption_leaves_pending_identity_and_token_reservation(self) -> None:
        with patch.object(ReviewModel, "_generate", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self._compare()
        saved = read_workflow(self.root)
        self.assertEqual((saved.remaining_model_calls, saved.request_attempts, saved.unconfirmed_requests), (3, 1, 1))
        self.context = _Context(saved, self.model)
        self.assertEqual(self._compare()["status"], "unresolved")
        self.assertFalse(self.model.requests)
        row = json.loads(next((self.root / "blind_reviews").glob("*/record.json")).read_bytes())
        self.assertTrue(row["operation_id"])
        self.assertEqual(set(row["order"]), {self.baseline.id, self.candidate.id})
        self.assertEqual(row["status"], "pending")

    def test_malformed_or_modified_answers_never_trigger_an_automatic_retry(self) -> None:
        self.model.responses[0] = _reply("Q999")
        self.assertEqual(self._compare()["status"], "unresolved")
        self.assertEqual(self._compare()["status"], "unresolved")
        self.assertEqual(len(self.model.requests), 1)
        self.disputes = {self.criteria.checks[1].stable_key: _HIDDEN_NOTE}
        valid = self._compare()
        path = self.root / "blind_reviews" / valid["key"] / "record.json"
        record = json.loads(path.read_bytes())
        record["answer"]["items"][0]["choice"] = "乙"
        path.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(self._compare()["status"], "unavailable")
        self.assertEqual(len(self.model.requests), 2)

    def test_real_sdk_payload_and_rejection_of_ambiguous_raw_arguments(self) -> None:
        requests = []
        args = json.dumps(_reply().tool_calls[0]["args"])
        responses = iter([args, '{"items": [],' + args[1:]])

        def respond(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            payload = json.loads(request.content)
            requests.append(payload)
            call = {"id": "blind", "type": "function", "function": {"name": "BlindComparison", "arguments": next(responses)}}
            return _response(request, {"role": "assistant", "content": "", "tool_calls": [call]}, streaming=payload["stream"])

        with patch.dict(os.environ, OPENROUTER, clear=True), patch("httpx2.Client.send", autospec=True, side_effect=respond):
            self.context = _Context(self.context.state)
            self.assertEqual(self._compare()["status"], "completed")
            self.disputes = {self.criteria.checks[1].stable_key: _HIDDEN_NOTE}
            self.assertEqual(self._compare()["status"], "unresolved")
            self.assertEqual(self._compare()["status"], "unresolved")
        self.assertEqual((len(requests), self.context.state.request_attempts), (2, 2))
        self.assertNotIn(_HIDDEN_NOTE, str(requests))
        self.assertTrue(requests[0]["tools"][0]["function"]["strict"])
        self.assertEqual(sum(block["type"] == "image_url" for block in requests[0]["messages"][-1]["content"]), 6)

    def test_wrong_frame_unbound_member_and_swapped_reports_do_not_spend_budget(self) -> None:
        original = self.candidate
        self.candidate = self.candidate.model_copy(update={"time": 2.0})
        self.assertEqual(self._compare()["status"], "unavailable")
        self.candidate = original
        self.first, self.second = self.second, self.first
        self.assertEqual(self._compare()["status"], "unavailable")
        self.first, self.second = self.second, self.first
        self.disputes = {"invented": "untrusted"}
        self.assertEqual(self._compare()["status"], "unavailable")
        self.assertEqual(self.context.state.remaining_model_calls, 4)
        self.assertFalse(self.model.requests)

    def test_completed_formal_pair_is_reconciled_only_after_symmetric_remeasurement(self) -> None:
        baseline, old = self._report(self.paths[0], missing=True)
        candidate, new = self._report(self.paths[1], sample=True)
        target = next(iter(self.disputes))
        policy = RevisionPolicy(
            baseline_id=baseline.id,
            native_id=baseline.native_id,
            editable=True,
            width=12,
            height=8,
            time=1.0,
            code_sha256=baseline.code_sha256,
            preview_sha256=baseline.preview_sha256,
            planning_sha256="a" * 64,
            observation_sha256="b" * 64,
            sketch_id="S1",
            targets=(RevisionTarget(key=target, reliable=True, regions=(_FRAME,), coverage="complete"),),
        )
        evidence = verify_revision(
            reference=self.reference.read_bytes(),
            baseline=self.paths[0].read_bytes(),
            parent=self.paths[0].read_bytes(),
            candidate=self.paths[1].read_bytes(),
            policy=policy,
            lock_images={},
        )
        directory = self.root / candidate.run_path
        directory.mkdir()
        receipt = {
            **evidence.model_dump(mode="json"),
            "candidate_id": candidate.native_id,
            "baseline_id": baseline.id,
            "preview_sha256": candidate.preview_sha256,
            "code_sha256": candidate.code_sha256,
            "render_record_sha256": candidate.render_record_sha256,
        }
        receipt, digest = seal_receipt(directory, {**receipt, "parent_id": baseline.id}, policy)
        candidate = candidate.model_copy(update={"selected_receipt_sha256": digest})
        write_snapshot(directory / "run.json", {"revision_evidence": {candidate.native_id: receipt}})
        self.context.update(
            candidates=(baseline, candidate),
            current_candidate=candidate,
            revision_status="reviewed",
            revision_policy=policy,
            revision_baseline_id=baseline.id,
            revision_candidate_id=candidate.id,
        )
        assessed = _review_findings(self.context, candidate, new)
        self.assertEqual(assessed.visual_decision["disputes"], [target])
        self.assertEqual(assessed.visual_decision["recommendation"], "abstain")
        self.assertFalse(self.model.requests)
        with patch(f"{_BLIND}.secrets.randbelow", return_value=0):
            result = _finish_comparison(self.context, assessed)
        self.assertEqual(result.visual_decision["recommendation"], "candidate", result.visual_decision)
        self.assertEqual(result.visual_decision["improved"], [target])
        self.assertEqual(len(self.model.requests), 1)
        self.assertEqual(read_review_package(old.directory).content_sha256, baseline.review_sha256)
        self.assertEqual(read_review_package(new.directory).content_sha256, candidate.review_sha256)
