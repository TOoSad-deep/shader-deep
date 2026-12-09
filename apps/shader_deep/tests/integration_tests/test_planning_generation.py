"""模拟模型通过正式全图规划入口, 验证真实 WebGL2 与预览反馈."""

import base64
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from shader_deep.api import run_generation_from_planning
from shader_deep.cli.generation import main
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report


class PlanningGenerationIntegrationTests(GenerationFixture):
    def test_cli_renders_with_fixed_package_and_one_explicit_override(self) -> None:
        report = planning_report(self.root)
        output = self.root / "cli-runs"
        arguments = ["shader-deep", "--planning-report", str(report), "--sketch", "S1", "--width", "38", "--output-dir", str(output)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", arguments), redirect_stdout(stdout), redirect_stderr(stderr):
            status = main()
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertIn("mainImage", stdout.getvalue())
        (directory,) = output.iterdir()
        record = json.loads((directory / "run.json").read_bytes())
        self.assertEqual(record["render"], {"width": 38, "height": 30, "time": 1.5})
        candidate = record["blackboard"]["candidates"][record["selected_candidate_id"]]
        with Image.open(candidate["preview_path"]) as image:
            self.assertEqual(image.size, (38, 30))

    def test_planning_package_generates_real_preview_and_delivers_it_to_next_request(self) -> None:
        report = planning_report(self.root)
        options = replace(self.options, width=40, height=30, time=1.5)
        outcome = run_generation_from_planning(report, sketch_id="S1", options=options)
        self.assertEqual(outcome.stop_reason, "completed")
        candidate = outcome.selected_candidate
        self.assertIsNotNone(candidate)
        with Image.open(candidate.preview_path) as image:
            self.assertEqual(image.size, (40, 30))
        preview = "data:image/png;base64," + base64.b64encode(Path(candidate.preview_path).read_bytes()).decode()
        self.assertIn(preview, json.dumps(self.requests[-1]))
        scheme = task_payloads(self.requests[-1])[0]["planning_scheme"]
        self.assertTrue(scheme["selected"]["complete"])
        self.assertEqual(len(scheme["observations"]["elements"]), 2)
        self.assertEqual(scheme["execution_render"]["time"], 1.5)
