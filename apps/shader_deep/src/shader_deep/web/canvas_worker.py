"""在独立进程组内执行一张画布, 先完成端口文件发布再更新节点状态."""

from __future__ import annotations

import shutil
import sys
import traceback
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.web.canvas import save_state
from shader_deep.web.canvas_agents import AGENT_NODES
from shader_deep.web.canvas_graph import PORTS, SUFFIXES, CanvasGraph, CanvasOutput, CanvasState
from shader_deep.web.canvas_materials import LOCAL_NODES, Inputs

if TYPE_CHECKING:
    from shader_deep.web.canvas_graph import CanvasNode


def _publish(directory: Path, node: CanvasNode, materials: Inputs) -> dict[str, CanvasOutput]:
    published = directory / "published" / node.id
    published.mkdir(parents=True)
    outputs = {}
    for port, kind in PORTS[node.type][1].items():
        material = materials[port]
        file = published / (port + SUFFIXES[kind])
        if kind == "glsl":
            file.write_text(material.standalone_code(), encoding="utf-8")
        else:
            shutil.copyfile(material.path, file)
        if kind in {"obs", "plan"} and material.package:
            # 包引用只在私有运行目录保存; HTTP 端口只提供独立的 JSON 展示文件.
            relative = material.package.resolve().relative_to((directory / "nodes" / node.id).resolve())
            (published / (port + ".package")).write_text(str(relative), encoding="utf-8")
        outputs[port] = CanvasOutput(
            url=f"/canvas-files/{directory.name}/{node.id}/{port}",
            type=kind,
            render_size=material.size if kind == "glsl" else None,
            render_time=material.time if kind == "glsl" else None,
        )
    return outputs


_PARALLELISM = 2
_NodeResult = tuple[Inputs, dict[str, CanvasOutput]]


def _step(directory: Path, node: CanvasNode, inputs: Inputs) -> _NodeResult:
    dest = directory / "nodes" / node.id
    dest.mkdir(parents=True)
    execute_node = LOCAL_NODES.get(node.type) or AGENT_NODES[node.type]
    materials = execute_node(dest, node.config, inputs)
    return materials, _publish(directory, node, materials)


def _schedule(directory: Path, graph: CanvasGraph, state: CanvasState) -> None:
    pending = dict.fromkeys(graph.order())
    nodes = {node.id: node for node in graph.nodes}
    incoming = {identity: [edge for edge in graph.edges if edge.to == identity] for identity in pending}
    done: dict[str, Inputs] = {}
    live: dict[Future[_NodeResult], str] = {}
    with ThreadPoolExecutor(max_workers=_PARALLELISM) as pool:
        while pending or live:
            for identity in tuple(pending):
                if state.error or len(live) >= _PARALLELISM:
                    break
                if all(edge.source in done for edge in incoming[identity]):
                    inputs = {edge.target_port: done[edge.source][edge.source_port] for edge in incoming[identity]}
                    del pending[identity]
                    state.nodes[identity].status = "running"
                    save_state(directory, state)
                    live[pool.submit(_step, directory, nodes[identity], inputs)] = identity
            if not live:
                break
            for future in wait(live, return_when=FIRST_COMPLETED).done:
                _collect(future, live.pop(future), state, done)
            save_state(directory, state)
    if state.error:
        state.finish("failed", state.error)
    else:
        state.status = "completed"


def _collect(future: Future[_NodeResult], identity: str, state: CanvasState, done: dict[str, Inputs]) -> None:
    node = state.nodes[identity]
    try:
        done[identity], node.outputs = future.result()
    except Exception as error:  # noqa: BLE001  # 所有节点适配器的失败均要入账; 已派发的同级节点仍能提交其真实终态.
        traceback.print_exc()
        node.status = "failed"
        node.error = f"{type(error).__name__}: {error!s}"[:1600]
        state.error = state.error or f"{identity}: {node.error}"
    else:
        node.status = "completed"


def execute(directory: Path) -> int:
    """按依赖和容量派发节点, 出错后收齐在途结果并跳过尚未开始的节点."""
    graph = CanvasGraph.model_validate_json((directory / "graph.json").read_bytes())
    state = CanvasState.model_validate_json((directory / "state.json").read_bytes())
    _schedule(directory, graph, state)
    save_state(directory, state)
    return 0 if state.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(execute(Path(sys.argv[1])))
