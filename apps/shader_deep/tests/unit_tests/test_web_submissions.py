"""真实任务交接、包导入、重复提交与服务重启的行为检查."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from shader_deep.cli.generation import parse_args
from shader_deep.cli.planning import _parser as planning_parser
from shader_deep.cli.review import _parser as review_parser
from shader_deep.cli.workflow import _arguments as workflow_args
from shader_deep.infrastructure.storage.observation_package import ObservationManifest, ObservationReference, write_observation_package
from shader_deep.infrastructure.storage.planning_inputs import capture_planning_source
from shader_deep.infrastructure.storage.planning_package import write_planning_package
from shader_deep.web.jobs import ArchivedProcess, Jobs, Submission, _command
from tests.unit_tests.domain.test_scene_planning import planning_observations, planning_submission
from tests.unit_tests.fixtures._review_fixture import review_request
from tests.unit_tests.test_web import png_bytes


class WebSubmissionTests(TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = Jobs(self.root / "web")
        self.addCleanup(self.jobs.close)
        self.png = png_bytes()
        self.image = base64.b64encode(self.png).decode()

    def observations(self) -> Path:
        manifest = ObservationManifest(reference=ObservationReference(sha256=hashlib.sha256(self.png).hexdigest()), status="completed")
        return write_observation_package(self.root / "obs", planning_observations(), manifest, self.png)

    @staticmethod
    def upload(report: Path) -> Submission:
        files = {p.relative_to(report).as_posix(): base64.b64encode(p.read_bytes()).decode() for p in report.rglob("*") if p.is_file()}
        return Submission(mode="import", prompt="CLI 正式报告", package_files=files)

    def test_import_observations_feeds_planner_and_invalid_upload_is_not_registered(self) -> None:
        submit = self.upload(self.observations())
        with self.assertRaises(ValueError):
            self.jobs.start(submit.model_copy(update={"package_files": {**submit.package_files, "../escape": ""}}))
        self.assertFalse(self.jobs.items)
        source = self.jobs.start(submit)
        descriptor = source.snapshot()["packages"][0]
        self.assertEqual(descriptor["protocol"], "scene_observations_v1")
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            self.jobs.start(Submission(mode="plan", source=source.identity, source_package=descriptor["path"], prompt="--help"))
            args = planning_parser().parse_args(launch.call_args.args[1][4:])
            self.assertEqual(args.observation, source.report())
            self.assertEqual(args.request, "--help")
            with self.assertRaisesRegex(ValueError, "上游"):
                self.jobs.start(Submission(mode="planned", source=source.identity, sketch="S1", prompt="错将观察当规划"))
            self.assertFalse(hasattr(args, "width"))
            with self.assertRaisesRegex(ValueError, "上游"):
                self.jobs.start(Submission(mode="plan", source=source.identity, source_package="other", prompt="规划"))
            self.assertEqual(launch.call_count, 1)

    def test_imported_planning_package_generates_with_pinned_reference_and_inherited_dimensions(self) -> None:
        source = capture_planning_source(self.observations(), self.root / "src", "固定请求")
        submit = self.upload(write_planning_package(self.root / "plan", source, planning_submission()))
        job = self.jobs.start(submit)
        package = job.snapshot()["packages"][0]
        request = Submission(mode="planned", source=job.identity, sketch=package["sketches"][0]["id"], prompt="生成", alternative=0)
        self.assertEqual(package["prompt"], "固定请求")
        self.assertEqual((job.root / "reference.png").read_bytes(), self.png)
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            run = self.jobs.start(request)
            with patch("sys.argv", launch.call_args.args[1][3:]):
                args = parse_args()
            self.assertEqual(args.planning_report, job.report())
            self.assertEqual(args.alternative, 0)
            self.assertIsNone(args.width)
            self.assertIsNone(args.time)
            with self.assertRaisesRegex(ValueError, "上游"):
                self.jobs.start(Submission(mode="plan", source=job.identity, prompt="错将规划当观察"))
            self.assertEqual(run.request.prompt, "固定请求")
            self.assertEqual(run.request.source_package, package["path"])
            self.assertEqual((run.root / "reference.png").read_bytes(), self.png)
            with self.assertRaises(ValueError):
                self.jobs.start(request.model_copy(update={"sketch": "S999"}))
            self.assertEqual(launch.call_count, 1)

    def test_drawer_visual_memory_settings_are_accepted_by_workflow_cli(self) -> None:
        for enabled in (False, True):
            command = _command(Submission(mode="workflow", prompt="工作流", visual_memory=enabled), self.root, None)
            with self.subTest(enabled=enabled), patch("sys.argv", command[3:]):
                args = workflow_args()
                self.assertEqual(args.no_visual_memory, not enabled)

    def test_review_uses_the_two_uploaded_images_and_validated_task(self) -> None:
        task = review_request()
        request = Submission(mode="review", prompt="复核", image=self.image, rendered=self.image, review_task=task.model_dump(mode="json"))
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            job = self.jobs.start(request)
            args = review_parser().parse_args(launch.call_args.args[1][4:])
            self.assertEqual(args.reference.read_bytes(), self.png)
            self.assertEqual(args.rendered.read_bytes(), self.png)
            self.assertEqual(json.loads(args.task.read_bytes())["target"], task.target)
            self.assertFalse(job.request.rendered)
            with self.assertRaises(ValueError):
                self.jobs.start(request.model_copy(update={"review_task": {}}))
            self.assertEqual(launch.call_count, 1)

    def test_verified_canvas_directory_imports_once_and_keeps_file_content(self) -> None:
        directory = self.observations()
        first = self.jobs.import_directory(directory, name="画布观察", client_request_id="canvas/node/report")
        second = self.jobs.import_directory(directory, name="画布观察", client_request_id="canvas/node/report")
        self.assertEqual(first.identity, second.identity)
        self.assertEqual((first.root / "reference.png").read_bytes(), self.png)
        self.assertEqual(first.snapshot()["packages"][0]["protocol"], "scene_observations_v1")

    def test_duplicate_submit_after_restart_returns_existing_job_and_conflicting_input_fails(self) -> None:
        request = Submission(mode="analyze", prompt="观察", image=self.image, client_request_id="submit-1")
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(1)) as launch:
            job = self.jobs.start(request)
            self.jobs.close()
            restored = Jobs(self.jobs.root)
            self.addCleanup(restored.close)
            self.assertEqual(restored.start(request).identity, job.identity)
            with self.assertRaisesRegex(ValueError, "绑定"):
                restored.start(request.model_copy(update={"prompt": "新要求"}))
            self.assertEqual(launch.call_count, 1)

    def test_proven_prelaunch_failure_retries_same_request_after_restart(self) -> None:
        request = Submission(mode="generate", image=self.image, prompt="重试", client_request_id="same")
        with patch("shader_deep.web.jobs.subprocess.Popen", side_effect=OSError("exec failed")), self.assertRaises(OSError):
            self.jobs.start(request)
        self.assertFalse(self.jobs.items)
        self.jobs.close()
        restored = Jobs(self.jobs.root)
        self.addCleanup(restored.close)
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            completed = restored.start(request)
            self.assertEqual(restored.start(request).identity, completed.identity)
            self.assertEqual(launch.call_count, 1)

    def test_sender_crash_between_spawn_and_ack_reuses_claim_and_blocks_other_model_jobs(self) -> None:
        request = Submission(mode="generate", prompt="提交边界", image=self.image, client_request_id="known")
        release = self.root / "release"
        self.addCleanup(release.touch)
        worker = """
import pathlib,sys,time
for _ in range(500):
    if pathlib.Path(sys.argv[1]).exists():
        break
    time.sleep(.02)
"""
        sender = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from shader_deep.web.jobs import Jobs, Submission, _launch
jobs = Jobs(Path(sys.argv[1]))
def crash_after_launch(root, _command):
    child = _launch(root, [sys.executable, "-c", sys.argv[3], sys.argv[4]])
    os._exit(17 if child.pid else 18)
with patch("shader_deep.web.jobs._launch", side_effect=crash_after_launch):
    jobs.start(Submission.model_validate_json(sys.argv[2]))
"""
        # 服务进程退出时尚未收到 Popen 回执. 真实子进程持描述符, 不依赖本进程模拟的 PID.
        owner = subprocess.run(  # noqa: S603  # 固定测试脚本与临时目录, 不执行用户输入.
            [sys.executable, "-c", sender, str(self.jobs.root), request.model_dump_json(exclude_unset=True), worker, str(release)],
            check=False,
            timeout=12,
            capture_output=True,
        )
        self.assertEqual(owner.returncode, 17, owner.stderr.decode())
        restored = Jobs(self.jobs.root)
        self.addCleanup(restored.close)
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            prior = restored.start(request)
            self.assertEqual(prior.status(), "settling")
            with self.assertRaisesRegex(ValueError, "原服务已退出"):
                prior.stop()
            other = request.model_copy(update={"client_request_id": "different"})
            with self.assertRaisesRegex(ValueError, "正在运行"):
                restored.start(other)
            launch.assert_not_called()
            release.touch()
            deadline = time.monotonic() + 5
            while prior.status() == "settling" and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(prior.status(), "interrupted")
            self.assertEqual(restored.start(request).identity, prior.identity)
            self.assertNotEqual(restored.start(other).identity, prior.identity)
            self.assertEqual(launch.call_count, 1)

    def test_independent_generation_visual_memory_matches_cli_setting_for_all_sources(self) -> None:
        for mode in ("generate", "planned", "report"):
            for enabled in (False, True):
                args = {"mode": mode, "prompt": "生成", "visual_memory": enabled}
                if mode != "generate":
                    args["sketch"] = "S1"
                command = _command(Submission.model_validate(args), self.root, None if mode == "generate" else self.root / "report")
                with self.subTest(mode=mode, enabled=enabled), patch("sys.argv", command[3:]):
                    self.assertEqual(parse_args().visual_memory, enabled)

    def test_unconfirmed_exit_is_interrupted_and_does_not_resume_on_poll(self) -> None:
        request = Submission(mode="workflow", image=self.image, prompt="生成")
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            job = self.jobs.start(request)
            self.jobs.close()
            job.save_exit(None)
            restored = Jobs(self.jobs.root)
            self.addCleanup(restored.close)
            self.assertEqual(restored.items[job.identity].snapshot()["status"], "interrupted")
            with self.assertRaisesRegex(ValueError, "门禁"):
                restored.advance(job.identity, b"{}")
            self.assertEqual(launch.call_count, 1)
