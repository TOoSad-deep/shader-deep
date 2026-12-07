"""完整五库文件包和按草图视图的交付行为."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from shader_deep.domain.five_libraries import Alternative, Issue, Mechanism, Participant, Relation
from shader_deep.infrastructure.storage.report_package import (
    ReferenceAsset,
    ReportManifest,
    read_report_package,
    read_sketch,
)
from tests.unit_tests.fixtures._legacy_report_fixture import FIVE_LIBRARY_REPORT, package_libraries, write_report_fixture


class ReportPackageTests(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.reference = b"fixed-reference-bytes"
        self.library = package_libraries()
        self.manifest = ReportManifest(
            reference=ReferenceAsset(sha256=hashlib.sha256(self.reference).hexdigest()), target_element_id="E1", status="completed"
        )

    def report(self) -> Path:
        return write_report_fixture(self.root / "report", self.library, self.manifest, self.reference)

    def test_whole_package_can_move_and_default_view_keeps_global_status(self) -> None:
        report = shutil.copytree(FIVE_LIBRARY_REPORT, self.root / "report")
        relocated = self.root / "relocated"
        report.rename(relocated)
        manifest, libraries = read_report_package(relocated)
        self.assertEqual(manifest.status, "completed")
        self.assertIsNotNone(manifest.evidence)
        self.assertEqual(libraries, self.library)
        view = read_sketch(relocated, "S1")
        self.assertEqual(view["scope"], "sketch_view")
        self.assertEqual(view["manifest"]["status"], "completed")
        self.assertEqual([item["id"] for item in view["features"]], ["F1"])
        self.assertEqual([item["id"] for item in view["mechanisms"]], ["M1"])
        self.assertEqual(view["sketch"]["alternatives"][0]["choices"], {"F1": ["M2"]})
        self.assertEqual(len(libraries.sketches), 2)
        self.assertEqual(set(view["evidence"]["links"]), {"F1"})

    def test_explicit_alternative_changes_view_without_changing_package(self) -> None:
        report = self.report()
        previous = (report / "sketches.json").read_bytes()
        view = read_sketch(report, "S1", alternative=0)
        self.assertEqual(view["selected"]["choices"], {"F1": ["M2"]})
        self.assertEqual([item["id"] for item in view["mechanisms"]], ["M2"])
        self.assertEqual((report / "sketches.json").read_bytes(), previous)
        for invalid in (-1, 1, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                read_sketch(report, "S1", alternative=invalid)

    def test_global_gaps_remain_visible_for_a_usable_sketch(self) -> None:
        self.manifest = self.manifest.model_copy(update={"status": "partial", "gaps": (Issue(refs=(), description="第三视角失败"),)})
        report = self.report()
        view = read_sketch(report, "S1")
        self.assertEqual(view["manifest"]["status"], "partial")
        self.assertEqual(view["manifest"]["gaps"][0]["description"], "第三视角失败")

    def test_selected_alternative_loads_reason_and_condition_dependencies(self) -> None:
        sketch = self.library.sketches[0]
        option = sketch.alternatives[0]
        feature = self.library.features[1].model_copy(update={"description": "右下亮斑与 [[R1]] 关联"})
        relation = Relation(
            id="R1", participants=(Participant(ref="F1"), Participant(ref="F2")), description="两处亮斑可用 [[M3]] 协调", mechanism_refs=()
        )
        mechanisms = (
            *self.library.mechanisms,
            Mechanism(id="M3", name="协调", method="共享坐标"),
            Mechanism(id="M4", name="其他", method="局部坐标"),
        )
        unused = Alternative(choices={"F1": ("M1",)}, reason="另一个备选依赖 [[M4]]")
        for field in ("reason", "conditions"):
            with self.subTest(field=field):
                text = "需核对 [[F2]] 的外观条件"
                chosen = option.model_copy(update={field: (text,) if field == "conditions" else text})
                library = self.library.model_copy(
                    update={
                        "features": (self.library.features[0], feature),
                        "relations": (relation,),
                        "mechanisms": mechanisms,
                        "sketches": (sketch.model_copy(update={"alternatives": (chosen, unused)}),),
                    }
                )
                report = write_report_fixture(self.root / field, library, self.manifest, self.reference)
                before = {path.name: path.read_bytes() for path in report.iterdir()}
                self.assertEqual([item["id"] for item in read_sketch(report, "S1")["features"]], ["F1"])
                view = read_sketch(report, "S1", alternative=0)
                self.assertEqual([item["id"] for item in view["features"]], ["F1", "F2"])
                self.assertEqual([item["id"] for item in view["relations"]], ["R1"])
                self.assertEqual([item["id"] for item in view["mechanisms"]], ["M2", "M3"])
                self.assertEqual(view["selected"]["choices"], {"F1": ["M2"]})
                self.assertEqual({path.name: path.read_bytes() for path in report.iterdir()}, before)

    def test_reader_rejects_invalid_hash_and_public_issues(self) -> None:
        for index, manifest in enumerate(
            (
                self.manifest.model_copy(update={"gaps": (Issue(refs=(), description="整合未完成"),)}),
                self.manifest.model_copy(update={"open_questions": (Issue(refs=("missing",), description="无效引用"),)}),
                self.manifest.model_copy(update={"reference": ReferenceAsset(sha256="0" * 64)}),
            )
        ):
            with self.subTest(manifest=manifest):
                report = write_report_fixture(self.root / f"invalid-{index}", self.library, manifest, self.reference)
                with self.assertRaises(ValueError):
                    read_report_package(report)

    def test_reader_detects_modified_reference(self) -> None:
        report = self.report()
        (report / "reference.png").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            read_report_package(report)
        payload = json.loads((report / "manifest.json").read_text())
        self.assertEqual(payload["reference"]["sha256"], self.manifest.reference.sha256)
