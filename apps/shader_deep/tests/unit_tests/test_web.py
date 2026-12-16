"""本地页面任务的输入、交接、终态和文件边界, 不调用真实模型."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image
from pydantic import ValidationError

from shader_deep.cli.analysis import main as analysis_main
from shader_deep.cli.generation import _run as run_generation_command, parse_args
from shader_deep.cli.workflow import _arguments as workflow_arguments
from shader_deep.infrastructure.storage.report_package import ReferenceAsset, ReportManifest
from shader_deep.web.jobs import ArchivedProcess, Job, Jobs, Submission, _command
from shader_deep.web.server import Handler
from shader_deep.workflows.optimization_workflow import WorkflowCandidate, WorkflowState
from shader_deep.workflows.optimization_workflow.query import workflow_panel
from tests.unit_tests.fixtures._legacy_report_fixture import FIVE_LIBRARY_REPORT, package_libraries, write_report_fixture
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture


def png_bytes() -> bytes:
    with io.BytesIO() as stream:
        Image.new("RGB", (8, 8), "purple").save(stream, format="PNG")
        return stream.getvalue()


class RedirectTests(TestCase):
    def test_classic_disconnect_closes_connection_without_sending_a_404(self) -> None:
        for disconnect in (BrokenPipeError, ConnectionResetError):
            handler = Handler.__new__(Handler)
            handler.path = "/classic"
            handler.close_connection = False
            with (
                self.subTest(disconnect=disconnect),
                patch.object(handler, "_allowed", return_value=True),
                patch.object(handler, "send_response") as response,
                patch.object(handler, "send_header"),
                patch.object(handler, "end_headers", side_effect=disconnect),
            ):
                handler.do_GET()
                response.assert_called_once_with(302)
                self.assertTrue(handler.close_connection)


class WebJobsTests(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.jobs = Jobs(self.root / "jobs")
        self.addCleanup(self.jobs.close)
        self.image = base64.b64encode(png_bytes()).decode()

    def job(self, mode: str = "generate", *, code: int | None = 0) -> Job:
        root = self.root / "job"
        root.mkdir(exist_ok=True)
        process = Mock(spec=subprocess.Popen)
        process.poll.return_value = code
        request = Submission.model_validate({"mode": mode, "prompt": "测试"})
        job = Job("job", root, request, process)
        self.jobs.items[job.identity] = job
        return job

    def post(self, path: str, payload: dict[str, object], *, stale_session: bool = False) -> tuple[int, dict[str, object]]:
        raw = json.dumps(payload).encode()
        token = secrets.token_urlsafe()
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(jobs=self.jobs, token=token, origin="http://127.0.0.1:9000")
        handler.path = path
        handler.headers = {
            "Host": "127.0.0.1:9000",
            "Origin": "http://127.0.0.1:9000",
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
            "X-Shader-Token": chr(0xF1) * len(token) if stale_session else token,
        }
        handler.rfile = io.BytesIO(raw)
        with patch.object(handler, "_json") as response:
            handler.do_POST()
        return response.call_args.args

    def test_invalid_image_and_numeric_fields_rejected_before_start(self) -> None:
        with patch("shader_deep.web.jobs.subprocess.Popen") as start:
            for image in ("not base64", base64.b64encode(b"not a png").decode()):
                with self.subTest(image=image), self.assertRaises(ValueError):
                    self.jobs.start(Submission(mode="generate", prompt="生成", image=image))
            start.assert_not_called()
        for values in ({"width": 0}, {"attempts": True}, {"perspectives": 4}, {"prompt": "  "}, {"mode": "shell"}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Submission.model_validate({"mode": "generate", "prompt": "生成", **values})

    def test_upload_and_child_output_survive_process_exit(self) -> None:
        command = [sys.executable, "-c", "import sys; sys.stdout.write('glsl'); sys.stderr.write('progress')"]
        with patch("shader_deep.web.jobs._command", return_value=command):
            job = self.jobs.start(Submission(mode="generate", prompt="生成", image=self.image))
        job.process.wait(timeout=10)
        self.assertEqual(job.status(), "completed")
        self.assertEqual((job.root / "reference.png").read_bytes(), png_bytes())
        self.assertEqual(job.snapshot()["log"], "progress")
        self.assertEqual((job.root / "stdout.txt").read_text(), "glsl")
        self.assertEqual(job.request.image, "")

    def test_oversized_png_and_decompression_warning_are_rejected(self) -> None:
        with io.BytesIO() as stream:
            Image.new("RGB", (4097, 1)).save(stream, format="PNG")
            oversized = base64.b64encode(stream.getvalue()).decode()
        with self.assertRaisesRegex(ValueError, "4096"):
            self.jobs.start(Submission(mode="generate", prompt="生成", image=oversized))
        with patch("shader_deep.web.uploads.Image.open", side_effect=Image.DecompressionBombWarning), self.assertRaises(ValueError):
            self.jobs.start(Submission(mode="generate", prompt="生成", image=self.image))

    def test_single_active_job_and_cancel_reaps_process(self) -> None:
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        request = Submission(mode="generate", prompt="生成", image=self.image)
        with patch("shader_deep.web.jobs._command", return_value=command):
            job = self.jobs.start(request)
            with self.assertRaisesRegex(ValueError, "已有任务"):
                self.jobs.start(request)
        job.stop()
        self.assertEqual(job.status(), "cancelled")
        self.assertIsNotNone(job.process.poll())
        self.assertTrue((job.root / "reference.png").is_file())

    def test_shutdown_rejects_a_late_submission(self) -> None:
        self.jobs.close()
        with self.assertRaisesRegex(ValueError, "正在关闭"):
            self.jobs.start(Submission(mode="generate", prompt="生成", image=self.image))

    def test_failed_generation_keeps_business_stop_reason_and_candidate(self) -> None:
        job = self.job(code=1)
        run = job.root / "output" / "run-example"
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"stop_reason": "attempt_limit", "selected_candidate_id": None}))
        (run / "candidate-001.png").write_bytes(png_bytes())
        self.assertEqual(job.snapshot()["status"], "attempt_limit")
        self.assertIsNone(job.details()["selected_candidate_id"])
        self.assertIn("candidate-001.png", json.dumps(job.snapshot()["files"]))

    def test_inactive_workflow_polls_reuse_archives_until_state_or_log_changes(self) -> None:
        job = self.job("workflow")
        directory = job.root / "output" / "run-workflow"
        directory.mkdir(parents=True)
        record = directory / "workflow.json"
        record.write_text('{"phase":"gate_a","revision":1}')
        log = job.root / "stderr.log"
        log.write_text("gate a")
        first = job.snapshot()
        with (
            patch.object(Path, "rglob", side_effect=AssertionError("unchanged archives must not be listed again")),
            patch("shader_deep.web.jobs._object", side_effect=AssertionError("unchanged state must not be decoded again")),
        ):
            self.assertEqual(job.snapshot(), first)

        record.write_text('{"phase":"gate_b","revision":22,"current_candidate":{"render_record_path":"params.json"}}')
        (directory / "params.json").write_text('{"parameter_specs":[{"name":"uRed"}]}')
        second = job.snapshot()
        self.assertEqual(second["status"], "gate_b")
        self.assertEqual(
            second["workflow"],
            {
                "criteria_retry_available": False,
                "parameter_names": ["uRed"],
                "review_only_gate": None,
                "comparison_only_gate": None,
                "gate_b_status": "read_only",
            },
        )

        (directory / "candidate.png").write_bytes(png_bytes())
        log.write_text("gate b: candidate")
        latest = job.snapshot()
        self.assertEqual(latest["log"], "gate b: candidate")
        self.assertIn("candidate.png", json.dumps(latest["files"]))

    def test_invalid_stored_revision_cannot_match_an_omitted_decision_revision(self) -> None:
        job = self.job("workflow")
        directory = job.root / "output" / "run-workflow"
        directory.mkdir(parents=True)
        (directory / "workflow.json").write_text('{"phase":"gate_b","revision":-1}')
        (job.root / "stderr.log").touch()
        with patch("shader_deep.web.jobs._launch") as launch:
            with self.assertRaisesRegex(ValueError, "已变化"):
                self.jobs.advance(job.identity, b'{"action":"archive"}')
            launch.assert_not_called()
        self.assertEqual(list(job.root.glob("decision-*.json")), [])

    def test_active_workflow_polls_read_new_artifacts_even_before_next_checkpoint(self) -> None:
        job = self.job("workflow", code=None)
        self.assertEqual(job.snapshot()["status"], "running")
        (job.root / "candidate.png").write_bytes(png_bytes())
        self.assertIn("candidate.png", json.dumps(job.snapshot()["files"]))
        job.process.poll.return_value = 0

    def test_pending_delivery_is_hidden_until_its_directory_is_published(self) -> None:
        job = self.job("workflow", code=None)
        self.addCleanup(setattr, job.process.poll, "return_value", 0)
        run = job.root / "output" / "run-example"
        staging = run / ".delivery-example"
        staging.mkdir(parents=True)
        artifact = staging / "shader.glsl"
        artifact.write_text("shader", encoding="utf-8")
        alias = run / "preview.glsl"
        alias.symlink_to(artifact)
        self.assertEqual(job.snapshot()["files"], [])
        for path in (artifact, alias):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                job.file(path.relative_to(job.root).as_posix())
        delivery = run / "delivery"
        staging.rename(delivery)
        name = (delivery / artifact.name).relative_to(job.root).as_posix()
        self.assertEqual([row["name"] for row in job.snapshot()["files"]], [name])
        self.assertEqual(job.file(name).read_text(encoding="utf-8"), "shader")

    def test_download_rejects_traversal_and_external_symlinks(self) -> None:
        job = self.job()
        secret = self.root / "secret.txt"
        secret.write_text("private")
        (job.root / "link.txt").symlink_to(secret)
        for name in ("../secret.txt", str(secret), "link.txt", ".env"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                job.file(name)
        self.assertNotIn("link.txt", json.dumps(job.snapshot()["files"]))

    def publish_report(self) -> Job:
        job = self.job("analyze", code=1)
        report = job.root / "output" / "run-analysis" / "report"
        manifest = ReportManifest(
            reference=ReferenceAsset(sha256=hashlib.sha256(png_bytes()).hexdigest()), target_element_id="E1", status="completed"
        )
        write_report_fixture(report, package_libraries(), manifest, png_bytes())
        (job.root / "stdout.txt").write_text(json.dumps({"status": "partial", "report_dir": str(report)}))
        return job

    def test_partial_report_is_visible_and_explicit_selection_is_validated(self) -> None:
        source = self.publish_report()
        self.assertEqual(source.status(), "partial")
        self.assertIn("二维分层", str(source.snapshot()["sketches"]))
        request = Submission(mode="report", prompt="只实现中央元素", source=source.identity, sketch="S1", alternative=0)
        with patch("shader_deep.web.jobs._command", return_value=[sys.executable, "-c", "pass"]) as command:
            generated = self.jobs.start(request)
        generated.process.wait(timeout=10)
        self.assertEqual(command.call_args.args[2], source.report())
        self.assertEqual((generated.root / "reference.png").read_bytes(), png_bytes())
        for fields in ({"sketch": "missing"}, {"alternative": 99}, {"source": "../outside"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.jobs.start(request.model_copy(update=fields))

    def test_damaged_historical_report_keeps_job_visible(self) -> None:
        job = self.publish_report()
        report = job.report()
        self.assertIsNotNone(report)
        (report / "README.md").unlink()
        snapshot = job.snapshot()
        self.assertEqual(snapshot["status"], "partial")
        self.assertEqual(snapshot["sketches"], [])
        self.assertIn("无法读取", str(snapshot["report"]))

    def test_shell_characters_remain_a_single_cli_argument(self) -> None:
        prompt = "画出 $(touch /tmp/should-not-exist); `whoami`"
        request = Submission(mode="generate", prompt=prompt)
        command = _command(request, self.root, None)
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(command[3], "shader_deep.cli.generation")
        self.assertIn(prompt, command)

    def test_cli_selection_and_options_match_report_request(self) -> None:
        request = Submission(mode="report", prompt="--help", source="job", sketch="S2", alternative=0, background="-深灰", width=768, height=384)
        command = _command(request, self.root, self.root / "report")
        with patch("sys.argv", command[3:]):
            options = parse_args()
        self.assertEqual(options.prompt, request.prompt)
        self.assertEqual((options.sketch, options.alternative, options.background), ("S2", 0, "-深灰"))
        self.assertEqual((options.width, options.height), (768, 384))
        self.assertNotIn(str(self.root / "reference.png"), command)

    def test_report_uses_reference_dimensions_for_each_omitted_axis(self) -> None:
        for overrides, expected in (({}, (32, 24)), ({"width": 512}, (512, 24)), ({"height": 120}, (32, 120))):
            request = Submission.model_validate({"mode": "report", "prompt": "复现", "sketch": "S1", **overrides})
            command = _command(request, self.root, FIVE_LIBRARY_REPORT)
            with (
                self.subTest(overrides=overrides),
                patch("sys.argv", command[3:]),
                patch("shader_deep.workflows.generation_from_report._run_session") as run,
            ):
                run_generation_command(parse_args())
                options = run.call_args.args[3]
                self.assertEqual((options.width, options.height), expected)

    def test_png_generation_keeps_its_default_dimensions(self) -> None:
        command = _command(Submission(mode="generate", prompt="生成"), self.root, None)
        with patch("sys.argv", command[3:]), patch("shader_deep.cli.generation.run_shader") as run:
            run_generation_command(parse_args())
        options = run.call_args.kwargs["options"]
        self.assertEqual((options.width, options.height), (512, 512))

    def test_dash_prefixed_prompt_survives_each_cli_parser(self) -> None:
        prompt = "--help"
        for mode in ("generate", "workflow", "analyze"):
            command = _command(Submission.model_validate({"mode": mode, "prompt": prompt}), self.root, None)
            with self.subTest(mode=mode), patch("sys.argv", command[3:]):
                if mode == "workflow":
                    self.assertEqual(workflow_arguments().request, prompt)
                elif mode == "generate":
                    self.assertEqual(parse_args().prompt, prompt)
                else:
                    outcome = SimpleNamespace(run_dir=self.root, stop_reason="completed", report_dir=None, summary_result=None)
                    with patch("shader_deep.cli.analysis.run_analysis", return_value=outcome) as run, patch("sys.stdout"), patch("sys.stderr"):
                        self.assertEqual(analysis_main(), 0)
                    self.assertEqual(run.call_args.args[:2], (self.root / "reference.png", prompt))

    def test_workflow_advanced_options_are_validated_and_passed_to_the_cli(self) -> None:
        values = {
            "mode": "workflow",
            "prompt": "--help",
            "max_rounds": 2,
            "max_scene_attempts": 128,
            "max_model_calls": 200,
            "max_output_tokens": 1400,
        }
        for time_value in (-0.25, -1e-05):
            request = Submission.model_validate({**values, "time": time_value})
            command = _command(request, self.root, None)
            with self.subTest(time=time_value), patch("sys.argv", command[3:]):
                options = workflow_arguments()
                self.assertEqual((options.max_rounds, options.max_output_tokens, options.time), (2, 1400, time_value))
                self.assertEqual((options.max_scene_attempts, options.max_model_calls), (128, 200))
                self.assertEqual(options.request, request.prompt)
        for field, invalid in (
            ("max_rounds", 6),
            ("max_scene_attempts", 0),
            ("max_model_calls", -1),
            ("max_output_tokens", 0),
            ("time", float("inf")),
            ("time", "4"),
        ):
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValidationError):
                Submission.model_validate({**values, field: invalid})
        default = _command(Submission(mode="workflow", prompt="生成"), self.root, None)
        for flag in ("--max-rounds", "--max-scene-attempts", "--max-model-calls", "--max-output-tokens", "--time"):
            self.assertNotIn(flag, default)

    def test_blocked_draft_can_retry_only_with_current_revision_and_invalid_output_trace(self) -> None:
        job = self.job("workflow", code=1)
        directory = job.root / "output" / "run-criteria"
        directory.mkdir(parents=True)
        state = WorkflowState(
            directory=str(directory),
            revision=8,
            phase="blocked",
            reference_sha256="a" * 64,
            request="复刻轮廓",
            width=8,
            height=8,
            remaining_model_calls=9,
            observation_path="observation",
            planning_path="planning",
            reason="criteria: unknown source",
        )
        state = save_fixture(state)
        (job.root / "stderr.log").touch()
        trace = directory / "workflow-trace.jsonl"
        failure = {
            "event": "stage_error",
            "stage": "criteria",
            "revision": 7,
            "observation": "observation",
            "planning": "planning",
            "error": "unknown source",
            "invalid_output": True,
        }
        stop = {"event": "state", "phase": "blocked", "revision": 8}
        decision = b'{"action":"retry_criteria","run_id":"run-criteria","expected_revision":8}'
        trace.write_text("\n".join(map(json.dumps, ({**failure, "invalid_output": False}, stop))))
        with patch("shader_deep.web.jobs._launch") as launch:
            workflow = job.snapshot()["workflow"]
            self.assertFalse(workflow["criteria_retry_available"])
            self.assertEqual(workflow["allowed_actions"], [])
            with self.assertRaisesRegex(ValueError, "无法重试"):
                self.jobs.advance(job.identity, decision)
            launch.assert_not_called()
            trace.write_text("\n".join(map(json.dumps, (failure, stop))))
            workflow = job.snapshot()["workflow"]
            self.assertTrue(workflow["criteria_retry_available"])
            self.assertEqual(workflow["allowed_actions"], ["retry_criteria"])
            self.assertEqual(workflow["allowed_actions"], workflow_panel(state)["allowed_actions"])
            with self.assertRaisesRegex(ValueError, "已变化"):
                self.jobs.advance(job.identity, b'{"action":"retry_criteria","run_id":"run-criteria","expected_revision":7}')
            with self.assertRaisesRegex(ValueError, "仅支持原样重试"):
                self.jobs.advance(job.identity, b'{"action":"archive","run_id":"run-criteria","expected_revision":8}')
            launch.assert_not_called()
            launch.return_value.poll.return_value = 0
            self.jobs.advance(job.identity, decision)
        self.assertEqual(launch.call_args.args[1][-3:-1], ["advance", str(directory)])
        self.assertEqual(Path(launch.call_args.args[1][-1]).read_bytes(), decision)

    def test_analysis_command_does_not_request_subagents(self) -> None:
        request = Submission(mode="analyze", prompt="观察全图")
        command = _command(request, self.root, None)
        self.assertIn("shader_deep.cli.analysis", command)
        self.assertNotIn("--max-tasks", command)

    def test_explore_uses_only_the_selected_job_and_retries_without_relaunching(self) -> None:
        source = self.job("workflow")
        directory = source.root / "output/run-source"
        directory.mkdir(parents=True)
        digest = hashlib.sha256(png_bytes()).hexdigest()
        candidate = WorkflowCandidate(
            id="C1",
            native_id="native",
            task_id="G1",
            sketch_id="S1",
            scope="scene",
            time=0,
            observation_path="observation",
            planning_path="planning",
            scene_criteria_path="criteria.json",
            scene_criteria_sha256=digest,
            criteria_sha256=digest,
            run_path="generation",
            code_path="source.glsl",
            preview_path="preview.png",
            code_sha256=digest,
            preview_sha256=digest,
        )
        state = WorkflowState(
            directory=str(directory),
            request=source.request.prompt,
            phase="completed",
            width=8,
            height=8,
            reference_sha256=digest,
            current_candidate=candidate,
            delivery_path="delivery",
            remaining_model_calls=3,
        )
        path = directory / "workflow.json"
        path.write_text(state.model_dump_json())
        (directory / "reference.png").write_bytes(png_bytes())
        request: dict[str, object] = {"request_id": "explore-one", "relationship": "same_implementation", "intention": "尝试更柔和的边缘"}
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            self.assertEqual(self.post("/api/explore/job", request, stale_session=True)[0], 403)
            self.assertEqual(self.post("/api/explore/job", {**request, "source_run_dir": str(self.root / "unregistered")})[0], 400)
            launch.assert_not_called()
            status, result = self.post("/api/explore/job", request)
            self.assertEqual(status, 201)
            self.assertEqual(self.post("/api/explore/job", request), (status, result))
            self.assertEqual(self.post("/api/explore/job", {**request, "intention": "不同目的"})[0], 400)
            launch.assert_called_once()
        job = self.jobs.items[str(result["id"])]
        self.assertEqual(job.request.source, source.identity)
        self.assertEqual(path.read_text(), state.model_dump_json())
        cli = launch.call_args.args[1]
        with patch.object(sys, "argv", ["shader-deep-workflow", *cli[4:]]):
            args = workflow_arguments()
        self.assertEqual((args.command, args.directory, args.output_dir), ("explore", directory, job.root / "output"))
        self.assertEqual(json.loads(args.request_file.read_bytes())["request_id"], request["request_id"])

    def test_autonomy_requires_explicit_strategy_and_current_revision(self) -> None:
        job = self.job("workflow")
        directory = job.root / "output/run-automatic"
        directory.mkdir(parents=True)
        (job.root / "stderr.log").touch()
        state = WorkflowState(
            directory=str(directory),
            request="复刻",
            reference_sha256="a" * 64,
            width=8,
            height=8,
            revision=4,
            remaining_model_calls=10,
        )
        state = save_fixture(state)
        endpoint = "/api/autonomy/job"
        with patch("shader_deep.web.jobs._launch", return_value=ArchivedProcess(0)) as launch:
            self.assertEqual(self.post(endpoint + "/run", {"expected_revision": 4})[0], 400)
            state = state.model_copy(update={"autonomous": True})
            state = save_fixture(state)
            self.assertTrue(job.snapshot()["workflow"]["autonomy_can_continue"])
            self.assertEqual(self.post(endpoint + "/run", {"expected_revision": 3})[0], 400)
            launch.assert_not_called()
            self.assertEqual(self.post(endpoint + "/run", {"expected_revision": 4})[0], 202)
            self.assertEqual(launch.call_args.args[1][-3:], ["run-autonomy", str(directory), "--expected-revision=4"])
        job.process = Mock(spec=subprocess.Popen)
        job.process.poll.return_value = None
        try:
            with patch("shader_deep.web.jobs.cancel_autonomy") as cancel, patch("shader_deep.web.jobs.os.killpg") as kill:
                self.assertEqual(self.post(endpoint + "/cancel", {"expected_revision": 4})[0], 202)
                cancel.assert_called_once_with(directory, expected_revision=4)
                kill.assert_not_called()
        finally:
            job.process.poll.return_value = 0
        with self.assertRaisesRegex(ValidationError, "单 Agent"):
            Submission(mode="analyze", prompt="观察全图", perspectives=2)
        self.assertEqual(Submission(mode="generate", prompt="生成", perspectives=2).perspectives, 2)

    def test_observation_report_is_visible_without_sketches(self) -> None:
        job = self.job("analyze")
        report = job.root / "output" / "run-observation" / "report"
        report.mkdir(parents=True)
        (report / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "scene_observations_v1",
                    "status": "completed",
                    "reference": {"path": "reference.png", "sha256": hashlib.sha256(png_bytes()).hexdigest()},
                    "context_notes": ["紫色背景"],
                }
            )
        )
        for name in ("elements", "features", "relations"):
            (report / f"{name}.json").write_text("[]")
        (report / "reference.png").write_bytes(png_bytes())
        (report / "README.md").write_text("# 全图观察\n紫色背景")
        (job.root / "stdout.txt").write_text(json.dumps({"status": "completed", "report_dir": str(report)}))
        snapshot = job.snapshot()
        self.assertEqual(snapshot["sketches"], [])
        self.assertEqual(snapshot["analysis_protocol"], "scene_observations_v1")
        self.assertIn("紫色背景", str(snapshot["report"]))
        with self.assertRaisesRegex(ValueError, "M/S"):
            self.jobs.start(Submission(mode="report", prompt="生成", source=job.identity, sketch="S1"))
