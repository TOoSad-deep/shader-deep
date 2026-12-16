"""使用运行记录验证 Studio 沙盒里的实际参数、像素和单文件导出."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.web.jobs import ArchivedProcess, Job, Submission
from shader_deep.web.server import LocalServer
from shader_deep.workflows.optimization_workflow import WorkflowState
from tests.unit_tests.fixtures.workflow_snapshot import save_fixture


class StudioLabTests(TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.server = self.enterContext(LocalServer(0, self.directory))
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        browser = self.enterContext(sync_playwright()).chromium.launch(chromium_sandbox=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.page.goto(self.server.origin + "/?view=lab")

    def publish_candidate(self, *, workflow: bool = False) -> None:
        job_root = self.directory / "example"
        directory = job_root / "output/run-one" if workflow else job_root
        directory.mkdir(parents=True)
        code = directory / "source.glsl"
        code.write_text(
            "/* uniform float commented; */\nuniform highp float uRed;\nvoid mainImage(out vec4 c, in vec2 p) {c=vec4(uRed,0.,0.,1.);}\n",
            encoding="utf-8",
        )
        reference = directory / "reference.png"
        with Image.new("RGB", (7, 5), (64, 0, 0)) as image:
            image.save(reference)
        spec = ParameterSpec(name="uRed", type="float", default=0, min=0, max=1)
        CandidateParameters(specs=(spec,), uniforms={"uRed": 0.25}).save(directory / "render.json", code, reference, time=2.5)
        if workflow:
            candidate = {
                "id": "C1",
                "native_id": "C1",
                "task_id": "G1",
                "sketch_id": "S1",
                "preview_path": reference.name,
                "code_path": code.name,
                "render_record_path": "render.json",
                "scope": "scene",
                "time": 2.5,
                "observation_path": "observation",
                "planning_path": "planning",
                "scene_criteria_path": "criteria.json",
                "scene_criteria_sha256": "a" * 64,
                "criteria_sha256": "a" * 64,
                "run_path": ".",
                "code_sha256": hashlib.sha256(code.read_bytes()).hexdigest(),
                "preview_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
            }
            save_fixture(
                WorkflowState.model_validate(
                    {
                        "phase": "gate_b",
                        "current_candidate": candidate,
                        "candidates": [candidate],
                        "revision": 3,
                        "directory": str(directory),
                        "reference_path": reference.name,
                        "reference_sha256": candidate["preview_sha256"],
                        "request": "验证参数",
                        "width": 7,
                        "height": 5,
                        "remaining_model_calls": 2,
                        "sketch_id": "S1",
                        "observation_path": candidate["observation_path"],
                        "planning_path": candidate["planning_path"],
                        "frozen_criteria_path": candidate["scene_criteria_path"],
                        "frozen_criteria_sha256": candidate["scene_criteria_sha256"],
                    }
                )
            )
        with self.server.jobs.lock:
            request = Submission(mode="workflow" if workflow else "generate", prompt="验证参数")
            self.server.jobs.items["example"] = Job("example", job_root, request, ArchivedProcess(0))

    def test_render_record_values_match_exported_png_and_baked_glsl(self) -> None:
        self.publish_candidate()
        self.page.evaluate(
            """() => SDLAB.openCandidate({jobId:'example',candidateId:'C1',codeUrl:'/files/example/source.glsl',
            referenceUrl:'/files/example/reference.png',recordUrl:'/files/example/render.json',expectedRevision:1})"""
        )
        expect(self.page.locator("#lab-metric-pill")).to_have_text("全图误差 MAE 0.00 · |ΔL| 0.00")
        expect(self.page.locator("#lab-time-val")).to_have_text("2.50 s")
        expect(self.page.locator("#u-0")).to_have_value("0.25")
        with self.page.expect_download() as download:
            self.page.locator("#lab-download-png").click()
        with Image.open(download.value.path()) as image:
            self.assertEqual(image.size, (7, 5))
            self.assertEqual(image.getpixel((3, 2)), (64, 0, 0, 255))

        self.page.locator("#u-0").fill("0.5")
        with self.page.expect_download() as download:
            self.page.locator("#lab-export-uniforms").click()
        self.assertEqual(json.loads(download.value.path().read_text()), {"uRed": 0.5})
        with self.page.expect_download() as download:
            self.page.locator("#lab-export-baked").click()
        code = download.value.path().read_text(encoding="utf-8")
        self.assertIn("const highp float uRed = 0.5;", code)
        self.assertIn("/* uniform float commented; */", code)
        self.page.locator("#lab-return-tuning").click()
        expect(self.page.locator("#toast-region")).to_contain_text("任务已推进")

        self.page.locator("#lab-code").fill("invalid shader")
        self.page.locator("#lab-compile").click()
        expect(self.page.locator("#lab-compile-msg")).to_contain_text("编译失败")
        expect(self.page.locator("#lab-download-png")).to_be_disabled()
        expect(self.page.locator("#lab-return-tuning")).to_be_disabled()

    def test_reload_preserves_local_shader_uniform_reference_and_alpha_difference(self) -> None:
        code = "uniform float uOpacity; // min=0 max=1 default=1\nvoid mainImage(out vec4 c,in vec2 p){c=vec4(0.,0.,0.,uOpacity);}"
        reference = self.directory / "opaque.png"
        with Image.new("RGBA", (16, 8), (0, 0, 0, 255)) as image:
            image.save(reference)
        self.page.locator("#lab-code").fill(code)
        self.page.locator("#lab-compile").click()
        self.page.locator("#lab-local-ref").set_input_files(reference)
        expect(self.page.locator("#lab-metric-pill")).to_contain_text("MAE 0.00")
        self.page.locator("#u-0").fill("0")
        expect(self.page.locator("#lab-metric-pill")).to_contain_text("|Δα| 255.00")
        self.page.reload()
        expect(self.page.locator("#lab-code")).to_have_value(code)
        expect(self.page.locator("#u-0")).to_have_value("0")
        expect(self.page.locator("#lab-metric-pill")).to_contain_text("|Δα| 255.00")
        canvas = self.page.locator("#lab-gl-canvas")
        expect(canvas).to_have_attribute("width", "16")
        box = canvas.bounding_box()
        self.assertIsNotNone(box)
        self.assertGreater(box["width"], 16)
        self.assertAlmostEqual(box["width"] / box["height"], 2, places=2)
        canvas.hover(position={"x": box["width"] * 0.78, "y": box["height"] * 0.31})
        expect(self.page.locator("#lab-pixel-read")).to_contain_text("图像坐标(12, 2)")
        with self.page.expect_download() as exported:
            self.page.locator("#lab-download-png").click()
        with Image.open(exported.value.path()) as output:
            self.assertEqual(output.size, (16, 8))
            self.assertEqual(output.getchannel("A").getextrema(), (0, 0))

    def test_workflow_candidate_opens_lab_and_returns_only_a_gate_draft(self) -> None:
        self.publish_candidate(workflow=True)
        self.page.goto(self.server.origin + "/?run=example")
        self.page.get_by_role("button", name="GLSL", exact=True).click()
        self.page.get_by_role("button", name="在 GLSL 沙盒打开").click()
        expect(self.page.locator("#lab-source-title")).to_have_text("C1")
        expect(self.page.locator("#u-0")).to_have_value("0.25")
        self.page.locator("#u-0").fill("0.5")
        requests = []
        self.page.on("request", lambda request: requests.append(request.url) if request.method == "POST" else None)
        self.page.locator("#lab-return-tuning").click()
        expect(self.page.locator("#gate-action")).to_have_value("reroute")
        expect(self.page.locator("#gate-route")).to_have_value("numeric_tuning")
        expect(self.page.locator("#gate-parameters")).to_have_value("uRed")
        expect(self.page.locator("#gate-reason")).to_have_value(re.compile(".*uRed=0.5.*"))
        self.assertFalse(requests)
