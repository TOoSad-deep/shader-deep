"""核对预先明确且可由已链接的渲染参数表证明的结构变化."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

from shader_deep.domain.shader_parameters import ParameterSpec, bake_uniforms

if TYPE_CHECKING:
    from shader_deep.domain.visual_revision import RevisionPolicy


def require_extraction(policy: RevisionPolicy, before: tuple[ParameterSpec, ...], *, enabled: bool, source: str) -> None:
    """在使用模型或渲染额度前确认可在当前基线上新增指定的外置参数."""
    if policy.intent != "structure_only":
        return
    if not policy.editable or not enabled:
        msg = "提取参数需要可核实的同帧起点, 且须提前启用外置参数模式"
        raise ValueError(msg)
    if not policy.structure_purpose or not policy.structure_purpose.startswith("extract_uniform:"):
        msg = "仅支持预先声明的 extract_uniform:<name> 结构目的"
        raise ValueError(msg)
    bake_uniforms(source, before)
    name = policy.structure_purpose.removeprefix("extract_uniform:")
    # 复用渲染参数合同校验标识符和保留前缀. 这里只验证名称, 不据此假设参数类型.
    ParameterSpec(name=name, type="float", default=0.0, min=0.0, max=1.0)
    if name in _KEYWORDS or any(item.name == name for item in before):
        msg = f"参数名 {name} 为 GLSL 保留字或已在起点声明"
        raise ValueError(msg)


_RESERVED_WORDS = """
attribute const uniform varying buffer shared coherent volatile restrict readonly writeonly atomic_uint
layout centroid flat smooth noperspective patch sample invariant precise break continue do for while switch
case default if else subroutine in out inout float double int void bool true false uint lowp mediump highp
precision discard return struct asm class union enum typedef template this resource goto inline noinline
public static extern external interface long short half fixed unsigned superp input output common partition
active filter sizeof cast namespace using row_major main mainImage
"""
_KEYWORDS = (
    frozenset(_RESERVED_WORDS.split())
    | {f"{prefix}vec{dim}" for prefix in ("", "i", "b", "u", "d", "h", "f") for dim in "234"}
    | {f"{prefix}mat{dim}{suffix}" for prefix in ("", "d") for dim in "234" for suffix in ("", "x2", "x3", "x4")}
    | {
        f"{prefix}{kind}{suffix}"
        for prefix in ("", "i", "u")
        for kind in ("sampler", "image")
        for suffix in (
            "1D",
            "2D",
            "3D",
            "Cube",
            "2DRect",
            "Buffer",
            "2DArray",
            "CubeArray",
            "2DShadow",
            "CubeShadow",
            "2DArrayShadow",
            "2DMS",
            "2DMSArray",
        )
    }
)


def verified_extraction(policy: RevisionPolicy, before: tuple[ParameterSpec, ...], after: tuple[ParameterSpec, ...]) -> bool:
    """验证指定名称的可调 uniform 确为新增, 不据此声称调整后的视觉效果.

    Args:
        policy: 试改前已冻结的结构目的, 支持 extract_uniform:<name>.
        before: 已评起点的实际参数声明.
        after: 新稿渲染器检查活跃性、类型和有效赋值后保存的参数声明.

    Returns:
        已声明的参数新增且取值区间存在变化空间. 当前帧等价和硬锁另行验证.
    """
    prefix = "extract_uniform:"
    if policy.intent != "structure_only" or not policy.structure_purpose or not policy.structure_purpose.startswith(prefix):
        return False
    name = policy.structure_purpose.removeprefix(prefix)
    if any(spec.name == name for spec in before):
        return False
    return any(spec.name == name and _tunable(spec) for spec in after)


def _tunable(spec: ParameterSpec) -> bool:
    # Python 双精度中不同的上下界写入 WebGL float 后可能完全一致.
    lower = spec.min if isinstance(spec.min, tuple) else (spec.min,)
    upper = spec.max if isinstance(spec.max, tuple) else (spec.max,)
    return any(
        struct.unpack("f", struct.pack("f", low))[0] != struct.unpack("f", struct.pack("f", high))[0] for low, high in zip(lower, upper, strict=True)
    )
