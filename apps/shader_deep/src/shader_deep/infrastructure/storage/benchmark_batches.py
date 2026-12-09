"""以既有批次 JSON 格式恢复和原子保存评测记录."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from shader_deep.domain.benchmark_batch import BenchmarkBatch
from shader_deep.infrastructure.storage.snapshots import write_snapshot

if TYPE_CHECKING:
    from pathlib import Path

_LOG = logging.getLogger(__name__)


class BenchmarkBatchStore:
    """存取评测批次, 由评测服务串行调用写入."""

    def __init__(self, directory: Path) -> None:
        """使用现有输出根目录中的批次目录."""
        self.directory = directory

    def load(self) -> dict[str, BenchmarkBatch]:
        """恢复名称与内容匹配的批次, 跳过符号链接及损坏记录."""
        records: dict[str, BenchmarkBatch] = {}
        for path in sorted(self.directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                batch = BenchmarkBatch.model_validate_json(path.read_bytes())
            except (OSError, ValueError):
                _LOG.exception("无法恢复损坏的评测批次 %s", path.name)
                continue
            if str(batch.id) == path.stem:
                records[path.stem] = batch
        return records

    def save(self, batch: BenchmarkBatch) -> None:
        """先落盘, 调用方随后发布新的内存记录."""
        self.directory.mkdir(exist_ok=True, parents=True)
        write_snapshot(self.directory / f"{batch.id}.json", batch.model_dump(mode="json"))
