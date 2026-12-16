"""生成的固定渲染条件与尝试额度."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.domain.local_probe import LocalProbeBinding

WORKFLOW_SCENE_ATTEMPTS = 64
DEFAULT_GENERATION_ATTEMPTS = 3
RenderFrameOverrides = tuple[int | None, int | None, float | None]


@dataclass(frozen=True, kw_only=True)
class GenerationHandoff:
    """由调用方在生成之前固定的交接身份. 对照时每侧各有一份."""

    workflow_id: str
    operation_id: str
    criteria_sha256: str | None
    reference_sha256: str
    observation_sha256: str
    planning_sha256: str
    sketch_id: str
    alternative_index: int | None
    frame: tuple[int, int, float]
    local: bool


@dataclass(frozen=True, kw_only=True)
class GenerationOptions:
    """单次生成运行的渲染条件和预算.

    Attributes:
        width: 每个候选的固定渲染宽度.
        height: 每个候选的固定渲染高度.
        time: 固定传给 iTime 的秒数.
        max_attempts: 最多提交多少个渲染候选, 失败也计数.
        output_dir: 运行目录的父目录, 未提供时使用当前目录下的 runs.
        visual_memory: 显式启用单任务视觉材料索引与按需回看.
        max_model_calls: 独立模型轮次上限, 未指定时按是否启用记忆解析.
        optimize_parameters: 启用参数化候选和受限数值优化工具.
        vista_root: 调用方绑定的本工作流 VISTA 图库, 供生成按记录名回看历史结果.
        scoped_refinements: 工作流整图有成功基线后, 仅允许定向源码补丁或参数优化.
        verify_revisions: 整图小步修订核对实际变化和保护. 历史工作流关闭以保持原资格规则.
        handoffs: 正式工作流或对照按选择顺序传入的交接身份, 独立单稿可省略.
    """

    width: int = 512
    height: int = 512
    time: float = 0.0
    max_attempts: int = DEFAULT_GENERATION_ATTEMPTS
    output_dir: Path | None = None
    visual_memory: bool = False
    max_model_calls: int | None = None
    optimize_parameters: bool = False
    vista_root: Path | None = None
    scoped_refinements: bool = False
    verify_revisions: bool = True
    handoffs: tuple[GenerationHandoff, ...] = ()

    @property
    def frame(self) -> tuple[int, int, float]:
        """返回一次执行中所有候选共用的画布和时刻."""
        return self.width, self.height, self.time

    @property
    def resolved_max_model_calls(self) -> int:
        """返回实际模型预算, 保留未启用记忆时的既有默认行为."""
        if self.max_model_calls is not None:
            return self.max_model_calls
        return 12 if self.visual_memory else self.max_attempts + 2

    def __post_init__(self) -> None:
        """在启动模型或浏览器前检查预算与渲染条件."""
        # dataclass 初始化后自动调用; 尽早拒绝无效配置, 避免发起无意义的模型请求.
        # bool 是 int 的子类, 因此必须单独排除 True/False 作为尺寸或次数.
        for name in ("width", "height", "max_attempts"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                msg = f"{name} must be a positive integer"
                raise ValueError(msg)
        if isinstance(self.time, bool) or not isinstance(self.time, (int, float)) or not math.isfinite(self.time):
            msg = "time must be a finite number of seconds"
            raise ValueError(msg)
        for name in ("visual_memory", "optimize_parameters", "scoped_refinements", "verify_revisions"):
            if not isinstance(getattr(self, name), bool):
                msg = f"{name} must be a boolean"
                raise TypeError(msg)
        value = self.max_model_calls
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            msg = "max_model_calls must be a positive integer"
            raise ValueError(msg)


def resolve_planning_options(
    planned: tuple[int, int, float],
    options: GenerationOptions | None,
    probe: LocalProbeBinding | None = None,
    *,
    frame_overrides: RenderFrameOverrides | None = None,
) -> GenerationOptions:
    """解析正式方案的默认条件, 并校验局部试验的固定帧和额度."""
    frame = planned if probe is None else (probe.width, probe.height, probe.time)
    width, height, time = frame
    actual = options or GenerationOptions(
        width=width,
        height=height,
        time=time,
        max_attempts=DEFAULT_GENERATION_ATTEMPTS if probe is None else probe.max_attempts,
        optimize_parameters=True,
    )
    if frame_overrides is not None:
        requested_width, requested_height, requested_time = frame_overrides
        actual = replace(
            actual,
            width=width if requested_width is None else requested_width,
            height=height if requested_height is None else requested_height,
            time=time if requested_time is None else requested_time,
        )
    if probe is not None and (actual.frame != frame or actual.max_attempts > probe.max_attempts):
        msg = "局部渲染条件与尝试预算必须遵守已冻结的试验绑定"
        raise ValueError(msg)
    return actual
