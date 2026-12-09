"""自由画布通过真实子进程执行纯图像节点, 并校验端口和候选身份."""

from __future__ import annotations

import base64
import io
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from pydantic import ValidationError

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.web.canvas import CanvasRuns, save_state
from shader_deep.web.canvas_agents import AGENT_NODES
from shader_deep.web.canvas_graph import CanvasGraph, CanvasState, NodeConfig, NodeState
from shader_deep.web.canvas_materials import LOCAL_NODES, Inputs, Material
from shader_deep.web.canvas_worker import execute
from shader_deep.web.jobs import Jobs
from shader_deep.workflows.canvas_stages import StagePlan
from tests.unit_tests.fixtures._planning_fixture import planning_report


def _image() -> str:
    with Image.new("RGBA", (7, 6), (13, 27, 45, 255)) as png, io.BytesIO() as output:
        png.putpixel((2, 1), (200, 10, 4, 99))
        png.save(output, format="PNG")
        return base64.b64encode(output.getvalue()).decode("ascii")


def _body(**kwargs: object) -> bytes:
    return json.dumps(
        {
            "nodes": [
                {"id": "source", "type": "ref_png", "config": {"image": _image()}},
                {"id": "crop", "type": "crop_probe", "config": {"left": 2, "top": 1, "right": 5, "bottom": 6}},
                {"id": "detached", "type": "agent_review"},
            ],
            "edges": [{"from": "source", "fromPort": "image", "to": "crop", "toPort": "image"}],
            "target": "crop",
            **kwargs,
        }
    ).encode()


class CanvasTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runs = CanvasRuns(self.root)
        self.addCleanup(self.runs.close)

    def _settle(self, identity: str) -> CanvasState:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = CanvasState.model_validate(self.runs.snapshot(identity))
            if state.status != "running":
                return state
            time.sleep(0.04)
        msg = "画布子进程超时"
        raise AssertionError(msg)

    def test_historical_glsl_keeps_its_own_extent_with_and_without_published_sizes(self) -> None:
        config = {"code": "void mainImage(out vec4 c, in vec2 p){c=vec4(1.);}", "width": 16, "height": 8}
        graph = {"nodes": [{"id": "source", "type": "glsl_source", "config": config}], "edges": []}
        start = self.runs.start(json.dumps(graph).encode())
        identity = str(start["id"])
        self.assertEqual(self._settle(identity).nodes["source"].outputs["glsl"].render_size, (16, 8))
        state_file = self.root / identity / "state.json"
        archived = json.loads(state_file.read_bytes())
        port = archived["nodes"]["source"]["outputs"]["glsl"]
        del port["render_size"], port["render_time"]
        state_file.write_text(json.dumps(archived))
        restored = CanvasState.model_validate(self.runs.snapshot(identity))
        self.assertEqual(restored.nodes["source"].outputs["glsl"].render_size, (16, 8))

    def test_real_crop_persists_pixels_and_retries_use_same_run(self) -> None:
        body = _body(client_request_id="crop-click-1")
        identity = CanvasState.model_validate(self.runs.start(body)).id
        self.assertEqual(self.runs.start(body)["id"], identity)
        state = self._settle(identity)
        self.assertEqual(state.status, "completed", state.error)
        self.assertEqual(set(state.nodes), {"source", "crop"})
        reopened = CanvasRuns(self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.list_runs(), [{"id": identity, "status": "completed"}])
        with Image.open(reopened.file(identity, "crop", "crop")) as image:
            self.assertEqual(image.size, (3, 5))
            self.assertEqual(image.getpixel((0, 0)), (200, 10, 4, 99))
        with self.assertRaises(KeyError):
            reopened.file(identity, "crop", "../../graph.json")
        path = reopened.file(identity, "crop", "crop")
        path.unlink()
        path.symlink_to(self.root / identity / "graph.json")
        with self.assertRaises(KeyError):
            reopened.file(identity, "crop", "crop")
        with self.assertRaisesRegex(ValueError, "提交编号"):
            reopened.start(_body(target="source", client_request_id="crop-click-1"))

    def test_failed_node_preserves_ancestors_and_skips_descendants(self) -> None:
        graph = json.loads(_body())
        graph.pop("target")
        graph["nodes"][1]["config"]["right"] = 200
        graph["nodes"][2] = {"id": "next", "type": "crop_probe"}
        graph["edges"].append({"from": "crop", "fromPort": "crop", "to": "next", "toPort": "image"})
        state = self._settle(CanvasState.model_validate(self.runs.start(json.dumps(graph).encode())).id)
        self.assertEqual(state.status, "failed")
        self.assertEqual([state.nodes[node].status for node in ("source", "crop", "next")], ["completed", "failed", "skipped"])
        self.assertIn("裁剪区域超出", state.nodes["crop"].error or "")
        self.assertTrue(self.runs.file(state.id, "source", "image").is_file())

    def test_stop_immediately_settles_and_permits_next_submission(self) -> None:
        state = CanvasState.model_validate(self.runs.start(_body()))
        self.assertEqual(self.runs.stop(state.id)["status"], "cancelled")
        second = CanvasState.model_validate(self.runs.start(_body()))
        self.assertNotEqual(state.id, second.id)
        self.assertEqual(self.runs.stop(second.id)["status"], "cancelled")

    def test_formal_observation_and_planning_outputs_import_without_model(self) -> None:
        # 使用原生写包、读包与导入器; 只替换此次模型生成报告的边界.
        run = self.root / "canvas-abcdefgh"
        fixture = planning_report(self.root / "fixture")
        run.mkdir()
        encoded = base64.b64encode((fixture / "observation/reference.png").read_bytes()).decode("ascii")
        graph = {
            "nodes": [
                {"id": "ref", "type": "ref_png", "config": {"image": encoded}},
                {"id": "observe", "type": "agent_observe"},
                {"id": "plan", "type": "agent_plan", "config": {"prompt": (fixture / "request.txt").read_text().strip()}},
            ],
            "edges": [
                {"from": "ref", "fromPort": "image", "to": "observe", "toPort": "ref"},
                {"from": "ref", "fromPort": "image", "to": "plan", "toPort": "ref"},
                {"from": "observe", "fromPort": "obs", "to": "plan", "toPort": "obs"},
            ],
        }
        (run / "graph.json").write_text(json.dumps(graph))
        save_state(run, CanvasState(id=run.name, nodes={key: NodeState() for key in ("ref", "observe", "plan")}))
        obs = run / "nodes/observe/native"
        plan = run / "nodes/plan/native"

        def copy_observation(*_args: object, **_kwargs: object) -> SimpleNamespace:
            shutil.copytree(fixture / "observation", obs)
            return SimpleNamespace(report_dir=obs, stop_reason="completed")

        def copy_plan(*_args: object, **_kwargs: object) -> SimpleNamespace:
            shutil.copytree(fixture, plan)
            return SimpleNamespace(report_dir=plan, status="completed", error=None)

        with (
            patch("shader_deep.workflows.canvas_stages.run_analysis", side_effect=copy_observation),
            patch("shader_deep.workflows.canvas_stages.run_planning", side_effect=copy_plan),
        ):
            self.assertEqual(execute(run), 0, self.runs.snapshot(run.name))
        jobs = Jobs(self.root / "workbench")
        self.addCleanup(jobs.close)
        for name, port in [("observe", "obs"), ("plan", "plan")]:
            artifact = self.runs.package(run.name, name, port)
            imported = jobs.import_directory(artifact, name=f"画布导入 {port}")
            self.assertEqual(imported.status(), "completed")
            self.assertEqual(json.loads((imported.report() / "manifest.json").read_bytes()), json.loads((artifact / "manifest.json").read_bytes()))

    def test_invalid_graphs_rejected_before_dispatch(self) -> None:
        base = json.loads(_body())
        for edge in [
            {"from": "source", "fromPort": "image", "to": "crop", "toPort": "image"},
            {"from": "crop", "fromPort": "crop", "to": "detached", "toPort": "glsl"},
            {"from": "crop", "fromPort": "crop", "to": "crop", "toPort": "image"},
        ]:
            with self.subTest(edge=edge), self.assertRaises(ValidationError):
                CanvasGraph.model_validate({**base, "edges": [*base["edges"], edge]})
        with self.assertRaises(ValidationError):
            self.runs.start(_body(target="detached"))
        self.assertEqual(self.runs.list_runs(), [])

    def test_connected_reference_must_match_the_formal_package_before_next_stage(self) -> None:
        plan = planning_report(self.root / "fixture")
        different = self.root / "other.png"
        different.write_bytes(base64.b64decode(_image()))
        reference = Material(different, size=(7, 6))
        observation = Material(plan / "observations.json", package=plan / "observation")
        route = Material(plan / "sketches.json", package=plan)
        with (
            patch("shader_deep.workflows.canvas_stages.run_planning") as planning,
            patch("shader_deep.workflows.canvas_stages.run_generation_from_planning") as generation,
        ):
            with self.assertRaisesRegex(ValueError, "规划参考图与观察包中的原图不同"):
                AGENT_NODES["agent_plan"](self.root, NodeConfig(), {"obs": observation, "ref": reference})
            with self.assertRaisesRegex(ValueError, "生成参考图与选定规划使用的原图不同"):
                AGENT_NODES["agent_generate"](self.root, NodeConfig(), {"plan": route, "ref": reference})
        planning.assert_not_called()
        generation.assert_not_called()

    def test_same_png_cannot_replace_a_published_observation_or_plan(self) -> None:
        original = read_planning_package(planning_report(self.root / "original"))
        replacement = read_planning_package(planning_report(self.root / "replacement", gaps=True))
        self.assertEqual(replacement.source.reference_bytes, original.source.reference_bytes)
        reference = Material(replacement.source.reference_path, size=(32, 24))
        observation = Material(
            replacement.directory, package=replacement.directory / "observation", package_sha256=original.source.observation_sha256
        )
        route = Material(replacement.directory, package=replacement.directory, package_sha256=original.content_sha256)
        with (
            patch("shader_deep.workflows.canvas_stages.run_planning") as planning,
            patch("shader_deep.workflows.canvas_stages.run_generation_from_planning") as generation,
        ):
            with self.assertRaisesRegex(ValueError, "观察版本已改变"):
                AGENT_NODES["agent_plan"](self.root, NodeConfig(), {"obs": observation, "ref": reference})
            with self.assertRaisesRegex(ValueError, "规划包版本已改变"):
                AGENT_NODES["agent_generate"](self.root, NodeConfig(), {"plan": route, "ref": reference})
        planning.assert_not_called()
        generation.assert_not_called()

    def test_failed_branch_keeps_inflight_sibling_output_and_skips_queued_work(self) -> None:
        graph = json.loads(_body())
        graph["nodes"] = [{"id": name, "type": "ref_png", "config": {"image": _image()}} for name in ("good", "bad", "queued")]
        graph["edges"] = []
        del graph["target"]
        (self.root / "graph.json").write_text(json.dumps(graph))
        save_state(self.root, CanvasState(id=self.root.name, nodes={key: NodeState() for key in ("good", "bad", "queued")}))
        started = threading.Barrier(2, timeout=3)
        original = LOCAL_NODES["ref_png"]

        def controlled(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
            started.wait()
            if directory.name == "bad":
                msg = "测试注入失败"
                raise ValueError(msg)
            deadline = time.monotonic() + 5
            while CanvasState.model_validate_json((self.root / "state.json").read_bytes()).nodes["bad"].status == "running":
                if time.monotonic() >= deadline:
                    msg = "并发失败节点未登记终态"
                    raise AssertionError(msg)
                time.sleep(0.01)
            return original(directory, config, inputs)

        with patch.dict(LOCAL_NODES, {"ref_png": controlled}), patch("shader_deep.web.canvas_worker.traceback.print_exc"):
            self.assertEqual(execute(self.root), 1)
        state = CanvasState.model_validate_json((self.root / "state.json").read_bytes())
        self.assertEqual(state.nodes["bad"].status, "failed")
        self.assertEqual(state.nodes["good"].status, "completed")
        self.assertEqual(state.nodes["queued"].status, "skipped")
        self.assertTrue((self.root / "published/good/image.png").is_file())

    def test_diagnosis_requires_same_candidate_even_if_pixels_match(self) -> None:
        first = CandidateRecord(id="C1", task_id="G1", code_path="a.glsl", preview_path="same.png")
        other = CandidateRecord(id="C1", task_id="G1", code_path="b.glsl", preview_path="same.png")
        report = Material(self.root / "review.json", package=self.root, candidate=first)
        shader = Material(self.root / "b.glsl", plan=StagePlan(directory=self.root, sketch="S1"), candidate=other)
        with self.assertRaisesRegex(ValueError, "候选身份不同"):
            AGENT_NODES["agent_diagnosis"](self.root, NodeConfig(), {"report": report, "glsl": shader})
