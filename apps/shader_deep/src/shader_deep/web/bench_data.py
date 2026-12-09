"""把已脱敏的评测材料适配为站内链接和本地 Jobs 请求."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING
from urllib.parse import quote

from shader_deep.web.jobs import Submission
from shader_deep.workflows.benchmark.materials import BenchmarkMaterials

if TYPE_CHECKING:
    from shader_deep.workflows.benchmark.materials import BenchmarkWorkflowInput, ReviewTaskMaterials


def job_submission(request: BenchmarkWorkflowInput) -> Submission:
    """把评测的固定执行材料编码为标准工作流任务提交."""
    return Submission(
        mode="workflow",
        image=base64.b64encode(request.reference_png).decode("ascii"),
        prompt=request.prompt,
        time=request.time,
        client_request_id=request.request_id,
        max_model_calls=request.max_model_calls,
        max_output_tokens=request.max_output_tokens,
    )


class BenchData(BenchmarkMaterials):
    """将评测题目和验收材料转为工作台画廊响应."""

    def catalog(self) -> dict[str, object]:
        """以已注册的同源接口展示题目和评分材料."""
        catalog = self.review_catalog()
        return {
            "dataset_id": catalog.dataset_id,
            "version": catalog.version,
            "fingerprint": catalog.fingerprint,
            "tasks": [self._task(materials) for materials in catalog.tasks],
            "suites": catalog.suites,
        }

    def _task(self, materials: ReviewTaskMaterials) -> dict[str, object]:
        url = f"/api/bench/reference/{quote(materials.task_id, safe='')}"
        view = {
            **materials.agent_input,
            "reference_url": url,
            "keyframe_urls": [f"{url}/{i}" for i in range(len(materials.keyframe_times))],
            "keyframe_times": materials.keyframe_times,
        }
        probes = [{**probe, "reference_url": f"{url}/probe/{i}"} for i, probe in enumerate(materials.probes)]
        return {**materials.task, "title": materials.title, "input": view, "variant_probes": probes}

    def submission(self, task_id: str, request_id: str, fingerprint: str) -> Submission:
        """兼容旧调用方, 用共享评测服务准备同一份脱敏输入."""
        return job_submission(self.workflow_input(task_id, request_id, fingerprint))
