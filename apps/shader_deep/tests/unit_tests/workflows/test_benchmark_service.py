"""在没有 Web 或模型的执行端核对研发评测业务和历史记录."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from shader_deep.domain.benchmark_batch import BenchmarkEvidence, CheckBenchmarkGrade, GradeBenchmark, StartBenchmark
from shader_deep.workflows.benchmark.materials import BenchmarkMaterials
from shader_deep.workflows.benchmark.service import BenchmarkService
from tests.unit_tests.infrastructure.test_benchmark_dataset import _build_temp_dataset

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from shader_deep.domain.benchmark_batch import BenchmarkBatch
    from shader_deep.workflows.benchmark.materials import BenchmarkWorkflowInput


class _Scheduler:
    def __init__(self) -> None:
        self.closed = False
        self.occupied = False
        self.states: dict[str, BenchmarkEvidence] = {}
        self.inputs: list[BenchmarkWorkflowInput] = []
        self.lock = threading.RLock()
        self.accepted = threading.Event()

    def transaction(self) -> AbstractContextManager[object]:
        return self.lock

    def busy(self) -> bool:
        return self.occupied

    def start(self, request: BenchmarkWorkflowInput) -> str:
        self.inputs.append(request)
        self.states.setdefault(request.request_id, BenchmarkEvidence("blocked", 3))
        self.accepted.set()
        return request.request_id

    def lookup(self, request_id: str) -> str | None:
        return request_id if request_id in self.states else None

    def evidence(self, identity: str) -> BenchmarkEvidence:
        return self.states.get(identity, BenchmarkEvidence("interrupted"))

    def stop(self, identity: str) -> None:
        self.states[identity] = BenchmarkEvidence("cancelled")


class BenchmarkServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        dataset = _build_temp_dataset(self.root)
        self.png = self.root / "media_root" / "media" / "c1.png"
        with Image.new("RGB", (2, 3), "navy") as image:
            image.save(self.png)
        assets = dataset / "assets.json"
        contents = json.loads(assets.read_bytes())
        contents["assets"][0].update(sha256=hashlib.sha256(self.png.read_bytes()).hexdigest(), width=2, height=3)
        assets.write_text(json.dumps(contents), encoding="utf-8")
        self.materials = BenchmarkMaterials(dataset)
        self.scheduler = _Scheduler()
        self.request = StartBenchmark(request_id=uuid4(), task_ids=["T-C1-01"])

    def _service(self) -> BenchmarkService:
        service = BenchmarkService(self.root, self.materials, self.scheduler)
        self.addCleanup(service.close)
        return service

    def _legacy_batch(self, job_id: str, *, grade: str, fingerprint: str | None = None) -> str:
        batch_id = str(uuid4())
        directory = self.root / "bench-batches"
        directory.mkdir(exist_ok=True)
        payload = {
            "id": batch_id,
            "dataset_id": "temp_bench",
            "version": "0.1.0",
            "fingerprint": fingerprint or self.materials.fingerprint,
            "created_at": "2026-12-01T00:00:00Z",
            "items": [
                {
                    "task_id": "T-C1-01",
                    "job_id": job_id,
                    "status": "submitted",
                    "grade": grade,
                    "note": "历史评分",
                    "graded_status": "blocked",
                    "graded_revision": 3,
                }
            ],
        }
        (directory / f"{batch_id}.json").write_text(json.dumps(payload), encoding="utf-8")
        self.scheduler.states[job_id] = BenchmarkEvidence("blocked", 3)
        return batch_id

    def test_restores_historical_grades_and_counts_only_current_evidence(self) -> None:
        baseline = self._legacy_batch("old-fail", grade="fail")
        current = self._legacy_batch("old-pass", grade="pass")
        mismatched = self._legacy_batch("other-version", grade="pass", fingerprint="different")
        service = self._service()
        expected = {"passed": 1, "graded": 1, "stale": 0, "ungraded": 0, "total": 1}
        rows = {b["id"]: b for b in service.batches()}
        self.assertEqual(rows[current]["report"], {"stats": expected, "matrix": {"C1:S1": expected}})
        self.assertEqual(rows[current]["items"][0]["grade_version"], 0)
        self.assertEqual(service.compare(current, baseline), {"total": 1, "improved": 1, "regressed": 0})
        with self.assertRaisesRegex(ValueError, "同一题库"):
            service.compare(current, mismatched)

        self.scheduler.states["old-pass"] = BenchmarkEvidence("blocked", 4)
        rows = {b["id"]: b for b in service.batches()}
        expected = {"passed": 0, "graded": 0, "stale": 1, "ungraded": 0, "total": 1}
        self.assertEqual(rows[current]["report"], {"stats": expected, "matrix": {"C1:S1": expected}})
        self.assertEqual(rows[current]["items"][0]["grade_state"], "stale")
        self.assertEqual(rows[current]["items"][0]["note"], "")
        self.assertEqual(service.compare(current, baseline), {"total": 0, "improved": 0, "regressed": 0})

    def test_concurrent_scores_commit_once_and_retry_the_same_decision(self) -> None:
        batch_id = self._legacy_batch("current", grade="fail")
        service = self._service()
        barrier = threading.Barrier(2)
        request = GradeBenchmark(
            task_id="T-C1-01", verdict="pass", note="核对渲染", expected_status="blocked", expected_revision=3, expected_grade_version=0
        )

        def score(note: str) -> tuple[str, dict[str, object] | None]:
            barrier.wait(timeout=5)
            try:
                return note, service.grade(batch_id, request.model_copy(update={"note": note}))
            except ValueError as exc:
                self.assertIn("另一窗口", str(exc))
                return note, None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(score, ("看边界", "看色差"), timeout=5))
        [(winning_note, winner)] = [(note, result) for note, result in results if result is not None]
        self.assertEqual(winner["items"][0]["grade_version"], 1)
        replay = service.grade(batch_id, request.model_copy(update={"note": winning_note}))
        self.assertEqual(replay, winner)
        self.scheduler.states["current"] = BenchmarkEvidence("completed", 3)
        with self.assertRaisesRegex(ValueError, "状态已改变"):
            service.grade(batch_id, request.model_copy(update={"note": winning_note}))

    def test_service_resumes_queued_request_and_recovers_failed_queue_write(self) -> None:
        self.scheduler.occupied = True
        service = self._service()
        view = service.start(self.request)
        self.assertEqual(view["items"][0]["status"], "queued")
        service.close()
        self.assertEqual(self.scheduler.inputs, [])

        recovered = self._service()
        saved = threading.Event()
        real_save = recovered.store.save
        failed = False

        def intermittent_save(batch: BenchmarkBatch) -> None:
            nonlocal failed
            if not failed:
                failed = True
                msg = "模拟批次写盘中断"
                raise OSError(msg)
            real_save(batch)
            saved.set()

        with (
            patch.object(recovered.store, "save", side_effect=intermittent_save),
            self.assertLogs("shader_deep.workflows.benchmark.service", "ERROR"),
        ):
            self.scheduler.occupied = False
            self.assertTrue(saved.wait(5))
        [first] = self.scheduler.inputs
        self.assertEqual(first.reference_png, self.png.read_bytes())
        self.assertEqual(first.prompt, "复现柔和渐变背景")
        [batch] = recovered.batches()
        self.assertEqual(batch["id"], view["id"])
        self.assertEqual(batch["items"][0]["status"], "blocked")
        self.assertEqual(batch["items"][0]["grade_state"], "ungraded")
        self.assertEqual(batch["report"]["stats"]["ungraded"], 1)

    def test_missing_material_closes_grading_but_keeps_historical_result(self) -> None:
        batch_id = self._legacy_batch("closed", grade="pass")
        service = self._service()
        self.png.unlink()
        [batch] = service.batches()
        self.assertFalse(batch["items"][0]["can_grade"])
        self.assertEqual(batch["items"][0]["grade"], "pass")
        decision = GradeBenchmark(task_id="T-C1-01", verdict="fail", note="检查失效")
        with self.assertRaisesRegex(ValueError, "评分标准已变化"):
            service.grade(batch_id, decision)

    def test_detached_job_stays_pending_and_is_finalized_after_restart(self) -> None:
        service = self._service()
        batch = service.start(self.request)
        self.assertTrue(self.scheduler.accepted.wait(5))
        [dispatch] = self.scheduler.inputs
        with self.scheduler.lock:
            self.scheduler.states[dispatch.request_id] = BenchmarkEvidence("settling")
        stopped = service.stop(batch["id"])
        self.assertTrue(stopped["items"][0]["cancel_pending"])
        self.assertEqual(stopped["items"][0]["status"], "settling")
        service.close()

        self.scheduler.states[dispatch.request_id] = BenchmarkEvidence("interrupted")
        completed = threading.Event()
        original_save = service.store.save

        def persist(_store: object, record: BenchmarkBatch) -> None:
            original_save(record)
            completed.set()

        with patch.object(type(service.store), "save", autospec=True, side_effect=persist):
            recovered = self._service()
            self.assertTrue(completed.wait(5))
        [result] = recovered.batches()
        item = result["items"][0]
        self.assertEqual((item["job_id"], item["status"], item["cancel_pending"]), (dispatch.request_id, "cancelled", False))
        self.assertEqual(len(self.scheduler.inputs), 1)

    def _animated_media(self) -> tuple[Path, Path]:
        raw = self.png.with_suffix(".gif")
        with Image.new("RGB", (2, 3), "navy") as image:
            image.save(raw)
        frame = self.png.with_name("frame.png")
        frame.write_bytes(self.png.read_bytes())
        assets = self.materials.directory / "assets.json"
        contents = json.loads(assets.read_bytes())
        contents["assets"][0].update(
            media_type="gif",
            path="media/c1.gif",
            preview_path="media/c1.png",
            sha256=hashlib.sha256(raw.read_bytes()).hexdigest(),
            keyframes=[{"path": "media/frame.png", "time_seconds": 0.0, "frame_index": 0}],
        )
        assets.write_text(json.dumps(contents), encoding="utf-8")
        return self.png, frame

    def test_queued_animation_never_dispatches_replaced_primary_bytes(self) -> None:
        primary, _ = self._animated_media()
        self.scheduler.occupied = True
        service = self._service()
        batch = service.start(self.request)
        with Image.new("RGB", (2, 3), "white") as image:
            image.save(primary)
        with self.assertRaisesRegex(ValueError, "素材已改变"):
            service.reference(batch["id"], "T-C1-01")

        failed = threading.Event()
        save = service.store.save

        def wait_for_decline(record: BenchmarkBatch) -> None:
            save(record)
            if record.items[0].status == "error":
                failed.set()

        with patch.object(service.store, "save", side_effect=wait_for_decline):
            self.scheduler.occupied = False
            self.assertTrue(failed.wait(5))
        self.assertEqual(self.scheduler.inputs, [])
        self.assertIn("素材已改变", service.batches()[0]["items"][0]["error"])

    def test_animation_grading_and_comparison_bind_keyframe_bytes(self) -> None:
        primary, frame = self._animated_media()
        legacy = self._legacy_batch("legacy", grade="pass")
        service = self._service()
        first = service.start(self.request)
        self.assertTrue(self.scheduler.accepted.wait(5))
        fail = GradeBenchmark(task_id="T-C1-01", verdict="fail", note="逐帧核查")
        review = CheckBenchmarkGrade(task_id="T-C1-01", expected_revision=3, expected_status="blocked", expected_grade_version=0)
        self.assertEqual(self.scheduler.inputs[0].reference_png, primary.read_bytes())
        self.assertEqual(service.reference(first["id"], "T-C1-01", 0), frame.read_bytes())
        service.check_grade(first["id"], review)
        service.grade(first["id"], fail)
        with self.assertRaisesRegex(ValueError, "另一窗口"):
            service.check_grade(first["id"], review)
        review.expected_grade_version = 1
        with self.assertRaisesRegex(ValueError, "状态已改变"):
            service.check_grade(first["id"], review.model_copy(update={"expected_revision": 2}))

        with Image.new("RGB", (2, 3), "white") as image:
            image.save(frame)
        with self.assertRaisesRegex(ValueError, "素材已改变"):
            service.check_grade(first["id"], review)
        with self.assertRaisesRegex(ValueError, "素材已改变"):
            service.reference(first["id"], "T-C1-01", 0)
        with self.assertRaisesRegex(ValueError, "素材已改变"):
            service.grade(first["id"], fail)

        self.scheduler.accepted.clear()
        second = service.start(StartBenchmark(request_id=uuid4(), task_ids=["T-C1-01"]))
        self.assertTrue(self.scheduler.accepted.wait(5))
        service.grade(second["id"], fail.model_copy(update={"verdict": "pass"}))
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(service.compare(second["id"], first["id"]), {"total": 0, "improved": 0, "regressed": 0, "different_media": ["T-C1-01"]})
        with self.assertRaisesRegex(ValueError, "旧批次未绑定"):
            service.compare(second["id"], legacy)
        saved = json.loads((service.store.directory / f"{first['id']}.json").read_bytes())
        self.assertEqual(saved["items"][0]["media"]["reference"], hashlib.sha256(primary.read_bytes()).hexdigest())
        self.assertNotIn("media", json.loads((service.store.directory / f"{legacy}.json").read_bytes())["items"][0])
