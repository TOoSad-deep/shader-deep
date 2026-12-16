"""用真实生成入口检查已捕获的方案身份与请求材料, 模型与渲染使用离线替身."""

from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO
from typing import TYPE_CHECKING, ParamSpec
from unittest.mock import patch

from PIL import Image

from shader_deep.infrastructure.storage.generation_planning_inputs import _scheme, capture_planning_generation_inputs
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.infrastructure.storage.revision_receipt import verify_handoff
from shader_deep.workflows.generation import _run_session
from shader_deep.workflows.generation_from_planning import run_generation_from_planning
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from langchain_core.language_models import BaseChatModel

    from shader_deep.domain.generation_options import GenerationOptions
    from shader_deep.domain.tasks import BlackboardState
    from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs


_P = ParamSpec("_P")
_CAPTURE = "shader_deep.workflows.generation_from_planning.capture_planning_generation_inputs"


class GenerationCaptureTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.package = read_planning_package(planning_report(self.root / "original"))
        self.other = read_planning_package(planning_report(self.root / "other", color=(0, 80, 32, 255)))
        self.enterContext(patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", ThreadBoundRenderer))
        self.render = self.enterContext(patch.object(ThreadBoundRenderer, "render", return_value=self.package.source.reference_bytes))
        self.fault = ""

    def _swap_after_capture(self, capture: Callable[_P, CapturedPlanningInputs]) -> Callable[_P, CapturedPlanningInputs]:
        def injected(*args: _P.args, **kwargs: _P.kwargs) -> CapturedPlanningInputs:
            return self._swapped(capture(*args, **kwargs))

        return injected

    def _swapped(self, captured: CapturedPlanningInputs) -> CapturedPlanningInputs:
        if self.fault == "reference_url":
            return replace(captured, reference_url=self.other.source.reference_url)
        if self.fault == "alternative":
            selected = self.package.select("S1", alternative_index=0)
            return replace(captured, scheme_json=_scheme(self.package, selected, captured.options, None, None))
        scheme = json.loads(captured.scheme_json)
        scheme["selected"]["composition"] = "只改正文, 保留原有方案编号和备选索引"
        return replace(captured, scheme_json=json.dumps(scheme, ensure_ascii=False, indent=2))

    def test_correct_binding_cannot_authorize_a_different_reference_or_scheme(self) -> None:
        self.assertEqual(self.package.source.reference_dimensions, self.other.source.reference_dimensions)
        self.assertNotEqual(self.package.source.reference_bytes, self.other.source.reference_bytes)
        for memory in (False, True):
            for fault in ("reference_url", "alternative", "body"):
                self.fault = fault
                with (
                    self.subTest(memory=memory, fault=fault),
                    patch(_CAPTURE, side_effect=self._swap_after_capture(capture_planning_generation_inputs)),
                ):
                    with self.assertRaisesRegex(ValueError, "固定规划副本"):
                        run_generation_from_planning(
                            self.package.directory,
                            sketch_id="S1",
                            options=replace(self.options, visual_memory=memory),
                            expected_planning_sha256=self.package.content_sha256,
                        )
                    self.assertEqual(self.requests, [])
                    self.render.assert_not_called()

    def test_independent_resize_keeps_the_explicit_frame_and_actual_alternative(self) -> None:
        with Image.new("RGBA", (20, 15), (50, 80, 15, 255)) as image, BytesIO() as content:
            image.save(content, format="PNG")
            self.render.return_value = content.getvalue()
        for memory in (False, True):
            self.requests.clear()
            options = replace(self.options, width=20, height=15, time=2.5, visual_memory=memory)
            with self.subTest(memory=memory):
                outcome = run_generation_from_planning(self.package.directory, sketch_id="S1", alternative_index=0, options=options)
                self.assertEqual(outcome.stop_reason, "completed")
                if not outcome.selected_candidate:
                    self.fail("未选出候选")
                verify_handoff(outcome.run_dir, outcome.selected_candidate, outcome.selected_receipt_sha256)
                scheme = task_payloads(self.requests[0])[0]["planning_scheme"]
                if not isinstance(scheme, dict):
                    self.fail("生成请求缺少完整方案")
                self.assertEqual(scheme["selected"]["alternative_index"], 0)
                self.assertEqual(scheme["execution_render"], {"width": 20, "height": 15, "time": 2.5})

    def test_swapped_scheme_after_capture_cannot_borrow_task_identity(self) -> None:
        def switch(
            state: BlackboardState,
            task_id: str,
            root: Path,
            options: GenerationOptions,
            *,
            run_dir: Path,
            inputs: CapturedPlanningInputs,
            model: BaseChatModel | None,
        ) -> object:
            alternative = self.package.select("S1", alternative_index=0)
            changed = _scheme(self.package, alternative, inputs.options, None, None)
            return _run_session(state, task_id, root, options, run_dir=run_dir, inputs=replace(inputs, scheme_json=changed), model=model)

        for memory in (False, True):
            with (
                self.subTest(memory=memory),
                patch("shader_deep.workflows.generation_from_planning._run_session", side_effect=switch),
                self.assertRaisesRegex(ValueError, "生效方案正文"),
            ):
                run_generation_from_planning(self.package.directory, sketch_id="S1", options=replace(self.options, visual_memory=memory))
            self.assertFalse(self.requests)
            self.render.assert_not_called()
