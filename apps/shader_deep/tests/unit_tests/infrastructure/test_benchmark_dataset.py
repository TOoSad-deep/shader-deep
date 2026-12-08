from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from shader_deep.infrastructure.storage.benchmark_dataset import build_agent_input, read_benchmark_dataset

APP_ROOT = Path(__file__).resolve().parents[3]
V0_DATASET_DIR = APP_ROOT / "benchmarks" / "shader_effects_v0"


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_temp_dataset(root: Path, *, asset_rel: str = "media/c1.png", sha_override: str | None = None) -> Path:
    asset_root = root / "media_root"
    image_path = asset_root / asset_rel
    image_path.parent.mkdir(parents=True, exist_ok=True)
    content = b"fake-png-bytes"
    image_path.write_bytes(content)
    oracle_path = asset_root / "references" / "c1.frag"
    oracle_path.parent.mkdir(parents=True, exist_ok=True)
    oracle_path.write_text("void mainImage(out vec4 c, in vec2 u){c=vec4(1.);}", encoding="utf-8")

    dataset_dir = root / "bench"
    _write_json(
        dataset_dir / "dataset.json",
        {
            "schema_version": "shader_benchmark_v1",
            "dataset_id": "temp_bench",
            "version": "0.1.0",
            "purpose": "临时测试集",
            "asset_root": "../media_root",
            "assets_file": "assets.json",
            "task_files": ["tasks/c1.json"],
            "suite_files": ["suites/smoke.json"],
        },
    )
    _write_json(
        dataset_dir / "assets.json",
        {
            "assets": [
                {
                    "id": "C1-01",
                    "title": "示例色场",
                    "media_type": "image",
                    "path": asset_rel,
                    "sha256": sha_override or hashlib.sha256(content).hexdigest(),
                    "width": 640,
                    "height": 360,
                    "scope": "whole_image",
                    "provenance": "测试夹具",
                    "oracle_glsl_path": "references/c1.frag",
                    "oracle_glsl_sha256": hashlib.sha256(oracle_path.read_bytes()).hexdigest(),
                }
            ]
        },
    )
    _write_json(
        dataset_dir / "tasks" / "c1.json",
        {
            "tasks": [
                {
                    "id": "T-C1-01",
                    "asset_id": "C1-01",
                    "primary_category": "C1",
                    "complexity": "S1",
                    "eval_mode": "appearance",
                    "generation_prompt": "复现柔和渐变背景",
                    "acceptance": {
                        "review_scope": "scene",
                        "focus": "比较色彩分布",
                        "must_have_checks": ["主色匹配"],
                    },
                }
            ]
        },
    )
    _write_json(
        dataset_dir / "suites" / "smoke.json",
        {"id": "smoke", "title": "烟雾", "description": "单题测试", "task_ids": ["T-C1-01"]},
    )
    return dataset_dir


class BenchmarkDatasetStorageTests(unittest.TestCase):
    def test_reads_valid_dataset_and_strips_oracle_from_agent_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dataset_dir = _build_temp_dataset(Path(tmp))
            loaded = read_benchmark_dataset(dataset_dir, verify_files=True, verify_sha256=True)
            agent_input = build_agent_input(loaded, "T-C1-01")
            self.assertEqual(agent_input.task_id, "T-C1-01")
            self.assertTrue(agent_input.reference_image_path.endswith("media/c1.png"))
            self.assertNotIn("oracle_glsl_path", agent_input.model_dump())
            self.assertNotIn("acceptance", agent_input.model_dump())

    def test_rejects_sha256_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dataset_dir = _build_temp_dataset(Path(tmp), sha_override="0" * 64)
            with self.assertRaisesRegex(ValueError, "素材摘要不一致"):
                read_benchmark_dataset(dataset_dir, verify_files=True, verify_sha256=True)

    def test_rejects_asset_path_inside_references_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dataset_dir = _build_temp_dataset(Path(tmp), asset_rel="references/leaked.png")
            with self.assertRaisesRegex(ValueError, "真值隔离目录"):
                read_benchmark_dataset(dataset_dir, verify_files=True)

    def test_agent_input_rejects_remapped_reference_and_alias_to_oracle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_dir = _build_temp_dataset(root, asset_rel="references/remapped.png")
            assets = root / "media_root"
            reference = assets / "references" / "remapped.png"
            public = assets / "media" / "remapped.png"
            public.parent.mkdir(exist_ok=True)
            reference.rename(public)
            reference.symlink_to(public)
            loaded = read_benchmark_dataset(dataset_dir, verify_files=False)
            with self.assertRaisesRegex(ValueError, "真值隔离目录"):
                build_agent_input(loaded, "T-C1-01")

            manifest = dataset_dir / "assets.json"
            data = json.loads(manifest.read_bytes())
            data["assets"][0]["path"] = "media/oracle.png"
            manifest.write_text(json.dumps(data), encoding="utf-8")
            (assets / "media" / "oracle.png").symlink_to(assets / "references" / "c1.frag")
            loaded = read_benchmark_dataset(dataset_dir, verify_files=False)
            with self.assertRaisesRegex(ValueError, "真值隔离目录"):
                build_agent_input(loaded, "T-C1-01")

    def test_shader_effects_v0_manifest_and_optional_media_integrity(self) -> None:
        loaded = read_benchmark_dataset(V0_DATASET_DIR, verify_files=False)
        self.assertEqual(len(loaded.dataset.assets), 93)
        self.assertEqual(len(loaded.dataset.tasks), 26)
        self.assertEqual(len(loaded.dataset.suite_tasks("smoke")), 7)
        self.assertEqual(len(loaded.dataset.suite_tasks("core")), 26)
        if loaded.asset_root.is_dir():
            verified = read_benchmark_dataset(V0_DATASET_DIR, verify_files=True, verify_sha256=True)
            agent_input = build_agent_input(verified, "T-C5-13")
            self.assertEqual(len(agent_input.uniform_specs), 1)
            self.assertEqual(agent_input.uniform_specs[0].name, "lightShiftX")
