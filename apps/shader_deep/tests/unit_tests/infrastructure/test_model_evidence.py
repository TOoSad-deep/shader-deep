"""round3/A/A14 的离线发送边界、材料冲突、重试、缓存和同批工具回执."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx2
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.caches import InMemoryCache
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from openai import APIConnectionError

from shader_deep.infrastructure.llm.budget import (
    BudgetChatOpenAI,
    ModelBudgetExhaustedError,
    RequestBudget,
    TokenBalance,
    meter_requests,
    workflow_model,
)
from shader_deep.infrastructure.llm.client import build_model
from shader_deep.infrastructure.llm.evidence import model_evidence, trace_workflow
from shader_deep.workflows.generation import run_generation
from shader_deep.workflows.optimization_workflow import WorkflowState
from shader_deep.workflows.optimization_workflow.stages import _Context
from tests.unit_tests.agents.test_context import BASE_CODE, PNG
from tests.unit_tests.agents.test_generation import ThreadBoundRenderer
from tests.unit_tests.agents.test_generation_memory import memory_metadata, memory_receipts
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture
from tests.unit_tests.fixtures._review_model import ReviewModel
from tests.unit_tests.infrastructure.test_workflow_budget import _completion_reply

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from langchain_core.language_models import LanguageModelInput


def _rows(directory: Path, kind: str) -> list[dict]:
    return [row for line in (directory / "model-trace.jsonl").read_text().splitlines() if (row := json.loads(line))["kind"] == kind]


def _request() -> ModelRequest:
    data = base64.b64encode(PNG).decode()
    message = HumanMessage(content=[{"type": "text", "text": "参考图"}, {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}])
    return ModelRequest(model=build_model(), messages=[message], system_message=SystemMessage(content="sensitive-system-text"), tools=[])


def _meter() -> RequestBudget:
    return RequestBudget(TokenBalance(20_000, None, 0, 0, 0, 0), None, lambda _balance: None)


class ModelEvidenceTests(GenerationFixture):
    def test_final_payload_binds_structured_text_image_roles_and_tool_readback(self) -> None:
        metadata = {
            "target_version": "V7",
            "baseline_glsl": "void mainImage() { /*secret*/ }",
            "uniforms": {"gain": 0.75},
            "targets": ["R9"],
            "current_revision_comparisons": {"C3": {"changed": 19}},
        }
        request = _request()
        request.messages.insert(0, HumanMessage(content=json.dumps(metadata)))
        request.messages.append(ToolMessage(content="@@ lines 1-1 of 1 @@\nsecret-draft", tool_call_id="draft-7"))
        changes = {**dict.fromkeys(metadata, "replaced"), "image_role": "候选图", "draft": "partial", "call": "draft-8"}
        for index, (key, replacement) in enumerate(changes.items(), start=1):
            with self.subTest(key=key), model_evidence(self.root, "generation", index, request) as evidence:
                blocks = [dict(block) for block in request.messages[1].content]
                if key == "image_role":
                    blocks[0]["text"] = replacement
                body = {**metadata, key: replacement} if key in metadata else metadata
                messages = [
                    {"role": "user", "content": json.dumps(body)},
                    {"role": "user", "content": blocks},
                    {
                        "role": "tool",
                        "content": replacement if key == "draft" else request.messages[2].content,
                        "tool_call_id": replacement if key == "call" else "draft-7",
                    },
                ]
                with self.assertRaises(ValueError):
                    evidence.sending(httpx2.Request("POST", "https://fixture.invalid", json={"messages": messages}), None)
        self.assertFalse(_rows(self.root, "transport_attempt"))
        self.assertEqual(len(_rows(self.root, "material_conflict")), len(changes))
        trace = (self.root / "model-trace.jsonl").read_text()
        for secret in ("secret", "void mainImage", "replaced", "data:image", "fixture-key"):
            self.assertNotIn(secret, trace)

    def test_provider_may_reformat_json_content_blocks_and_image_options(self) -> None:
        original = BudgetChatOpenAI._get_request_payload

        def reformat(model: BudgetChatOpenAI, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: object) -> dict:
            payload = original(model, input_, stop=stop, **kwargs)
            messages = payload["messages"]
            messages[0]["role"] = "developer"
            messages[1]["content"][1]["image_url"]["detail"] = "high"
            text = json.dumps(json.loads(messages[2]["content"]), sort_keys=True, indent=4, ensure_ascii=True)
            messages[2]["content"] = [{"type": "text", "text": text}]
            return payload

        with meter_requests(_meter()), patch.object(BudgetChatOpenAI, "_get_request_payload", reformat):
            request = _request()
            request.messages.append(HumanMessage(content='{"version":1,"target":"左上"}'))
            with model_evidence(self.root, "generation", 1, request) as evidence:
                reply = request.model.invoke([request.system_message, *request.messages])
                self.assertTrue(evidence.complete(ModelResponse(result=[reply])))
        assembled, sent = _rows(self.root, "assembled")[0], _rows(self.root, "transport_attempt")[0]
        self.assertNotEqual(assembled["messages"][-1]["parts"][0]["text_sha256"], sent["messages"][-1]["parts"][0]["text_sha256"])
        self.assertEqual(assembled["material_sha256"], sent["material_sha256"])

    def test_async_transport_rejects_changed_draft_before_send(self) -> None:
        original = BudgetChatOpenAI._get_request_payload

        def rewrite(model: BudgetChatOpenAI, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: object) -> dict:
            payload = original(model, input_, stop=stop, **kwargs)
            payload["messages"][-1]["content"] = "only the path"
            return payload

        with meter_requests(_meter()), patch.object(BudgetChatOpenAI, "_get_request_payload", rewrite), patch("httpx2.AsyncClient.send") as send:
            request = _request()
            request.messages.append(ToolMessage(content="@@ lines 1-1 of 1 @@\nsecret-draft", tool_call_id="read"))
            with self.assertRaises(APIConnectionError), model_evidence(self.root, "planning", 1, request):
                asyncio.run(request.model.ainvoke(request.messages))
        send.assert_not_called()
        self.assertEqual(_rows(self.root, "material_conflict")[0]["boundary"], "sdk_send")

    def test_cache_and_opaque_model_cannot_reuse_different_local_input(self) -> None:
        with meter_requests(_meter()):
            request = _request()
            cached = build_model().model_copy(update={"cache": InMemoryCache()})
            cached.invoke(request.messages)
            changed = request.override(messages=[*request.messages, HumanMessage(content="required targets")])
            opaque = ReviewModel(responses=[AIMessage(content="local")])
            for index, model in enumerate((cached, opaque), start=1):
                with (
                    self.subTest(index=index),
                    self.assertLogs("langchain_core.callbacks.manager", level="WARNING") as warnings,
                    self.assertRaisesRegex(ValueError, "不一致"),
                    model_evidence(self.root, "review", index, changed),
                ):
                    model.invoke(request.messages)
                self.assertNotIn("required targets", str(warnings.output))
        self.assertFalse(opaque.requests)
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(_rows(self.root, "cache_hit"))
        self.assertEqual([row["boundary"] for row in _rows(self.root, "material_conflict")], ["model_input", "model_input"])

    def test_retry_cannot_reuse_a_failed_send_after_material_change(self) -> None:
        original = BudgetChatOpenAI._get_request_payload

        def strip(model: BudgetChatOpenAI, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: object) -> dict:
            payload = original(model, input_, stop=stop, **kwargs)
            payload["messages"][0]["content"].pop(0)
            return payload

        with meter_requests(_meter()), patch("httpx2.Client.send", side_effect=httpx2.ReadTimeout("timeout")) as send:
            request = _request()
            with model_evidence(self.root, "generation", 1, request) as evidence:
                with self.assertRaises(APIConnectionError):
                    request.model.invoke(request.messages)
                with patch.object(BudgetChatOpenAI, "_get_request_payload", strip), self.assertRaises(APIConnectionError):
                    request.model.invoke(request.messages)
                with self.assertRaises(ValueError):
                    evidence.complete(ModelResponse(result=[AIMessage(content="stale")]))
        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(_rows(self.root, "material_conflict")), 1)
        self.assertFalse(_rows(self.root, "model_return"))

    def test_real_generation_trace_distinguishes_invalid_selection_and_final_choice(self) -> None:
        phase = 0

        def reply(request: dict[str, object]) -> dict[str, object]:
            nonlocal phase
            phase += 1
            if phase == 1:
                rejected = self.call("finish_shader", {"candidate_id": "wrong", "assessment": "secret assessment"})
                second = self.call("render_shader", {"glsl_code": BASE_CODE})
                cast("list[dict]", rejected["tool_calls"]).append({**cast("list[dict]", second["tool_calls"])[0], "id": "render-in-batch"})
                return rejected
            rendered = next(row for row in memory_receipts(request) if row.get("status") == "rendered")
            return self.call("finish_shader", {"candidate_id": rendered["candidate_id"], "assessment": "final"})

        self.response = reply
        for memory in (False, True):
            phase = 0
            with self.subTest(memory=memory), patch("shader_deep.agents.generation.tools.render.WebGL2Renderer", ThreadBoundRenderer):
                result = run_generation(self.state, "G1", asset_root=self.root, options=replace(self.options, visual_memory=memory))
                self.assertEqual(result.stop_reason, "completed")
                path = result.run_dir
                self.assertEqual(json.loads((path / "run.json").read_text())["model_trace"], "model-trace.jsonl")
                raw = (path / "model-trace.jsonl").read_text()
                for secret in ("data:image", "fixture-key", "secret assessment", "void mainImage"):
                    self.assertNotIn(secret, raw)
                tools = _rows(path, "tool_return")
                self.assertEqual([r["logical_call"] for r in tools], [1, 1, 2])
                self.assertEqual([r["refused"] for r in tools], [True, False, False])
                self.assertEqual(tools[1]["tool_call_id"], "render-in-batch")
                self.assertEqual(tools[0]["code"], "invalid_selection")
                sent = _rows(path, "transport_attempt")
                self.assertEqual(len(sent), 2)
                images = [p for m in sent[1]["messages"] for p in m["parts"] if "image_sha256" in p]
                self.assertIn(hashlib.sha256(PNG).hexdigest(), [img["image_sha256"] for img in images])
                self.assertIn(tools[1]["candidate_id"], [img.get("candidate_id") for img in images])
                self.assertEqual([r["transport"] for r in _rows(path, "model_return")], ["sdk", "sdk"])
                self.assertEqual(len(_rows(path, "response_terminal")), 2)

    def test_retry_then_cache_then_opaque_injection_keep_different_cost_evidence(self) -> None:
        meter = _meter()
        events: list[dict[str, object]] = []
        calls = 0

        def send(_client: object, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                msg = "do not store exception text"
                raise httpx2.ReadTimeout(msg, request=request)
            return _completion_reply(request)

        with patch("httpx2.Client.send", new=send), meter_requests(meter), trace_workflow(events.append):
            model = build_model().model_copy(update={"cache": InMemoryCache()})
            request = _request()
            with model_evidence(self.root, "generation", 1, request) as evidence:
                with self.assertRaises(APIConnectionError):
                    model.invoke(request.messages)
                evidence.complete(ModelResponse(result=[model.invoke(request.messages)]))
            with model_evidence(self.root, "generation", 2, request) as evidence:
                evidence.complete(ModelResponse(result=[model.invoke(request.messages)]))
            injected = workflow_model(ReviewModel(responses=[AIMessage(content="local")]))
            if injected is None:
                self.fail("注入模型丢失")
            with model_evidence(self.root, "generation", 3, request) as evidence:
                evidence.complete(ModelResponse(result=[injected.invoke(request.messages)]))
        self.assertEqual(calls, 2)
        self.assertEqual([r["physical_attempts"] for r in _rows(self.root, "model_return")], [2, 0, None])
        self.assertEqual([r["transport"] for r in _rows(self.root, "model_return")], ["sdk", "cache", "unknown"])
        self.assertEqual([r["physical_attempt"] for r in _rows(self.root, "transport_attempt")], [1, 2])
        self.assertEqual([r["error_type"] for r in _rows(self.root, "transport_failure")], ["ReadTimeout"])
        self.assertEqual([r["output_limit"] for r in _rows(self.root, "transport_attempt")], [16384, 3616])
        self.assertEqual([r["reservation"] for r in _rows(self.root, "usage_unconfirmed")], [1, 3])
        self.assertEqual([r["reservation"] for r in _rows(self.root, "usage_confirmed")], [2])
        self.assertEqual([r["reservation"] for r in events if r["kind"] == "reserved"], [1, 2, 3])
        self.assertNotIn("do not store exception text", (self.root / "model-trace.jsonl").read_text())

    def test_last_adapter_removing_a_png_prevents_presentation_even_with_normal_reply(self) -> None:
        with meter_requests(_meter()):
            request = _request()
            original = BudgetChatOpenAI._get_request_payload

            def strip(model: BudgetChatOpenAI, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: object) -> dict:
                payload = original(model, input_, stop=stop, **kwargs)
                payload["messages"][-1]["content"] = "text only"
                return payload

            with (
                patch.object(BudgetChatOpenAI, "_get_request_payload", strip),
                self.assertRaises(APIConnectionError),
                model_evidence(self.root, "generation", 1, request),
            ):
                request.model.invoke(request.messages)
        self.assertFalse(self.requests)
        self.assertEqual(len(_rows(self.root, "material_conflict")), 1)
        self.assertFalse(_rows(self.root, "model_return"))

    def test_interrupted_stream_holds_reservation_without_granting_presentation(self) -> None:
        meter = RequestBudget(TokenBalance(400, None, 0, 0, 0, 0), None, lambda _balance: None)
        with meter_requests(meter):
            request = _request()
            with model_evidence(self.root, "generation", 1, request):
                stream = cast("Generator", request.model.stream(request.messages))
                next(stream)
                stream.close()
            with self.assertRaises(ModelBudgetExhaustedError), model_evidence(self.root, "generation", 2, request):
                request.model.invoke(request.messages)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual([r["reason"] for r in _rows(self.root, "usage_unconfirmed")], ["stream_closed"])
        self.assertFalse(_rows(self.root, "model_return"))
        self.assertEqual([r["logical_call"] for r in _rows(self.root, "transport_attempt")], [1])
        self.assertEqual([r["error_type"] for r in _rows(self.root, "model_failure")], ["ModelBudgetExhaustedError"])
        self.assertEqual(meter.balance.output, 0)

    def test_workflow_traces_crop_source_and_only_indexes_role_materials(self) -> None:
        region = {"x": 0, "y": 0, "width": 1, "height": 1}

        def reply(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) == 1:
                return self.call("read_materials", {"items": [{"id": memory_metadata(request)["reference_id"], "region": region}]})
            return self.call("stop_generation", {"reason": "裁片验证结束", "next_action": "provide_input"})

        self.response = reply
        context = _Context(
            WorkflowState(
                schema_version="shader_workflow_v2",
                runtime_protocol="round3/A/1",
                directory=str(self.root),
                request="检查裁片",
                reference_sha256=hashlib.sha256(PNG).hexdigest(),
                width=32,
                height=24,
                remaining_model_calls=3,
            )
        )
        result = context.invoke(
            "generation",
            3,
            lambda n: run_generation(self.state, "G1", asset_root=self.root, options=replace(self.options, visual_memory=True, max_model_calls=n)),
            lambda result, _n: result.model_calls,
        )
        self.assertEqual(result.stop_reason, "blocked")
        rows = [json.loads(line) for line in (self.root / "workflow-trace.jsonl").read_text().splitlines()]
        entries = [row for row in rows if row["event"] == "model_evidence" and row["kind"] == "transport_attempt"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["stage_id"], entries[1]["stage_id"])
        self.assertEqual(entries[1]["evidence_file"], str(result.run_dir / "model-trace.jsonl"))
        self.assertNotIn("messages", entries[1])
        physical = _rows(result.run_dir, "transport_attempt")[1]
        self.assertEqual(physical["logical_id"], entries[1]["logical_id"])
        crop = next(part for row in physical["messages"] for part in row["parts"] if "parent" in part)
        self.assertEqual(crop["region"], region)
        index = json.loads((result.run_dir / "memory/index.json").read_text())["materials"]
        self.assertEqual(index[crop["material_id"]]["sha256"], crop["image_sha256"])
        self.assertEqual(index[crop["parent"]]["sha256"], hashlib.sha256(PNG).hexdigest())
        self.assertEqual(context.state.reported_output_tokens, 2)
