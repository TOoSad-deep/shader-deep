"""证据的固定字节、像素语义与包内路径校验, 不依赖旧执行协议."""

from __future__ import annotations

import base64
import hashlib
import io
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Literal
from unittest import TestCase

from PIL import Image

from shader_deep.agents.analysis.observations import ReferenceObservations
from shader_deep.domain.evidence import ImageRegion, MeasurementRecord, MeasurementRequest, MeasurementSpec
from shader_deep.domain.five_libraries import ExplorationSubmission
from shader_deep.infrastructure.llm.messages import _message
from shader_deep.infrastructure.storage.report_evidence import ReportEvidence
from shader_deep.infrastructure.storage.report_package import read_report_package
from tests.unit_tests.domain.test_five_libraries import report
from tests.unit_tests.fixtures._legacy_report_fixture import FIVE_LIBRARY_REPORT, write_report_fixture


class ReportEvidenceTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reference = (FIVE_LIBRARY_REPORT / "reference.png").read_bytes()
        self.manifest, self.library = read_report_package(FIVE_LIBRARY_REPORT)
        self.crop = ReportEvidence.model_validate_json((FIVE_LIBRARY_REPORT / "evidence.json").read_bytes())
        self.assets = {asset.path: (FIVE_LIBRARY_REPORT / asset.path).read_bytes() for asset in self.crop.assets}
        self.url = "data:image/png;base64," + base64.b64encode(self.reference).decode()
        self.worker = ReferenceObservations(self.url, self.root / "observations", "explorer-1", 3)

    def _record(self, kind: Literal["crop", "region_stats", "line_profile"]) -> MeasurementRecord:
        record, _ = self.worker.measurements.measure(
            MeasurementRequest(question="观察", measurement=MeasurementSpec(kind=kind, region=ImageRegion(left=2, top=3, right=10, bottom=12)))
        )
        return record

    def test_presented_bytes_survive_source_change_and_cleanup(self) -> None:
        record = self._record("crop")
        if record.artifact_path is None:
            self.fail("缺少裁剪")
        path = Path(record.artifact_path)
        original = path.read_bytes()
        self.worker.mark_presented([self.worker.context(_message({}, self.url))])
        path.write_bytes(b"changed after presentation")
        value = ExplorationSubmission.model_validate({**report().model_dump(mode="json"), "evidence_links": {"F1": [record.id]}})
        materials = self.worker.snapshot(value)
        shutil.rmtree(self.worker.measurements.directory)
        self.assertEqual(base64.b64decode(materials["asset_contents"][str(path)]), original)

    def _read(self, evidence: ReportEvidence, assets: dict[str, bytes], name: str) -> None:
        report_path = write_report_fixture(self.root / name, self.library, self.manifest, self.reference, evidence=evidence, evidence_assets=assets)
        read_report_package(report_path)

    def test_crop_requires_png_and_exact_reference_region(self) -> None:
        packed = self.crop
        missing = packed.model_copy(update={"records": (replace(packed.records[0], artifact_path=None),), "assets": ()})
        with self.assertRaisesRegex(ValueError, "缺少实际图像"):
            self._read(missing, {}, "missing")
        for name, size in (("wrong-size", (1, 1)), ("wrong-pixels", (16, 14))):
            with Image.new("RGBA", size, "red") as image:
                stream = io.BytesIO()
                image.save(stream, format="PNG")
            data = stream.getvalue()
            asset = packed.assets[0].model_copy(update={"sha256": hashlib.sha256(data).hexdigest()})
            invalid = packed.model_copy(update={"assets": (asset,)})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "原图区域"):
                self._read(invalid, {asset.path: data}, name)
        data = b"not a PNG"
        asset = packed.assets[0].model_copy(update={"sha256": hashlib.sha256(data).hexdigest()})
        with self.assertRaisesRegex(ValueError, "无法解码"):
            self._read(packed.model_copy(update={"assets": (asset,)}), {asset.path: data}, "not-png")

    def test_statistics_require_finite_results_and_correct_semantics(self) -> None:
        record = self._record("region_stats")
        packed = self.crop.model_copy(update={"records": (record,), "assets": (), "links": {"F1": (record.id,)}})
        self._read(packed, {}, "valid-stats")
        for name, changes in (
            ("missing", {"mean_rgb": None}),
            ("nan", {"mean_luma": float("nan")}),
            ("wrong-alpha", {"alpha_policy": "raw"}),
            ("wrong-count", {"samples_per_value": 1}),
        ):
            invalid = packed.model_copy(update={"records": (replace(packed.records[0], **changes),)})
            with self.subTest(name=name), self.assertRaises(ValueError):
                self._read(invalid, {}, name)

    def test_measurement_kinds_reject_foreign_fields_and_invalid_profile_digest(self) -> None:
        packed = self.crop
        crop = packed.records[0]
        stats = replace(self._record("region_stats"), id=crop.id)
        profile = replace(self._record("line_profile"), id=crop.id)
        digest = profile.profile_digest
        if digest is None:
            self.fail("缺少剖面摘要")
        for name, record in (
            ("stats-profile", replace(stats, profile=(float("nan"),))),
            ("stats-digest", replace(stats, profile_digest=digest)),
            ("profile-rgb", replace(profile, mean_rgb=(1.0, 2.0, 3.0))),
            ("profile-luma", replace(profile, mean_luma=float("inf"))),
            ("profile-digest-nan", replace(profile, profile_digest=replace(digest, minimum_contrast=float("nan")))),
            ("profile-digest-point", replace(profile, profile_digest=replace(digest, samples=(replace(digest.samples[0], value=float("inf")),)))),
            ("crop-digest", replace(crop, profile_digest=digest)),
        ):
            is_crop = record.spec.kind == "crop"
            invalid = packed.model_copy(update={"records": (record,), "assets": packed.assets if is_crop else ()})
            with self.subTest(name=name), self.assertRaises(ValueError):
                self._read(invalid, self.assets if is_crop else {}, name)
        valid = packed.model_copy(update={"records": (profile,), "assets": ()})
        self._read(valid, {}, "valid-profile")
