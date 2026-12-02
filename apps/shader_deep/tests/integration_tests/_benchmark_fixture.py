"""为浏览器评测流程提供可随干净检出运行的微型题库."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from PIL import Image

from shader_deep.web.bench_data import BenchData
from tests.unit_tests.infrastructure.test_benchmark_dataset import _build_temp_dataset

if TYPE_CHECKING:
    from pathlib import Path


def benchmark_fixture(root: Path) -> BenchData:
    """使用生成的参考图和三个类别覆盖题目搜索、判分和重跑."""
    directory = _build_temp_dataset(root)
    image_path = root / "media_root" / "media" / "c1.png"
    with Image.new("RGB", (8, 8), (35, 76, 123)) as image:
        image.save(image_path)
    assets_path = directory / "assets.json"
    assets = json.loads(assets_path.read_bytes())
    assets["assets"][0].update(sha256=hashlib.sha256(image_path.read_bytes()).hexdigest(), width=8, height=8)
    assets_path.write_text(json.dumps(assets), encoding="utf-8")

    tasks_path = directory / "tasks" / "c1.json"
    task = json.loads(tasks_path.read_bytes())["tasks"][0]
    tasks = [task, {**task, "id": "T-C6-13", "primary_category": "C6"}, {**task, "id": "T-C7-R01", "primary_category": "C7"}]
    tasks_path.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
    return BenchData(directory)
