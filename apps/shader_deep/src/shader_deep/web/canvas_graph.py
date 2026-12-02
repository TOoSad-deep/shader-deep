"""自由画布的服务端端口合同、拓扑选择与可轮询的运行状态."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator
from pydantic.alias_generators import to_camel

from shader_deep.domain.shader_parameters import ParameterSpec  # noqa: TC001  # Pydantic 运行时校验着色器合同.
from shader_deep.domain.visual_review import ReviewRequest  # noqa: TC001  # Pydantic 运行时校验评审合同.
from shader_deep.optimization.objective import ProtectedRegion  # noqa: TC001  # Pydantic 运行时校验保护区.

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,72}$")]
LIMIT = 64
# 输入名后缀 ? 表示可选. 诊断只接受正式评审, 生成可接收两种反馈.
PORTS = {
    "ref_png": ({}, {"image": "png"}),
    "glsl_source": ({}, {"glsl": "glsl"}),
    "crop_probe": ({"image": "png"}, {"crop": "png"}),
    "agent_observe": ({"ref": "png"}, {"obs": "obs"}),
    "agent_plan": ({"obs": "obs", "ref": "png"}, {"plan": "plan"}),
    "agent_generate": ({"ref": "png", "plan?": "plan", "feedback?": "review"}, {"glsl": "glsl", "preview": "png"}),
    "agent_review": ({"ref": "png", "cand": "png"}, {"report": "review"}),
    "agent_diagnosis": ({"report": "review", "glsl": "glsl", "obs?": "obs"}, {"advice": "review"}),
    "uniform_opt": ({"ref": "png", "glsl": "glsl"}, {"glsl": "glsl", "preview": "png"}),
    "scene_compose": ({"ref": "png", "elemA": "glsl", "elemB": "glsl"}, {"glsl": "glsl", "preview": "png"}),
    "live_webgl": ({"glsl": "glsl"}, {"preview": "png"}),
}
SUFFIXES = {"png": ".png", "glsl": ".glsl", "obs": ".json", "plan": ".json", "review": ".json"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NodeConfig(BaseModel):
    """限定可传入原生能力的输入与预算; 文件路径均由执行器产生."""

    model_config = ConfigDict(extra="forbid", strict=True, alias_generator=to_camel)
    image: str = Field(default="", max_length=16 * 1024 * 1024 + 30)
    code: str = Field(default="", max_length=256_000)
    width: int = Field(default=256, ge=1, le=2048)
    height: int = Field(default=256, ge=1, le=2048)
    specs: list[ParameterSpec] = Field(default_factory=list, max_length=32)
    label: str = Field(default="", max_length=200)
    left: int = Field(default=0, ge=0)
    top: int = Field(default=0, ge=0)
    right: int = Field(default=1, gt=0)
    bottom: int = Field(default=1, gt=0)
    prompt: str = Field(default="", max_length=8000)
    max_calls: int | None = Field(default=None, ge=1, le=40)
    sketch: str = Field(default="S1", pattern=r"^S[1-9][0-9]*$")
    variant: Literal["default", "alt"] = "default"
    attempts: int = Field(default=3, ge=1, le=10)
    visual_memory: bool = True
    protocol: Literal["visual_review_v1", "visual_review_v2"] = "visual_review_v2"
    focus: str = Field(default="核对参考图与候选的整体视觉表现", min_length=1, max_length=8000)
    review_task: ReviewRequest | None = None
    whitelist: str = Field(default="", max_length=2000)
    protected_regions: list[ProtectedRegion] = Field(default_factory=list, max_length=64)
    max_evaluations: int = Field(default=48, ge=1, le=128)
    layout: str = Field(default="保持参考图中的位置与遮挡", max_length=2000)
    background: str = Field(default="沿用参考图背景", max_length=2000)
    time: FiniteFloat | None = None


class CanvasNode(_Model):
    """浏览器可指定节点标识、原生类型和配置."""

    id: Identifier
    type: str
    config: NodeConfig = Field(default_factory=NodeConfig)


class CanvasEdge(_Model):
    """固定一条有向、带类型的端口连线."""

    source: Identifier = Field(alias="from")
    source_port: Identifier = Field(alias="fromPort")
    to: Identifier
    target_port: Identifier = Field(alias="toPort")


class CanvasGraph(_Model):
    """一次运行的不可变请求, 支持只执行指定节点及其祖先."""

    nodes: list[CanvasNode] = Field(min_length=1, max_length=LIMIT)
    edges: list[CanvasEdge] = Field(max_length=4 * LIMIT)
    target: Identifier | None = None
    client_request_id: Identifier | None = None

    @model_validator(mode="after")
    def _validate(self) -> Self:
        indexed = {node.id: node.type for node in self.nodes}
        if len(indexed) != len(self.nodes) or set(indexed.values()) - PORTS.keys() or (self.target and self.target not in indexed):
            msg = "画布节点标识重复、节点类型未知或目标不存在"
            raise ValueError(msg)
        connected: set[tuple[str, str]] = set()
        for edge in self.edges:
            self._connect(indexed, edge, connected)
        for identity in self.order():
            for port in PORTS[indexed[identity]][0]:
                if not port.endswith("?") and (identity, port) not in connected:
                    msg = f"{identity} 缺少必需的输入 {port}"
                    raise ValueError(msg)
        return self

    @staticmethod
    def _connect(indexed: dict[str, str], edge: CanvasEdge, connected: set[tuple[str, str]]) -> None:
        if edge.source not in indexed or edge.to not in indexed:
            msg = "连线引用了不存在的节点"
            raise ValueError(msg)
        inputs = PORTS[indexed[edge.to]][0]
        expected = inputs.get(edge.target_port) or inputs.get(edge.target_port + "?")
        output = PORTS[indexed[edge.source]][1].get(edge.source_port)
        if not output or output != expected or (edge.to, edge.target_port) in connected:
            msg = f"输入 {edge.to}.{edge.target_port} 类型不匹配或已连接"
            raise ValueError(msg)
        if indexed[edge.to] == "agent_diagnosis" and edge.target_port == "report" and edge.source_port != "report":
            msg = "诊断节点需要独立评审节点的正式报告"
            raise ValueError(msg)
        connected.add((edge.to, edge.target_port))

    def order(self) -> tuple[str, ...]:
        """按稳定拓扑顺序选择本次实际执行的节点."""
        parents: dict[str, set[str]] = {node.id: set() for node in self.nodes}
        for edge in self.edges:
            parents[edge.to].add(edge.source)
        try:
            ordered = tuple(TopologicalSorter(parents).static_order())
        except CycleError as error:
            msg = "画布连线不能形成环路"
            raise ValueError(msg) from error
        if self.target is None:
            return ordered
        selected = {self.target}
        for identity in reversed(ordered):
            if identity in selected:
                selected.update(parents[identity])
        return tuple(identity for identity in ordered if identity in selected)


class CanvasOutput(_Model):
    """可访问的节点公开文件."""

    url: str
    type: str
    render_size: tuple[int, int] | None = None
    render_time: FiniteFloat | None = None


class NodeState(_Model):
    """服务端记录的节点状态与真实发布的产物."""

    status: Literal["queued", "running", "completed", "failed", "cancelled", "skipped"] = "queued"
    outputs: dict[str, CanvasOutput] = Field(default_factory=dict)
    error: str | None = None


class CanvasState(_Model):
    """一次画布运行的最新状态."""

    id: str
    status: Literal["running", "completed", "failed", "cancelled", "interrupted"] = "running"
    nodes: dict[str, NodeState]
    error: str | None = None

    def finish(self, status: Literal["cancelled", "failed", "interrupted"], reason: str) -> None:
        """为运行中的节点登记结束原因, 跳过尚未开始的后续节点."""
        self.status, self.error = status, reason
        for node in self.nodes.values():
            if node.status == "queued":
                node.status = "skipped"
            elif node.status == "running":
                node.status, node.error = "cancelled" if status == "cancelled" else "failed", reason
