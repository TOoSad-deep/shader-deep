"""管理画布子进程与已发布文件, 原始图和中间工作目录均不对外暴露."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.web.canvas_graph import SUFFIXES, CanvasGraph, CanvasState, NodeState

_RUN_ID = re.compile(r"canvas-[a-z0-9_]{8}\Z")


def _read(directory: Path) -> CanvasState:
    return CanvasState.model_validate_json((directory / "state.json").read_bytes())


def save_state(directory: Path, state: CanvasState) -> None:
    """原子发布一次状态, 防止轮询读到部分 JSON."""
    write_snapshot(directory / "state.json", state.model_dump(mode="json"))


class CanvasRuns:
    """通过独立进程组执行和停止画布, 保留终态及可下载产物."""

    def __init__(self, directory: Path) -> None:
        """记录制品根目录, 只在首次提交时创建文件."""
        self.root = directory.resolve()
        self._lock = threading.RLock()
        self._children: dict[str, subprocess.Popen[bytes]] = {}
        self._closed = False

    def _directory(self, identity: str) -> Path:
        path = self.root / identity
        if not _RUN_ID.fullmatch(identity) or path.is_symlink() or not path.is_dir():
            msg = "画布运行不存在"
            raise KeyError(msg)
        return path

    def start(self, body: bytes) -> dict[str, object]:
        """验证画布并启动一个真实子进程, 返回初始运行快照."""
        graph = CanvasGraph.model_validate_json(body)
        digest = hashlib.sha256(graph.model_dump_json(by_alias=True).encode()).hexdigest()
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            if self._closed:
                msg = "服务正在关闭"
                raise ValueError(msg)
            replay = self._replay(graph, digest)
            if replay is not None:
                return replay
            with (self.root / ".scheduler.lock").open("ab") as slot:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    msg = "已有画布正在执行, 请等待完成或停止后再试"
                    raise ValueError(msg) from error
                replay = self._replay(graph, digest)
                return replay if replay is not None else self._launch(graph, body, slot.fileno(), digest)

    def _replay(self, graph: CanvasGraph, digest: str) -> dict[str, object] | None:
        if not graph.client_request_id:
            return None
        key = self.root / "requests" / (graph.client_request_id + ".json")
        if not key.exists():
            return None
        saved = json.loads(key.read_bytes())
        if saved["digest"] != digest:
            msg = "同一提交编号对应的画布已经变化, 请创建新的运行"
            raise ValueError(msg)
        return self.snapshot(saved["id"])

    def _launch(self, graph: CanvasGraph, body: bytes, slot: int, digest: str) -> dict[str, object]:
        self._reap()
        directory = Path(tempfile.mkdtemp(prefix="canvas-", dir=self.root))
        (directory / "graph.json").write_bytes(body)
        state = CanvasState(id=directory.name, nodes={key: NodeState() for key in graph.order()})
        try:
            with (directory / "worker.log").open("wb") as log, (directory / ".active").open("ab") as active:
                fcntl.flock(active, fcntl.LOCK_EX)
                save_state(directory, state)
                if graph.client_request_id:
                    requests = self.root / "requests"
                    requests.mkdir(exist_ok=True)
                    write_snapshot(requests / (graph.client_request_id + ".json"), {"id": state.id, "digest": digest})
                args = [sys.executable, "-m", "shader_deep.web.canvas_worker", str(directory)]
                self._children[state.id] = subprocess.Popen(  # noqa: S603  # 模块名固定, 唯一参数为服务端分配的目录, 不使用 shell.
                    args, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, pass_fds=(slot, active.fileno())
                )
        except OSError:
            state.finish("failed", "画布执行进程启动失败")
            save_state(directory, state)
            raise
        return state.model_dump(mode="json")

    def _reap(self) -> None:
        self._children = {identity: process for identity, process in self._children.items() if process.poll() is None}

    def _state(self, directory: Path) -> CanvasState:
        state = _read(directory)
        if state.status == "running":
            with (directory / ".active").open("ab") as active:
                try:
                    fcntl.flock(active, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return state
                state = _read(directory)
                if state.status == "running":
                    state.finish("interrupted", "执行进程已退出, 节点没有交付终态")
                    save_state(directory, state)
        return state

    def snapshot(self, identity: str) -> dict[str, object]:
        """读取真实执行快照并收割已结束的本会话子进程."""
        with self._lock:
            self._reap()
            directory = self._directory(identity)
            state = self._state(directory)
            self._legacy_source_sizes(directory, state)
            return state.model_dump(mode="json")

    @staticmethod
    def _legacy_source_sizes(directory: Path, state: CanvasState) -> None:
        """历史源码节点没有预览图, 从当次保存的原始图定义恢复渲染尺寸."""
        missing = {key: node.outputs["glsl"] for key, node in state.nodes.items() if "glsl" in node.outputs and not node.outputs["glsl"].render_size}
        if missing and (directory / "graph.json").is_file():
            graph = CanvasGraph.model_validate_json((directory / "graph.json").read_bytes())
            for node in graph.nodes:
                if node.type == "glsl_source" and node.id in missing:
                    missing[node.id].render_size = (node.config.width, node.config.height)
                    missing[node.id].render_time = 0.0

    def list_runs(self) -> list[dict[str, str]]:
        """按创建时间倒序列出已有快照的画布运行."""
        with self._lock:
            self._reap()
            paths = [p for p in self.root.glob("canvas-*") if _RUN_ID.fullmatch(p.name) and not p.is_symlink() and (p / "state.json").is_file()]
            return [{"id": path.name, "status": self._state(path).status} for path in sorted(paths, key=lambda p: p.stat().st_ctime_ns, reverse=True)]

    def stop(self, identity: str) -> dict[str, object]:
        """终止本会话运行的进程组并保存停在哪个节点的证据."""
        with self._lock:
            directory = self._directory(identity)
            process = self._children.get(identity)
            if process is not None and process.poll() is None:
                _terminate(process)
                state = _read(directory)
                if state.status == "running":
                    state.finish("cancelled", "用户停止了运行")
                    save_state(directory, state)
            state = self._state(directory)
            if state.status == "running":
                msg = "该运行由另一个工作台服务管理, 请从原服务停止"
                raise ValueError(msg)
            return state.model_dump(mode="json")

    def file(self, identity: str, node: str, port: str) -> Path:
        """仅提供节点状态中已登记的端口产物."""
        directory = self._directory(identity)
        record = _read(directory).nodes[node].outputs[port]
        path = directory / "published" / node / (port + SUFFIXES[record.type])
        if not path.is_relative_to(directory / "published") or path.resolve() != path or not path.is_file():
            msg = "画布产物不存在"
            raise KeyError(msg)
        return path

    def package(self, identity: str, node: str, port: str) -> Path:
        """返回已交付的正式观察或规划包, 供工作台验证导入."""
        if port not in {"obs", "plan"}:
            msg = "只有正式观察与规划包可导入工作台"
            raise ValueError(msg)
        public = self.file(identity, node, port)
        run = self._directory(identity)
        root = run / "nodes" / node
        pointer = public.with_suffix(".package")
        if root.resolve() != root or pointer.resolve() != pointer:
            msg = "节点报告包不存在"
            raise ValueError(msg)
        directory = (root / pointer.read_text(encoding="utf-8")).resolve()
        if not directory.is_relative_to(root) or not directory.is_dir():
            msg = "节点报告包不存在"
            raise ValueError(msg)
        return directory

    def close(self) -> None:
        """停止本工作台启动的所有画布运行."""
        with self._lock:
            self._closed = True
            for identity in list(self._children):
                self.stop(identity)
            self._reap()


def _terminate(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        process.wait()
