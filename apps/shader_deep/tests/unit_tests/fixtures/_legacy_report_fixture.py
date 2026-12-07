"""读取冻结五库样本, 并为读侧测试构造可变的报告副本."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.infrastructure.storage.report_evidence import EvidenceAsset
from shader_deep.infrastructure.storage.report_package import read_report_package

if TYPE_CHECKING:
    from shader_deep.domain.five_libraries import FiveLibraries
    from shader_deep.infrastructure.storage.report_evidence import ReportEvidence
    from shader_deep.infrastructure.storage.report_package import ReportManifest

FIVE_LIBRARY_REPORT = Path(__file__).with_name("five_libraries_v1")


def package_libraries() -> FiveLibraries:
    return read_report_package(FIVE_LIBRARY_REPORT)[1]


def write_report_fixture(
    directory: Path,
    libraries: FiveLibraries,
    manifest: ReportManifest,
    reference: bytes,
    *,
    evidence: ReportEvidence | None = None,
    evidence_assets: dict[str, bytes] | None = None,
) -> Path:
    directory.mkdir(parents=True)
    if evidence is not None:
        data = (json.dumps(evidence.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n").encode()
        declaration = EvidenceAsset(path="evidence.json", sha256=hashlib.sha256(data).hexdigest())
        (directory / declaration.path).write_bytes(data)
        manifest = manifest.model_copy(update={"evidence": declaration})
    for name, content in (evidence_assets or {}).items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for name, items in libraries.model_dump(mode="json", exclude_none=True).items():
        (directory / f"{name}.json").write_text(json.dumps(items, ensure_ascii=False))
    (directory / "manifest.json").write_text(manifest.model_dump_json(exclude_none=True))
    (directory / "reference.png").write_bytes(reference)
    (directory / "README.md").write_text("# 历史五库测试报告\n")
    return directory
