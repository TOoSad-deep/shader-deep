"""用来源处生成的规范摘要绑定选稿回执, 与可编辑的运行快照分开交接."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.infrastructure.storage.review_package import review_png_size
from shader_deep.infrastructure.storage.snapshots import write_snapshot

if TYPE_CHECKING:
    from shader_deep.domain.generation_options import GenerationHandoff
    from shader_deep.domain.tasks import CandidateRecord
    from shader_deep.domain.visual_revision import RevisionPolicy


def receipt_digest(payload: object) -> str:
    """对原始回执的全部字段计算稳定摘要, 包括未知扩展字段."""
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def parent_artifacts(directory: Path, record: CandidateRecord, identity: dict[str, str | None]) -> dict[str, object]:
    """保存本次生成内直接父版相对路径和渲染时已核实的原件身份."""
    paths = {
        "code_sha256": record.code_path,
        "preview_sha256": record.preview_path,
        "render_record_sha256": record.render_record_path,
    }
    return {
        "id": record.id,
        "paths": {key: Path(path).resolve().relative_to(directory.resolve()).as_posix() for key, path in paths.items() if path is not None},
        "identity": identity,
    }


def seal_receipt(
    directory: Path,
    record: dict[str, object],
    policy: RevisionPolicy | None,
    *,
    parents: tuple[dict[str, object], ...] = (),
    provenance: object = None,
) -> tuple[dict[str, object], str]:
    """在生成或寻优返回前发布按摘要寻址的原件, 调用方单独传递内存摘要."""
    payload = {
        **record,
        "receipt_version": "round3/A13/v2" if "generation" in record else "round3/A13/v1",
        "run_id": directory.name,
        "policy_sha256": receipt_digest(policy.model_dump(mode="json")) if policy else None,
        "external_baseline": policy.model_dump(mode="json", include={"baseline_id", "code_sha256", "preview_sha256", "render_record_sha256", "time"})
        if policy
        else None,
        "parents": list(parents),
        "provenance": provenance,
    }
    digest = receipt_digest(payload)
    path = directory / f"receipt-{digest}.json"
    if not path.exists():
        write_snapshot(path, payload)
    if receipt_digest(json.loads(path.read_bytes())) != digest:
        msg = "选稿原始回执与来源摘要不一致"
        raise ValueError(msg)
    return payload, digest


def _asset(directory: Path, relative: str) -> Path:
    path = directory / relative
    if Path(relative).is_absolute() or not path.resolve().is_relative_to(directory.resolve()):
        msg = "回执来源超出生成目录"
        raise ValueError(msg)
    return path


def _parents(directory: Path, record: dict[str, object]) -> dict[str, tuple[str, bytes]]:
    parents = {}
    rows = record.get("parents")
    if not isinstance(rows, list):
        msg = "选稿回执缺少父版来源"
        raise TypeError(msg)
    for row in rows:
        paths, identity = row["paths"], row["identity"]
        materials = {key: _asset(directory, value).read_bytes() for key, value in paths.items()}
        hashes = {key: hashlib.sha256(data).hexdigest() for key, data in materials.items()}
        if hashes != {key: value for key, value in identity.items() if value is not None}:
            msg = "选稿父版源码、预览或实参被替换"
            raise ValueError(msg)
        parents[row["id"]] = (hashes["code_sha256"], materials["preview_sha256"])
    return parents


def read_sealed(directory: Path, identity: str, digest: str | None) -> dict[str, object]:
    """拒绝只改运行快照或同时改写原件的替换, 不用磁盘首次读取值作为凭据."""
    if not digest:
        msg = "缺少选稿来源摘要, 原件只能查阅"
        raise ValueError(msg)
    try:
        original = json.loads(_asset(directory, f"receipt-{digest}.json").read_bytes())
        snapshot = json.loads(_asset(directory, "run.json").read_bytes())
        current = snapshot["revision_evidence"][identity]
        provenance = current.get("provenance") if isinstance(current, dict) else None
        if (
            isinstance(provenance, dict)
            and "frame" in provenance
            and provenance["frame"] != [snapshot["render"][key] for key in ("width", "height", "time")]
        ):
            msg = "实际渲染条件与选稿时不一致"
            raise ValueError(msg)
        if (
            receipt_digest(original) == digest
            and receipt_digest(current) == digest
            and original["candidate_id"] == identity
            and original["receipt_version"] == ("round3/A13/v2" if "generation" in original else "round3/A13/v1")
            and original["run_id"] == directory.name
        ):
            return original
    except (KeyError, TypeError) as exc:
        msg = "选稿原件或当前回执缺项"
        raise ValueError(msg) from exc
    msg = "选稿回执与来源封存不一致"
    raise ValueError(msg)


def verify_diagnostics(directory: Path, digest: object) -> None:
    """数值修订及历史回读必须保留原始评分、目标与生效的选择."""
    if receipt_digest(json.loads(_asset(directory, "revision.json").read_bytes())) != digest:
        msg = "数值修订诊断与来源摘要不一致"
        raise ValueError(msg)


def verify_receipt_sources(directory: Path, record: dict[str, object]) -> dict[str, tuple[str, bytes]]:
    """复核原始父版、评分文件与路径, 返回已经核对的直接父稿材料."""
    provenance = record.get("provenance")
    if isinstance(provenance, dict) and "diagnostics_sha256" in provenance:
        verify_diagnostics(directory, provenance["diagnostics_sha256"])
    if (
        isinstance(provenance, dict)
        and "optimization_files" in provenance
        and provenance["optimization_files"]
        != {path.name: hashlib.sha256(_asset(directory, path.name).read_bytes()).hexdigest() for path in directory.glob("optimization-*.json")}
    ):
        msg = "寻优目标或评分来源与选稿时不一致"
        raise ValueError(msg)
    return _parents(directory, record)


def verify_generation_source(receipt: dict[str, object], expected: GenerationHandoff) -> None:
    """对照调用方原先的授权, 同时复核实际参与差分的参考字节和渲染帧."""
    digests = receipt.get("digests")
    provenance = receipt.get("provenance")
    if (
        receipt_digest(receipt.get("generation")) != receipt_digest(asdict(expected))
        or not isinstance(digests, dict)
        or digests.get("reference") != expected.reference_sha256
        or digests.get("candidate") != receipt.get("preview_sha256")
        or not isinstance(provenance, dict)
        or provenance.get("frame") != list(expected.frame)
    ):
        msg = "选稿来源与冻结的参考、帧、观察、规划选择、标准或操作不一致"
        raise ValueError(msg)


def _verify_frame(candidate: CandidateRecord, expected: GenerationHandoff) -> None:
    if not candidate.preview_path or review_png_size(Path(candidate.preview_path).read_bytes()) != expected.frame[:2]:
        msg = "选稿预览的实际尺寸与授权帧不一致"
        raise ValueError(msg)
    if candidate.render_record_path:
        read_candidate_parameters(
            Path(candidate.render_record_path), Path(candidate.code_path), Path(candidate.preview_path), expected_time=expected.frame[2]
        )


def verify_handoff(directory: Path, candidate: CandidateRecord, digest: str | None, *, expected: GenerationHandoff | None = None) -> None:
    """在交给归档、评审之前核对来源, 防止被替换的文件先进入其他制品."""
    receipt = read_sealed(directory, candidate.id, digest)
    verify_receipt_sources(directory, receipt)
    if expected is not None:
        verify_generation_source(receipt, expected)
    for name, path in (
        ("code_sha256", candidate.code_path),
        ("preview_sha256", candidate.preview_path),
        ("render_record_sha256", candidate.render_record_path),
    ):
        actual = None
        if path is not None:
            source = Path(path).resolve()
            source.relative_to(directory.resolve())
            actual = hashlib.sha256(source.read_bytes()).hexdigest()
        if receipt.get(name) != actual:
            msg = "生成交接时源码、实际参数或预览与选稿不一致"
            raise ValueError(msg)
    if expected is not None:
        _verify_frame(candidate, expected)
