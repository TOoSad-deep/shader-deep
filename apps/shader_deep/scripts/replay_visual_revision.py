"""离线重放已知反例. 仅从原始运行读图和标准, 不启动模型或渲染器."""

from __future__ import annotations

import json
import sys
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import RevisionPolicy, RevisionTarget
from shader_deep.imaging.visual_revision import RevisionEvidence, verify_revision

if TYPE_CHECKING:
    from collections.abc import Mapping

_APP = Path(__file__).resolve().parents[1]
_INDEX = _APP / "docs/work-items/evidence/repeated-instances-20261211/results.json"


def _checked(path: Path, digest: str) -> bytes:
    content = path.read_bytes()
    if sha256(content).hexdigest() != digest:
        msg = f"历史材料摘要不匹配: {path}"
        raise ValueError(msg)
    return content


def _spheres(path: Path) -> dict[str, PixelRegion]:
    frozen = json.loads(path.read_bytes())
    regions = {(r["dimension"], r["check"]): r["region"] for r in frozen["request"]["coverage"]["required_regions"]}
    return {
        entry["source_ref"]: PixelRegion.model_validate(regions[entry["dimension"], entry["check"]])
        for entry in frozen["checks"]
        if entry["source_ref"] in {"E2", "E3", "E4", "E5", "R1"}
    }


def _compare(
    reference: bytes,
    baseline: Path,
    parent: Path,
    candidate: Path,
    policy: RevisionPolicy | None = None,
) -> RevisionEvidence:
    data = verify_revision(
        reference=reference,
        baseline=baseline.read_bytes(),
        parent=parent.read_bytes(),
        candidate=candidate.read_bytes(),
        policy=policy,
        lock_images={},
        source_changed=parent.with_suffix(".glsl").read_bytes() != candidate.with_suffix(".glsl").read_bytes(),
    )
    if not data.modifiable:
        msg = f"无法重放 {candidate}: {data.reason}"
        raise ValueError(msg)
    return data


def _targets(regions: Mapping[str, PixelRegion]) -> tuple[RevisionTarget, ...]:
    return tuple(RevisionTarget(key=key, regions=(region,), reliable=True) for key, region in regions.items())


def replay() -> dict[str, RevisionEvidence]:
    """重算云图重复、楼后云局部回退、四球整组和蓝球单项的独立证据."""
    result = {}
    for case in json.loads(_INDEX.read_bytes())["cases"]:
        reference = _checked(_APP / case["reference"], case["reference_sha256"])
        first, second, last = [_APP / row["png"] for row in case["rounds"]]
        for row in case["rounds"]:
            _checked(_APP / row["png"], row["preview_sha256"])
            _checked(_APP / row["glsl"], row["code_sha256"])
        path = _APP / case["workflow"]
        workflow = json.loads(path.read_bytes())
        row = next(c for c in workflow["candidates"] if c["id"] == case["rounds"][1]["candidate"])
        width, height = case["canvas"]
        policy = RevisionPolicy(
            baseline_id=row["id"],
            native_id=row["native_id"],
            width=width,
            height=height,
            time=row["time"],
            editable=False,
            code_sha256=row["code_sha256"],
            preview_sha256=row["preview_sha256"],
            sketch_id=row["sketch_id"],
            planning_sha256=row["planning_sha256"],
            observation_sha256=row["observation_sha256"],
        )
        if case["case"] == "clouds":
            parent = first.with_name("candidate-002.png")
            result["clouds_duplicate"] = _compare(reference, parent, parent, first)
            left, top, right, bottom = case["rois"]["behind"]
            targets = _targets({"behind": PixelRegion(left=left, top=top, right=right, bottom=bottom)})
            policy = policy.model_copy(update={"targets": targets})
            result["clouds_first"] = _compare(reference, second, second, last.with_name("candidate-001.png"), policy)
            result["clouds_last"] = _compare(reference, second, last.with_name("candidate-002.png"), last, policy)
        elif case["case"] == "spheres":
            members = _spheres(path.parent / workflow["frozen_criteria_path"])
            policy = policy.model_copy(update={"targets": _targets(members)})
            result["spheres_members"] = _compare(reference, second, second, last, policy)
            blue = policy.model_copy(update={"targets": _targets({"E5": members["E5"]})})
            result["spheres_blue_only"] = _compare(reference, second, second, last, blue)
    return result


if __name__ == "__main__":
    json.dump({key: value.model_dump(mode="json") for key, value in replay().items()}, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
