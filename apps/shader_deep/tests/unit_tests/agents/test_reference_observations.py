"""原生观察工具的呈现隔离、证据交接与引用保义合同."""

from __future__ import annotations

import base64
import io
import json
import shutil
import tempfile
from pathlib import Path
from unittest import TestCase

from PIL import Image

from shader_deep.agents.analysis.observations import ReferenceObservations
from shader_deep.domain.evidence import ImageRegion
from shader_deep.domain.five_libraries import ExplorationSubmission, Feature, Mechanism, MechanismRef, Sketch
from shader_deep.domain.five_libraries.references import parse_references
from shader_deep.infrastructure.llm.messages import _message
from shader_deep.infrastructure.storage.generation_inputs import _reuse_generation_inputs, capture_generation_inputs
from shader_deep.infrastructure.storage.report_evidence import evidence_path
from shader_deep.infrastructure.storage.report_package import read_report_package, read_sketch
from tests.unit_tests.fixtures._legacy_report_fixture import FIVE_LIBRARY_REPORT


class ReferenceObservationTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.feature = Feature(id="F1", description="圆形", mechanism_refs=(MechanismRef(id="M1"),))
        self.method = Mechanism(id="M1", name="轮廓", method="基础圆盘平滑遮罩, 可调半径和边缘")
        self.sketch = Sketch(id="S1", element_id="E1", name="圆盘", default={"F1": ("M1",)}, composition="用 [[M1]] 保持 [[F1]]")
        with Image.new("RGBA", (20, 16), (10, 20, 30, 128)) as image:
            stream = io.BytesIO()
            image.save(stream, format="PNG")
        self.reference = stream.getvalue()
        self.url = "data:image/png;base64," + base64.b64encode(self.reference).decode()
        self.active = True

    def _evidence(self) -> ReferenceObservations:
        return ReferenceObservations(
            self.url,
            self.root / "observations",
            "explorer-1",
            2,
            target_box=ImageRegion(left=2, top=3, right=10, bottom=12),
            active=lambda: self.active,
        )

    def test_variables_and_explicit_references_have_different_meanings(self) -> None:
        self.assertEqual(parse_references("R0 与 M2 是参数", {"F1": "features"}, field="method"), ())
        with self.assertRaises(ValueError):
            parse_references("F1", {"F1": "features"}, field="description")
        with self.assertRaises(ValueError):
            parse_references("[[R0]]", {"F1": "features"}, field="description")

    def test_focus_measurement_presentation_and_isolation(self) -> None:
        evidence = self._evidence()
        self.assertEqual(evidence.focus["offset"], [1, 2])
        with self.assertRaisesRegex(ValueError, "超出"):
            ReferenceObservations(self.url, self.root / "invalid", "worker", 1, target_box=ImageRegion(left=0, top=0, right=21, bottom=10))
        tool = evidence.tools()[0]
        response = json.loads(tool.invoke({"kind": "crop", "region": {"left": 2, "top": 3, "right": 10, "bottom": 12}, "question": "边界是否平滑"}))
        identity = response["record"]["id"]
        report = ExplorationSubmission(
            features=(self.feature,), relations=(), mechanisms=(self.method,), sketches=(self.sketch,), evidence_links={"F1": (identity,)}
        )
        with self.assertRaisesRegex(ValueError, "后续请求"):
            evidence.validate(report)
        message = evidence.context(_message({}, self.url))
        images = [item for item in message.content if isinstance(item, dict) and item.get("type") == "image_url"]
        self.assertEqual(len(images), 3)
        evidence.mark_presented([message])
        evidence.validate(report)
        with Image.open(io.BytesIO(base64.b64decode(images[-1]["image_url"]["url"].split(",")[1]))) as crop:
            self.assertEqual(crop.size, (8, 9))
            self.assertEqual(crop.getpixel((0, 0)), (10, 20, 30, 128))
        with self.assertRaises(ValueError):
            evidence.validate(report.model_copy(update={"evidence_links": {"F1": ("other-task-e001",)}}))
        # 同规格复用, 不重复扣预算.
        tool.invoke({"kind": "crop", "region": {"left": 2, "top": 3, "right": 10, "bottom": 12}, "question": "复查"})
        self.assertEqual(len(evidence.measurements.records), 1)
        self.active = False
        with self.assertRaises(ValueError):
            tool.invoke({"kind": "region_stats", "region": {"left": 0, "top": 0, "right": 1, "bottom": 1}, "question": "颜色"})

    def test_evidence_package_moves_and_generation_freezes_all_bytes(self) -> None:
        package = shutil.copytree(FIVE_LIBRARY_REPORT, self.root / "report")
        moved = self.root / "moved"
        package.rename(moved)
        expected = json.loads((moved / "evidence.json").read_bytes())
        self.assertEqual(read_sketch(moved, "S1")["evidence"]["links"], expected["links"])
        captured = capture_generation_inputs(moved, self.root / "generation", "S1")
        copied = _reuse_generation_inputs(captured, self.root / "generation-2", "S1")
        self.assertEqual(captured.binding.content_sha256, copied.binding.content_sha256)
        self.assertTrue(any(path.endswith("evidence.json") for path in captured.files))
        (moved / expected["assets"][0]["path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "哈希"):
            read_report_package(moved)
        read_report_package(Path(captured.binding.report_path))
        (Path(copied.binding.report_path) / "evidence.json").unlink()
        with self.assertRaises(OSError):
            read_report_package(Path(copied.binding.report_path))

    def test_evidence_paths_reject_escape_and_external_symlink(self) -> None:
        for path in ("/outside/secret.png", "evidence/../secret.png", "other/secret.png", "evidence/secret.txt"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                evidence_path(self.root, path)
        (self.root / "evidence").mkdir()
        outside = self.root.parent / (self.root.name + "-external.png")
        self.addCleanup(outside.unlink, missing_ok=True)
        outside.write_bytes(b"not allowed")
        (self.root / "evidence" / "link.png").symlink_to(outside)
        with self.assertRaises(ValueError):
            evidence_path(self.root, "evidence/link.png")
