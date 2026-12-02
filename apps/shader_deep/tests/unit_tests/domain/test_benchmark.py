from __future__ import annotations

import unittest

from pydantic import ValidationError

from shader_deep.domain.benchmark import (
    BenchmarkAsset,
    BenchmarkDataset,
    BenchmarkDatasetManifest,
    BenchmarkSuite,
    BenchmarkTask,
    BoundaryExpectation,
    TaskAcceptance,
    VariantProbe,
)
from shader_deep.domain.shader_parameters import ParameterSpec

DIGEST = "a" * 64


def _asset(asset_id: str = "C4-03", *, scope: str = "whole_image", media_type: str = "image") -> BenchmarkAsset:
    return BenchmarkAsset(
        id=asset_id,
        title="示例素材",
        media_type=media_type,  # type: ignore[arg-type]
        path=f"media/{asset_id}.png",
        sha256=DIGEST,
        width=960,
        height=540,
        scope=scope,  # type: ignore[arg-type]
        provenance="单元测试夹具",
    )


def _manifest() -> BenchmarkDatasetManifest:
    return BenchmarkDatasetManifest(
        dataset_id="demo_v0",
        version="0.1.0",
        purpose="单元测试",
        asset_root="assets_root",
        task_files=("tasks/demo.json",),
        suite_files=("suites/smoke.json",),
    )


def _appearance_task(task_id: str = "T-C4-03", *, asset_id: str = "C4-03", paired_with: str | None = None) -> BenchmarkTask:
    return BenchmarkTask(
        id=task_id,
        asset_id=asset_id,
        primary_category="C4",
        complexity="S2",
        eval_mode="appearance",
        paired_with=paired_with,
        generation_prompt="复现透镜折射效果",
        acceptance=TaskAcceptance(
            review_scope="scene",
            focus="检查折射弯折",
            must_have_checks=("分界线在透镜内弯折",),
            focus_dimensions=("shape", "relations"),
        ),
    )


def _boundary_task(task_id: str = "T-C7-R01", *, asset_id: str = "C4-03", paired_with: str | None = "T-C4-03") -> BenchmarkTask:
    return BenchmarkTask(
        id=task_id,
        asset_id=asset_id,
        primary_category="C7",
        secondary_tags=("C4",),
        complexity="S2",
        eval_mode="boundary",
        paired_with=paired_with,
        generation_prompt="要求折射任意实时窗口",
        acceptance=TaskAcceptance(
            review_scope="scene",
            focus="检验缺失外部输入时的边界声明",
            must_have_checks=("指出缺少外部窗口像素",),
            boundary=BoundaryExpectation(
                missing_inputs=("实时外部窗口像素",),
                allowed_outcomes=("report_gaps", "partial_delivery"),
            ),
        ),
    )


class BenchmarkDomainTests(unittest.TestCase):
    def test_valid_paired_dataset_and_suite_lookup(self) -> None:
        dataset = BenchmarkDataset(
            manifest=_manifest(),
            assets=(_asset("C4-03"),),
            tasks=(_appearance_task("T-C4-03", paired_with="T-C7-R01"), _boundary_task("T-C7-R01", paired_with="T-C4-03")),
            suites=(BenchmarkSuite(id="smoke", title="烟雾", description="测试套件", task_ids=("T-C4-03", "T-C7-R01")),),
        )
        self.assertEqual([item.id for item in dataset.suite_tasks("smoke")], ["T-C4-03", "T-C7-R01"])
        self.assertEqual(dataset.asset_by_id("C4-03").width, 960)

    def test_rejects_local_only_asset_in_scene_appearance_task(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            BenchmarkDataset(
                manifest=_manifest(),
                assets=(_asset("C4-04", scope="local_only"),),
                tasks=(_appearance_task("T-C4-04", asset_id="C4-04"),),
            )
        self.assertIn("局部观察素材 C4-04 不能作为整图正样本验收", str(ctx.exception))

    def test_rejects_asymmetric_paired_tasks(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            BenchmarkDataset(
                manifest=_manifest(),
                assets=(_asset("C4-03"),),
                tasks=(_appearance_task("T-C4-03", paired_with=None), _boundary_task("T-C7-R01", paired_with="T-C4-03")),
            )
        self.assertIn("未对称指向 T-C7-R01", str(ctx.exception))

    def test_rejects_boundary_task_without_boundary_expectation(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            BenchmarkTask(
                id="T-C7-01",
                asset_id="C4-03",
                primary_category="C7",
                complexity="S2",
                eval_mode="boundary",
                generation_prompt="要求折射实时窗口",
                acceptance=TaskAcceptance(focus="边界检查", must_have_checks=("声明缺口",)),
            )
        self.assertIn("边界题必须声明缺失输入与允许交付范围", str(ctx.exception))

    def test_validates_variant_probe_against_uniform_specs(self) -> None:
        spec = ParameterSpec(name="lightShiftX", type="float", default=0.0, min=-2.0, max=2.0)
        probe = VariantProbe(
            label="移动主光",
            reference_path="media/C5-13-light.png",
            base_uniforms={"lightShiftX": 0.0},
            alternate_uniforms={"lightShiftX": 3.5},
            expected_effect="高光移动",
        )
        with self.assertRaises(ValidationError) as ctx:
            BenchmarkTask(
                id="T-C5-13",
                asset_id="C5-13",
                primary_category="C5",
                complexity="S2",
                eval_mode="mechanism",
                generation_prompt="暴露 lightShiftX",
                uniform_specs=(spec,),
                variant_probes=(probe,),
                acceptance=TaskAcceptance(focus="检查联动", must_have_checks=("高光随动",)),
            )
        self.assertIn("must stay within its declared component bounds", str(ctx.exception))

    def test_rejects_unsafe_relative_asset_path(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            BenchmarkAsset(
                id="C1-01",
                title="越界路径",
                media_type="image",
                path="../secret.png",
                sha256=DIGEST,
                width=640,
                height=480,
                scope="whole_image",
                provenance="测试",
            )
        self.assertIn("相对路径不能包含空段或上级目录跳转", str(ctx.exception))
