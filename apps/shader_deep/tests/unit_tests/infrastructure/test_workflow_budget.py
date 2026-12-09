"""用真实 SDK 与本地 HTTP 回执检验全局 token 账本."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx2
from openai import APIConnectionError

from shader_deep.agents.generation.agent import _generation_model
from shader_deep.infrastructure.llm.budget import ModelBudgetExhaustedError, RequestBudget, TokenBalance, UnconfirmedRequest, meter_requests
from shader_deep.infrastructure.llm.client import build_model, workflow_role_output_limit
from shader_deep.infrastructure.llm.transport import configure_analysis_model
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.optimization_workflow import WorkflowState, read_workflow
from shader_deep.workflows.optimization_workflow.stages import _Context
from shader_deep.workflows.options import AnalysisOptions
from shader_deep.workflows.review import ReviewOptions
from tests.unit_tests.infrastructure.test_config import OPENROUTER

if TYPE_CHECKING:
    from collections.abc import Generator

    from langchain_core.messages import AIMessageChunk

_USAGE = {"prompt_tokens": 450, "completion_tokens": 50, "total_tokens": 500}


def _completion_reply(request: httpx2.Request, *, usage: bool = True) -> httpx2.Response:
    choice = {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    payload: dict[str, object] = {"id": "local", "model": "fixture", "created": 0, "choices": [choice]}
    if usage:
        payload["usage"] = _USAGE
    return httpx2.Response(200, json=payload, request=request)


def _completed_stream_reply(
    request: httpx2.Request, *, usage: bool = True, content: str = "ok", counts: dict[str, int] | None = None
) -> httpx2.Response:
    choice = {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": "stop"}
    base = {"id": "local", "model": "fixture", "created": 0, "object": "chat.completion.chunk"}
    chunks = [{**base, "choices": [choice]}]
    if usage:
        chunks.append({**base, "choices": [], "usage": _USAGE if counts is None else counts})
    frames = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
    return httpx2.Response(200, content=(frames + "data: [DONE]\n\n").encode(), headers={"content-type": "text/event-stream"}, request=request)


def _stream_reply(_client: object, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
    name = json.loads(request.content)["messages"][-1]["content"]
    complete = {"prompt_tokens": 19, "completion_tokens": 67, "total_tokens": 86}
    partial = {"prompt_tokens": 19, "completion_tokens": 1, "total_tokens": 20}
    delta = {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}
    terminal = {"index": 0, "delta": {}, "finish_reason": "stop"}
    chunks = [{"choices": [delta], "usage": partial}]
    if name == "completed":
        chunks.extend([{"choices": [terminal]}, {"choices": [terminal], "usage": complete}, {"choices": [terminal], "usage": complete}])
    payload = "".join("data: " + json.dumps({"id": name, "model": "fixture", "created": 1, **chunk}) + "\n\n" for chunk in chunks)
    return httpx2.Response(200, content=(payload + "data: [DONE]\n\n").encode(), headers={"content-type": "text/event-stream"}, request=request)


class WorkflowBudgetTests(unittest.TestCase):
    def test_two_unconfirmed_glm_requests_leave_the_default_workflow_able_to_send_and_settle(self) -> None:
        sent: list[int] = []
        meter = RequestBudget(TokenBalance(256_000, None, 0, 0, 0, 0), None, lambda _: None)

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            sent.append(json.loads(request.content)["max_tokens"])
            if len(sent) == 1:
                msg = "连接中断, 计费情况未知"
                raise httpx2.ReadError(msg, request=request)
            return _completed_stream_reply(request, usage=json.loads(request.content)["messages"][-1]["content"] == "下一个带回执的请求")

        with (
            meter_requests(meter),
            patch.dict(os.environ, {**OPENROUTER, "OPENROUTER_MODEL": "z-ai/glm-5.3-flash"}, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply),
        ):
            options = ReviewOptions()
            limit = workflow_role_output_limit(options.max_output_tokens, None)
            client = configure_analysis_model(build_model(), ReviewOptions(max_output_tokens=limit))
            with self.assertRaises(APIConnectionError):
                client.invoke("传输中断")
            client.invoke("响应没有用量")
            client.invoke("下一个带回执的请求")
        self.assertEqual(options.max_output_tokens, 131_072)
        self.assertEqual(sent, [65_536] * 3)
        self.assertEqual(
            meter.balance,
            TokenBalance(
                124_878,
                None,
                450,
                50,
                3,
                2,
                (
                    UnconfirmedRequest(
                        1, "model", 65_536, None, "unconfirmed", "request_error", ("OpenAIConnectionError", "APIConnectionError", "ReadError")
                    ),
                    UnconfirmedRequest(2, "model", 65_536, None, "unconfirmed", "missing_usage"),
                ),
            ),
        )
        self.assertIsNone(meter.exhausted)

    def test_small_workflow_budget_keeps_room_for_a_long_accepted_reply_after_missing_receipts(self) -> None:
        for unknown_attempts in (1, 2):
            with self.subTest(unknown_attempts=unknown_attempts):
                self._check_small_workflow(unknown_attempts)

    def _check_small_workflow(self, unknown_attempts: int) -> None:
        sent: list[int] = []
        long_reply = "核对样本并记录已确认的观察。" * 2000
        counts = {"prompt_tokens": 450, "completion_tokens": 32_000, "total_tokens": 32_450}
        meter = RequestBudget(TokenBalance(100_000, None, 0, 0, 0, 0), None, lambda _: None, stage="review", workflow_output_total=100_000)

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            sent.append(json.loads(request.content)["max_tokens"])
            if len(sent) == 1:
                msg = "连接失败时不应记录请求正文"
                raise httpx2.ReadError(msg, request=request)
            if len(sent) <= unknown_attempts:
                return _completed_stream_reply(request, usage=False)
            self.assertGreaterEqual(sent[-1], counts["completion_tokens"])
            return _completed_stream_reply(request, content=long_reply, counts=counts)

        with (
            meter_requests(meter),
            patch.dict(os.environ, {**OPENROUTER, "OPENROUTER_MODEL": "z-ai/glm-5.3-flash"}, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply),
        ):
            limit = workflow_role_output_limit(ReviewOptions().max_output_tokens, None)
            client = configure_analysis_model(build_model(), ReviewOptions(max_output_tokens=limit))
            with self.assertRaises(APIConnectionError):
                client.invoke("连接中断")
            if unknown_attempts > 1:
                client.invoke("缺少用量")
            result = client.invoke("返回完整的长答复")
        self.assertEqual(result.content, long_reply)
        self.assertEqual(sent, [33_333] * (unknown_attempts + 1))
        self.assertEqual(meter.balance.output, 100_000 - 33_333 * unknown_attempts - 32_000)
        self.assertEqual(meter.balance.output_used, 32_000)
        self.assertEqual(meter.balance.unconfirmed, unknown_attempts)
        self.assertEqual([r.stage for r in meter.balance.unconfirmed_details], ["review"] * unknown_attempts)
        self.assertEqual([r.reserved_output_tokens for r in meter.balance.unconfirmed_details], [33_333] * unknown_attempts)

    def test_generation_default_is_portioned_but_explicit_ceiling_retains_its_value(self) -> None:
        sent: list[int] = []
        meter = RequestBudget(TokenBalance(100_000, None, 0, 0, 0, 0), None, lambda _: None, workflow_output_total=100_000)

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            sent.append(json.loads(request.content)["max_tokens"])
            return _completion_reply(request)

        with (
            meter_requests(meter),
            patch.dict(os.environ, {**OPENROUTER, "OPENROUTER_MODEL": "z-ai/glm-5.3-flash"}, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply),
        ):
            model = build_model()
            _generation_model(model).invoke("默认")
            _generation_model(model.model_copy(update={"max_tokens": 80_000})).invoke("显式")
        self.assertEqual(sent, [33_333, 80_000])
        self.assertEqual(meter.balance.output, 99_900)

    def test_legacy_unconfirmed_count_is_preserved_and_new_attempts_get_persistent_details(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        state = WorkflowState(
            directory=str(directory),
            request="复现参考图",
            reference_sha256="a" * 64,
            width=4,
            height=4,
            remaining_model_calls=10,
            request_attempts=3,
            unconfirmed_requests=2,
            max_output_tokens=100_000,
            remaining_output_tokens=50_000,
        )
        snapshot = state.model_dump(mode="json")
        self.assertNotIn("unconfirmed_request_details", snapshot)
        write_snapshot(directory / "workflow.json", snapshot)
        context = _Context(read_workflow(directory))

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            pending = read_workflow(directory)
            self.assertEqual(pending.unconfirmed_request_details, (UnconfirmedRequest(4, "criteria", 16_384, None),))
            return _completion_reply(request, usage=False)

        with patch.dict(os.environ, OPENROUTER, clear=True), patch("httpx2.Client.send", autospec=True, side_effect=reply):
            context.invoke("criteria", 1, lambda _: build_model().invoke("没有回执"), lambda _result, _: 1)
        result = read_workflow(directory)
        self.assertEqual((result.request_attempts, result.unconfirmed_requests), (4, 3))
        self.assertEqual(result.remaining_output_tokens, 50_000 - 16_384)
        self.assertEqual(result.unconfirmed_request_details, (UnconfirmedRequest(4, "criteria", 16_384, None, "unconfirmed", "missing_usage"),))

    def test_invalid_receipt_is_distinct_from_missing_usage(self) -> None:
        meter = RequestBudget(TokenBalance(1000, None, 0, 0, 0, 0), None, lambda _: None, stage="analysis")

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            return _completed_stream_reply(request, counts={"prompt_tokens": 400, "completion_tokens": 50, "total_tokens": 200})

        with meter_requests(meter), patch.dict(os.environ, OPENROUTER, clear=True), patch("httpx2.Client.send", autospec=True, side_effect=reply):
            model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=500))
            self.assertEqual(model.invoke("返回无效回执").content, "ok")
        record = UnconfirmedRequest(1, "analysis", 500, None, "unconfirmed", "invalid_usage")
        self.assertEqual(meter.balance, TokenBalance(500, None, 0, 0, 1, 1, (record,)))

    def test_received_usage_is_settled_even_if_later_sdk_response_parsing_fails(self) -> None:
        meter = RequestBudget(TokenBalance(1000, None, 0, 0, 0, 0), None, lambda _: None, stage="review")

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            return _completion_reply(request)

        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply),
            patch("shader_deep.infrastructure.llm.openrouter.OpenRouterChatOpenAI._create_chat_result", side_effect=ValueError("无效结果")),
            self.assertRaisesRegex(ValueError, "无效结果"),
        ):
            build_model().invoke("先收到有效用量")
        self.assertEqual(meter.balance, TokenBalance(950, None, 450, 50, 1, 0))

    def test_closing_either_public_stream_keeps_later_stage_receipts(self) -> None:
        for asynchronous in (False, True):
            with self.subTest(asynchronous=asynchronous):
                self._check_stream_close(asynchronous=asynchronous)

    def _check_stream_close(self, *, asynchronous: bool) -> None:
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        context = self._with_small_ledger(directory)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)

        async def close_async_stream() -> None:
            model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=100))
            stream = model.astream("completed")
            await anext(stream)
            await stream.aclose()
            loop.stop()

        def close_stream(_calls: int) -> None:
            if asynchronous:
                loop.run_until_complete(close_async_stream())
            else:
                model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=100))
                stream = model.stream("completed")
                next(stream)
                stream.close()
            self.assertEqual(read_workflow(directory).unconfirmed_request_details[0].reason, "stream_closed")

        def respond(client: object, request: httpx2.Request, **kwargs: object) -> httpx2.Response:
            if json.loads(request.content).get("stream"):
                return _stream_reply(client, request, **kwargs)
            return _completion_reply(request)

        with (
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=respond),
            patch("httpx2.AsyncClient.send", autospec=True, side_effect=respond),
        ):
            context.invoke("analysis", 1, close_stream, lambda _result, _: 1)
            context.invoke("review", 1, lambda _: build_model().invoke("有效回执", max_tokens=100), lambda _result, _: 1)
        before = read_workflow(directory)
        for _ in range(8):
            loop.call_soon(loop.stop)
            loop.run_forever()
        self.assertEqual(read_workflow(directory), before)
        self._assert_later_receipt(before, "stream_closed")

    def test_a_stream_left_open_by_a_finished_stage_cannot_overwrite_newer_ledger(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        context = self._with_small_ledger(directory)
        captured: list[Generator[AIMessageChunk, None, None]] = []

        def leave_stream(_calls: int) -> None:
            model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=100))
            stream = model.stream("completed")
            next(stream)
            captured.append(stream)

        with patch.dict(os.environ, OPENROUTER, clear=True):
            with patch("httpx2.Client.send", autospec=True, side_effect=_stream_reply):
                context.invoke("analysis", 1, leave_stream, lambda _result, _: 1)
            with patch("httpx2.Client.send", autospec=True, side_effect=lambda _client, request, **_: _completion_reply(request)):
                context.invoke("review", 1, lambda _: build_model().invoke("有效回执", max_tokens=100), lambda _result, _: 1)
        before = read_workflow(directory)
        captured[0].close()
        self.assertEqual(read_workflow(directory), before)
        self._assert_later_receipt(before, "stage_closed")

    @staticmethod
    def _with_small_ledger(directory: Path) -> _Context:
        state = WorkflowState(
            directory=str(directory),
            request="复现参考图",
            reference_sha256="a" * 64,
            width=4,
            height=4,
            remaining_model_calls=10,
            max_output_tokens=300,
            remaining_output_tokens=300,
        )
        write_snapshot(directory / "workflow.json", state.model_dump(mode="json"))
        return _Context(state)

    def _assert_later_receipt(self, state: WorkflowState, reason: str) -> None:
        self.assertEqual((state.remaining_output_tokens, state.request_attempts, state.reported_output_tokens), (150, 2, 50))
        self.assertEqual(state.unconfirmed_requests, 1)
        (first,) = state.unconfirmed_request_details
        self.assertEqual(
            (first.attempt, first.stage, first.reserved_output_tokens, first.receipt_status, first.reason),
            (1, "analysis", 100, "unconfirmed", reason),
        )

    def test_each_transport_reserves_before_sending_and_settles_confirmed_usage(self) -> None:
        for stream in (False, True):
            with self.subTest(stream=stream):
                self._check_requests(stream=stream)

    def _check_requests(self, *, stream: bool) -> None:
        sent = []
        meter = RequestBudget(TokenBalance(24, 50, 0, 0, 0, 0), 32, lambda _: None)
        usage = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
        common = {"id": "local", "model": "fixture", "created": 1}

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            sent.append(json.loads(request.content))
            if not stream:
                choice = {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                return httpx2.Response(200, json={**common, "object": "chat.completion", "choices": [choice], "usage": usage}, request=request)
            choice = {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            chunks = [{"choices": [choice]}, {"choices": [], "usage": usage}]
            frames = "".join("data: " + json.dumps({**common, **chunk, "object": "chat.completion.chunk"}) + "\n\n" for chunk in chunks)
            return httpx2.Response(
                200, content=(frames + "data: [DONE]\n\n").encode(), headers={"content-type": "text/event-stream"}, request=request
            )

        with meter_requests(meter), patch.dict(os.environ, OPENROUTER, clear=True), patch("httpx2.Client.send", autospec=True, side_effect=reply):
            model = configure_analysis_model(build_model(), AnalysisOptions(stream_model_responses=stream))
            for _ in range(2):
                model.invoke("local")
            with self.assertRaises(ModelBudgetExhaustedError):
                model.invoke("blocked")
        self.assertEqual([request["max_tokens"] for request in sent], [24, 19])
        self.assertEqual(meter.balance, TokenBalance(14, 16, 24, 10, 2, 0))

    def test_parallel_workers_share_the_last_output_allocation_without_usage(self) -> None:
        meter = RequestBudget(TokenBalance(5, None, 0, 0, 0, 0), None, lambda _: None)

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            return _completion_reply(request, usage=False)

        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply) as wire,
        ):
            model = build_model()
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(copy_context().run, model.invoke, "local") for _ in range(2)]
                errors = [job.exception() for job in jobs]
        self.assertEqual(sum(isinstance(error, ModelBudgetExhaustedError) for error in errors), 1)
        self.assertEqual(wire.call_count, 1)
        self.assertEqual(meter.balance, TokenBalance(0, None, 0, 0, 1, 1, (UnconfirmedRequest(1, "model", 5, None, "unconfirmed", "missing_usage"),)))

    def test_parallel_request_waits_for_a_confirmed_refund(self) -> None:
        meter = RequestBudget(TokenBalance(1000, 10_000, 0, 0, 0, 0), 8000, lambda _: None)
        first_at_transport, release_first = Event(), Event()

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            if json.loads(request.content)["messages"][-1]["content"] == "first":
                first_at_transport.set()
                self.assertTrue(release_first.wait(timeout=5))
            return _completion_reply(request)

        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            model = build_model()
            first = pool.submit(copy_context().run, model.invoke, "first")
            try:
                self.assertTrue(first_at_transport.wait(timeout=5))
                second = pool.submit(copy_context().run, model.invoke, "second")
                with self.assertRaises(TimeoutError):
                    second.result(timeout=0.1)
            finally:
                release_first.set()
            self.assertEqual(first.result(timeout=5).content, "ok")
            self.assertEqual(second.result(timeout=5).content, "ok")
        self.assertIsNone(meter.exhausted)
        self.assertEqual(meter.balance, TokenBalance(900, 9000, 900, 100, 2, 0))

    def test_async_requests_wait_without_blocking_the_refund(self) -> None:
        for stream in (False, True):
            with self.subTest(stream=stream):
                self._check_async_wait(stream=stream)

    def _check_async_wait(self, *, stream: bool) -> None:
        meter = RequestBudget(TokenBalance(1000, 10_000, 0, 0, 0, 0), 8000, lambda _: None)

        async def request_pair() -> None:
            first_at_transport, release_first = asyncio.Event(), asyncio.Event()

            async def reply(_client: httpx2.AsyncClient, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
                if json.loads(request.content)["messages"][-1]["content"] == "first":
                    first_at_transport.set()
                    await release_first.wait()
                return _completed_stream_reply(request) if stream else _completion_reply(request)

            with patch("httpx2.AsyncClient.send", autospec=True, side_effect=reply):
                model = configure_analysis_model(build_model(), AnalysisOptions(stream_model_responses=stream))
                async with asyncio.TaskGroup() as tasks:
                    first = tasks.create_task(model.ainvoke("first"))
                    await first_at_transport.wait()
                    second = tasks.create_task(model.ainvoke("second"))
                    done, _ = await asyncio.wait({second}, timeout=0.1)
                    self.assertFalse(done)
                    release_first.set()
                self.assertEqual(first.result().content, "ok")
                self.assertEqual(second.result().content, "ok")

        with meter_requests(meter), patch.dict(os.environ, OPENROUTER, clear=True):
            asyncio.run(asyncio.wait_for(request_pair(), timeout=5))
        self.assertIsNone(meter.exhausted)
        self.assertEqual(meter.balance, TokenBalance(900, 9000, 900, 100, 2, 0))

    def test_provider_overrun_still_permanently_stops_the_budget(self) -> None:
        meter = RequestBudget(TokenBalance(1000, 20_000, 0, 0, 0, 0), 8000, lambda _: None)
        ticket = meter.reserve(100)
        with self.assertRaisesRegex(ModelBudgetExhaustedError, "exceeded the declared request limit"):
            meter.settle(ticket, 100, 101, 201)
        with self.assertRaisesRegex(ModelBudgetExhaustedError, "exceeded the declared request limit"):
            meter.reserve(100)
        self.assertEqual(meter.balance, TokenBalance(899, 19_799, 100, 101, 1, 0))

    def test_missing_usage_or_transport_error_ends_the_in_flight_reservation(self) -> None:
        for failed in (False, True):
            with self.subTest(transport_failure=failed):
                self._check_pending_cleanup(failed=failed)

    def _check_pending_cleanup(self, *, failed: bool) -> None:
        meter = RequestBudget(TokenBalance(1000, 10_000, 0, 0, 0, 0), 8000, lambda _: None)

        def reply(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
            if failed:
                msg = "fixture transport failure"
                raise httpx2.ConnectError(msg, request=request)
            return _completion_reply(request, usage=False)

        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=reply) as wire,
        ):
            model = build_model()
            if failed:
                with self.assertRaises(APIConnectionError):
                    model.invoke("first")
            else:
                model.invoke("first")
            with self.assertRaisesRegex(ModelBudgetExhaustedError, "Global token budget cannot fund"):
                model.invoke("second")
        self.assertIsNotNone(meter.exhausted)
        self.assertEqual(wire.call_count, 1)
        cause = "request_error" if failed else "missing_usage"
        errors = ("OpenAIConnectionError", "APIConnectionError", "ConnectError") if failed else ()
        self.assertEqual(
            meter.balance, TokenBalance(0, 2000, 0, 0, 1, 1, (UnconfirmedRequest(1, "model", 1000, 8000, "unconfirmed", cause, errors),))
        )

    def test_interleaved_streams_settle_only_the_completed_request_once(self) -> None:
        meter = RequestBudget(TokenBalance(180, None, 0, 0, 0, 0), None, lambda _: None)
        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=_stream_reply),
        ):
            model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=120))
            completed, interrupted = model.stream("completed"), model.stream("interrupted")
            next(completed)
            next(interrupted)
            list(completed)
            list(interrupted)
        self.assertEqual(
            meter.balance, TokenBalance(53, None, 19, 67, 2, 1, (UnconfirmedRequest(2, "model", 60, None, "unconfirmed", "missing_usage"),))
        )

    def test_async_stream_settles_usage_on_a_repeated_finish_choice(self) -> None:
        meter = RequestBudget(TokenBalance(180, None, 0, 0, 0, 0), None, lambda _: None)

        async def consume() -> None:
            model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=120))
            completed, interrupted = model.astream("completed"), model.astream("interrupted")
            await anext(completed)
            await anext(interrupted)
            async for _ in completed:
                pass
            async for _ in interrupted:
                pass

        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.AsyncClient.send", autospec=True, side_effect=_stream_reply),
        ):
            asyncio.run(consume())
        self.assertEqual(
            meter.balance, TokenBalance(53, None, 19, 67, 2, 1, (UnconfirmedRequest(2, "model", 60, None, "unconfirmed", "missing_usage"),))
        )

    def test_abandoned_stream_keeps_its_reservation(self) -> None:
        meter = RequestBudget(TokenBalance(120, None, 0, 0, 0, 0), None, lambda _: None)
        with (
            meter_requests(meter),
            patch.dict(os.environ, OPENROUTER, clear=True),
            patch("httpx2.Client.send", autospec=True, side_effect=_stream_reply),
        ):
            model = configure_analysis_model(build_model(), AnalysisOptions(max_output_tokens=120))
            stream = model.stream("completed")
            next(stream)
            stream.close()
        record = UnconfirmedRequest(1, "model", 120, None, "unconfirmed", "stream_closed")
        self.assertEqual(meter.balance, TokenBalance(0, None, 0, 0, 1, 1, (record,)))
