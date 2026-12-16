from __future__ import annotations

import hashlib
import json
import signal
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch
from uuid import uuid4

from PIL import Image

from shader_deep.web.bench import Bench
from shader_deep.web.jobs import ArchivedProcess, Job, Jobs, Submission
from shader_deep.web.server import Handler
from shader_deep.workflows.optimization_workflow import WorkflowState
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture
from tests.unit_tests.infrastructure.test_benchmark_dataset import _build_temp_dataset

if TYPE_CHECKING:
    from shader_deep.domain.benchmark_batch import BenchmarkBatch


class WebBenchTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dataset = _build_temp_dataset(self.root)
        png = self.root / "media_root" / "media" / "c1.png"
        with Image.new("RGB", (2, 3), "navy") as image:
            image.save(png)
        assets = self.dataset / "assets.json"
        data = json.loads(assets.read_bytes())
        data["assets"][0].update(sha256=hashlib.sha256(png.read_bytes()).hexdigest(), width=2, height=3)
        assets.write_text(json.dumps(data))
        tasks = self.dataset / "tasks" / "c1.json"
        task = json.loads(tasks.read_bytes())["tasks"][0]
        tasks.write_text(json.dumps({"tasks": [task, *({**task, "id": f"T-0{i}"} for i in range(2, 5))]}))
        self.jobs = Jobs(self.root / "runs")
        self.addCleanup(self.jobs.close)
        self.bench = Bench(self.jobs, self.dataset)
        self.addCleanup(self.bench.close)
        self.request = {"request_id": str(uuid4()), "task_ids": ["T-C1-01"]}
        self.submitted = threading.Event()

    def launch(self, root: Path, _command: list[str]) -> ArchivedProcess:
        workflow = root / "output" / "run-test"
        workflow.mkdir(parents=True)
        (workflow / "workflow.json").write_text(json.dumps({"phase": "blocked", "revision": 3}))
        self.submitted.set()
        return ArchivedProcess(0)

    def test_batch_starts_real_jobs_from_safe_input_and_restores_grade(self) -> None:
        with patch("shader_deep.web.jobs._launch", side_effect=self.launch):
            queued = self.bench.start(json.dumps(self.request).encode())
            self.assertEqual(queued["items"][0]["status"], "queued")
            self.assertNotIn("max_model_calls", queued)
            self.assertNotIn("max_output_tokens", queued)
            self.assertTrue(self.submitted.wait(5))
            view = self.bench.batches()[0]
            item = view["items"][0]
            job = self.jobs.items[item["job_id"]]
            self.assertEqual((job.request.mode, item["status"], item["grade"]), ("workflow", "blocked", None))
            self.assertEqual((job.request.max_model_calls, job.request.max_output_tokens), (None, None))
            self.assertEqual((job.root / "reference.png").read_bytes(), self.bench.reference("T-C1-01"))
            self.assertEqual(job.request.prompt, "复现柔和渐变背景")
            self.assertEqual(self.bench.start(json.dumps(self.request).encode())["id"], view["id"])
        grade = {"task_id": "T-C1-01", "verdict": "fail", "note": "样本没有产生渲染证据", "expected_revision": 3}
        updated = self.bench.grade(view["id"], json.dumps(grade).encode())
        self.assertEqual(updated["items"][0]["grade"], "fail")
        stale = {**grade, "verdict": "pass", "expected_grade_version": 0}
        with self.assertRaisesRegex(ValueError, "另一窗口"):
            self.bench.grade(view["id"], json.dumps(stale).encode())
        self.bench.close()
        self.jobs.close()
        recovered = Jobs(self.root / "runs")
        self.addCleanup(recovered.close)
        reopened = Bench(recovered, self.dataset)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.batches()[0]["items"], updated["items"])
        state = recovered.items[item["job_id"]].workflow_directory() / "workflow.json"
        state.write_text(json.dumps({"phase": "completed", "revision": 5}))
        self.assertIsNone(reopened.batches()[0]["items"][0]["grade"])
        with self.assertRaisesRegex(ValueError, "状态已改变"):
            reopened.grade(view["id"], json.dumps(grade).encode())

    def test_seven_budgeted_jobs_keep_saved_limits_on_restart_and_retry(self) -> None:
        task_file = self.dataset / "tasks" / "c1.json"
        task = json.loads(task_file.read_bytes())["tasks"][0]
        ids = [task["id"], *(f"T-0{i}" for i in range(2, 8))]
        task_file.write_text(json.dumps({"tasks": [{**task, "id": task_id} for task_id in ids]}), encoding="utf-8")
        busy = Mock()
        busy.poll.return_value = None
        self.jobs.items["busy"] = Job("busy", self.root, Submission(mode="generate", prompt="生成"), busy)
        request = {**self.request, "task_ids": ids, "max_model_calls": 40, "max_output_tokens": 100_000}
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(bench=self.bench)
        handler.path = "/api/bench/batches"
        with patch.object(handler, "_json") as send:
            handler._post(json.dumps(request).encode())
        status, batch = send.call_args.args
        self.assertEqual(status, 201)
        self.assertEqual((batch["max_model_calls"], batch["max_output_tokens"]), (40, 100_000))
        stored = json.loads((self.bench.directory / f"{batch['id']}.json").read_bytes())
        self.assertEqual((stored["max_model_calls"], stored["max_output_tokens"]), (40, 100_000))
        self.bench.close()
        busy.poll.return_value = 0
        self.jobs.close()

        self._assert_resumed_budgeted_jobs(request, len(ids))

    def _assert_resumed_budgeted_jobs(self, request: dict[str, object], task_count: int) -> None:
        completed = threading.Event()
        commands: list[list[str]] = []
        jobs = Jobs(self.root / "runs")
        self.addCleanup(jobs.close)

        def launch(root: Path, command: list[str]) -> ArchivedProcess:
            result = self.launch(root, command)
            commands.append(command)
            if len(commands) == task_count:
                completed.set()
            return result

        with patch("shader_deep.web.jobs._launch", side_effect=launch):
            reopened = Bench(jobs, self.dataset)
            self.addCleanup(reopened.close)
            replay = reopened.start(json.dumps(request).encode())
            self.assertEqual(replay["id"], request["request_id"])
            for key, value in (("max_model_calls", 41), ("max_output_tokens", None)):
                with self.assertRaisesRegex(ValueError, "其他评测预算"):
                    reopened.start(json.dumps({**request, key: value}).encode())
            self.assertTrue(completed.wait(15))
            batch = reopened.start(json.dumps(request).encode())
        self.assertEqual(len(jobs.items), task_count)
        self.assertEqual([item["status"] for item in batch["items"]], ["blocked"] * task_count)
        for job, command in zip(jobs.items.values(), commands, strict=True):
            self.assertEqual((job.request.max_model_calls, job.request.max_output_tokens), (40, 100_000))
            self.assertIn("shader_deep.cli.workflow", command)
            self.assertIn("--max-model-calls=40", command)
            self.assertIn("--max-output-tokens=100000", command)

    def test_invalid_budget_cannot_create_a_batch(self) -> None:
        for key, value in (("max_model_calls", 0), ("max_model_calls", True), ("max_output_tokens", -1), ("max_output_tokens", 1.5)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.bench.start(json.dumps({**self.request, key: value}).encode())
        self.assertEqual(self.bench.batches(), [])

    def test_rejects_unknown_or_duplicate_case_before_creating_queue(self) -> None:
        with self.assertRaisesRegex(KeyError, "not found"):
            self.bench.start(json.dumps({**self.request, "task_ids": ["missing"]}).encode())
        with self.assertRaisesRegex(ValueError, "重复"):
            self.bench.start(json.dumps({**self.request, "task_ids": ["T-02", "T-02"]}).encode())
        self.assertEqual(self.bench.batches(), [])

    def test_stop_persists_queue_pause_without_launching_remaining_cases(self) -> None:
        with patch("shader_deep.web.jobs._launch", side_effect=self.launch) as launch:
            # 普通网页任务占用运行槽期间, 评测批次应当可以创建并取消.
            busy = Mock()
            busy.poll.return_value = None
            self.jobs.items["existing"] = Job("existing", self.root, Submission(mode="generate", prompt="生成"), busy)
            batch = self.bench.start(json.dumps({**self.request, "task_ids": ["T-C1-01", "T-02"]}).encode())
            stopped = self.bench.stop(batch["id"])
            busy.poll.return_value = 0
            self.assertTrue(stopped["stopped"])
            self.assertEqual([item["status"] for item in stopped["items"]], ["cancelled", "cancelled"])
            self.bench.close()
            launch.assert_not_called()

    def test_stop_finds_running_job_after_batch_dispatch_receipt_fails_to_save(self) -> None:
        interrupted = threading.Event()
        store = self.bench._service.store
        original_save = store.save
        process = Mock(pid=1234)
        process.poll.return_value = None

        def save(batch: BenchmarkBatch) -> None:
            if batch.items[0].status == "submitted" and not batch.stopped:
                interrupted.set()
                msg = "派发回执写盘失败"
                raise OSError(msg)
            original_save(batch)

        def terminate(_pid: int, _signal: int) -> None:
            process.poll.return_value = -int(signal.SIGTERM)

        with (
            patch.object(store, "save", side_effect=save),
            patch("shader_deep.web.jobs._launch", return_value=process) as launch,
            patch("shader_deep.web.jobs.os.killpg", side_effect=terminate) as kill,
            self.assertLogs("shader_deep.workflows.benchmark.service", "ERROR"),
        ):
            queued = self.bench.start(json.dumps(self.request).encode())
            self.assertTrue(interrupted.wait(5))
            before = self.bench.batches()[0]["items"][0]
            self.assertEqual((before["status"], before["job_id"]), ("queued", None))
            [identity] = self.jobs.items
            stopped = self.bench.stop(queued["id"])
            stored = json.loads((store.directory / f"{queued['id']}.json").read_bytes())
            self.assertEqual((stopped["items"][0]["status"], stored["items"][0]["job_id"]), ("cancelled", identity))
            self.assertTrue(self.jobs.items[identity].cancelled)
            launch.assert_called_once()
            kill.assert_called_once_with(process.pid, signal.SIGTERM)

    def test_queue_leaves_room_for_review_then_starts_next_task_after_gate(self) -> None:
        ids = ["T-C1-01", "T-02", "T-03", "T-04"]
        ready, fourth = threading.Event(), threading.Event()
        roots: list[Path] = []

        def pause_at_gate(root: Path, _args: list[str]) -> ArchivedProcess:
            state = root / "output" / "run-test" / "workflow.json"
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps({"phase": "gate_a", "revision": 1}))
            roots.append(state)
            if len(roots) == len(ids) - 1:
                ready.set()
            if len(roots) == len(ids):
                fourth.set()
            return ArchivedProcess(0)

        with patch("shader_deep.web.jobs._launch", side_effect=pause_at_gate):
            self.bench.start(json.dumps({**self.request, "task_ids": ids}).encode())
            self.assertTrue(ready.wait(6))
            self.assertFalse(fourth.wait(1.15))
            self.assertEqual([i["status"] for i in self.bench.batches()[0]["items"]], ["gate_a", "gate_a", "gate_a", "queued"])
            with self.jobs.lock:
                roots[0].write_text(json.dumps({"phase": "completed", "revision": 4}))
            self.assertTrue(fourth.wait(4))
            self.assertEqual([i["status"] for i in self.bench.batches()[0]["items"]], ["completed", "gate_a", "gate_a", "gate_a"])

    def test_changed_rubric_rejects_grading_current_run(self) -> None:
        with patch("shader_deep.web.jobs._launch", side_effect=self.launch):
            batch = self.bench.start(json.dumps(self.request).encode())
            self.assertTrue(self.submitted.wait(5))
            self.assertTrue(self.bench.batches()[0]["items"][0]["can_grade"])
        task_file = self.dataset / "tasks" / "c1.json"
        tasks = json.loads(task_file.read_bytes())
        tasks["tasks"][0]["acceptance"]["focus"] = "改变了评分标准"
        task_file.write_text(json.dumps(tasks))
        self.assertFalse(self.bench.batches()[0]["items"][0]["can_grade"])
        grade = {"task_id": "T-C1-01", "verdict": "pass", "note": "与原版本的要求比对"}
        with self.assertRaisesRegex(ValueError, "评分标准已变化"):
            self.bench.grade(batch["id"], json.dumps(grade).encode())

    def test_batch_reports_expose_live_comparison_via_get_route(self) -> None:
        outcomes = []
        with patch("shader_deep.web.jobs._launch", side_effect=self.launch):
            for verdict in ("fail", "pass"):
                self.submitted.clear()
                request = {**self.request, "request_id": str(uuid4())}
                batch = self.bench.start(json.dumps(request).encode())
                self.assertTrue(self.submitted.wait(5))
                grade = {"task_id": "T-C1-01", "verdict": verdict, "note": "核对当前受阻记录"}
                outcomes.append(self.bench.grade(batch["id"], json.dumps(grade).encode()))
        previous, current = outcomes
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(bench=self.bench)
        with patch.object(handler, "_json") as send:
            handler._bench_get(["batches", current["id"], "compare", previous["id"]])
        send.assert_called_once_with(200, {"total": 1, "improved": 1, "regressed": 0})
        with patch.object(handler, "_send") as send_media:
            handler._bench_get(["batches", current["id"], "reference", "T-C1-01"])
        send_media.assert_called_once_with(200, self.bench.reference("T-C1-01"), "image/png")
        handler.path = f"/api/bench/batches/{current['id']}/grade/check"
        payload = {"task_id": "T-C1-01", "expected_revision": 3, "expected_status": "blocked", "expected_grade_version": 1}
        with patch.object(handler, "_json") as send_check:
            handler._post(json.dumps(payload).encode())
        send_check.assert_called_once_with(200, {"ok": True})
        self.assertEqual(current["report"]["matrix"]["C1:S1"], {"passed": 1, "graded": 1, "stale": 0, "ungraded": 0, "total": 1})

    def test_gallery_and_media_validate_only_known_reference_bytes(self) -> None:
        catalog = self.bench.catalog()
        task = catalog["tasks"][0]
        self.assertNotIn("oracle", json.dumps(task))
        self.assertNotIn("acceptance", task["input"])
        self.assertNotIn(str(self.root), json.dumps(catalog))
        self.assertEqual(task["acceptance"]["must_have_checks"], ["主色匹配"])
        with self.assertRaisesRegex(ValueError, "关键帧"):
            self.bench.reference("T-C1-01", -1)
        with self.assertRaisesRegex(ValueError, "变参"):
            self.bench.probe("T-C1-01", 0)
        png = self.root / "media_root" / "media" / "c1.png"
        png.write_bytes(png.read_bytes() + b"modified")
        with self.assertRaisesRegex(ValueError, "摘要"):
            self.bench.reference("T-C1-01")

    def test_batch_displays_the_same_gate_b_status_as_the_workbench(self) -> None:
        with patch("shader_deep.web.jobs._launch", side_effect=self.launch):
            self.bench.start(json.dumps(self.request).encode())
            self.assertTrue(self.submitted.wait(5))
            row = self.bench.batches()[0]["items"][0]
        job = self.jobs.items[row["job_id"]]
        directory = job.workflow_directory()
        snapshot = directory / "workflow.json"
        state = WorkflowState(
            directory=str(directory),
            phase="gate_b",
            reference_sha256="a" * 64,
            request="复现渐变",
            width=2,
            height=3,
            remaining_model_calls=4,
            revision=4,
        )
        cases = (("no_candidate", None), ("read_only", '{"phase":"gate_b","revision":5}'))
        for expected, payload in cases:
            with self.subTest(expected=expected):
                if payload is None:
                    save_fixture(state)
                else:
                    snapshot.write_text(payload, encoding="utf-8")
                workbench = job.snapshot()["workflow"]
                row = self.bench.batches()[0]["items"][0]
                self.assertEqual((row["status"], row["gate_b_status"]), ("gate_b", expected))
                self.assertEqual(workbench["gate_b_status"], row["gate_b_status"])
