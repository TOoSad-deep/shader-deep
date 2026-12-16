"""仅在初次启动的模型夹具中制造真实传输错误或限制规划调用次数."""

from __future__ import annotations

import sys
from contextlib import ExitStack
from unittest.mock import patch

import httpx2

from shader_deep.workflows.configuration import apply_analysis_overrides
from shader_deep.workflows.optimization_workflow import stages
from tests.integration_tests import _studio_model
from tests.integration_tests.test_optimization_workflow import WorkflowRoundTripTests
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture


def _disconnect(_fixture: GenerationFixture, _client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
    msg = "本地验证: 首轮观察连接中断"
    raise httpx2.ConnectError(msg, request=request)


_UPSTREAM = WorkflowRoundTripTests._upstream_reply


def _reread(fixture: WorkflowRoundTripTests, drafts: dict, names: set, request: dict) -> dict | None:
    if "save_planning_draft" in names:
        return fixture.call("read_file", {"file_path": "/inputs/request.txt"})
    return _UPSTREAM(fixture, drafts, names, request)


def run() -> int:
    """让 start 触发指定故障, 随后 advance 使用正常的固定工具回复."""
    scenario = sys.argv.pop(1)
    with ExitStack() as patches:
        if "start" in sys.argv and scenario == "retry_observation":
            options = apply_analysis_overrides(stages.load_analysis_options(), {"max_request_retries": 0, "max_output_tokens": 2048})
            patches.enter_context(patch.object(stages, "load_analysis_options", return_value=options))
            patches.enter_context(patch.object(GenerationFixture, "respond", _disconnect))
        elif "start" in sys.argv and scenario == "replan":
            patches.enter_context(patch.object(WorkflowRoundTripTests, "_upstream_reply", _reread))
        return _studio_model.run()


if __name__ == "__main__":
    raise SystemExit(run())
