"""在模型请求发出前预留跨阶段额度, 收到正式用量后结算."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, aclosing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from threading import Condition, get_ident
from typing import TYPE_CHECKING, Literal, TypeGuard, cast

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable  # noqa: TC002  # Pydantic 需解析注入模型的 Runnable 字段.
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr

from shader_deep.infrastructure.llm.evidence import attach_transport, current_evidence, observe_injection
from shader_deep.infrastructure.llm.openrouter import OpenRouterChatOpenAI, is_openrouter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, Sequence

    from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
    from langchain_core.language_models import LanguageModelInput
    from langchain_core.messages import AIMessageChunk, BaseMessage
    from langchain_core.outputs import ChatGenerationChunk, Generation
    from langchain_core.runnables import RunnableConfig
    from openai import BaseModel

DEFAULT_OUTPUT_BUDGET = 256_000
_DEFAULT_REQUEST_OUTPUT = 16_384
_DEFAULT_REQUEST_SLOTS = 3


class ModelBudgetExhaustedError(RuntimeError):
    """没有足够的全局额度发送下一次请求."""


class _BudgetBusyError(ModelBudgetExhaustedError):
    def __init__(self, meter: RequestBudget) -> None:
        self.meter = meter
        super().__init__("Global token budget is temporarily reserved by active requests")


_UnconfirmedReason = Literal["missing_usage", "invalid_usage", "stream_closed", "request_cancelled", "request_error", "stage_closed"]


@dataclass(frozen=True)
class UnconfirmedRequest:
    """一次尚未确认用量的物理请求, 仅保留运行和预留事实."""

    attempt: int
    stage: str
    reserved_output_tokens: int
    reserved_total_tokens: int | None
    receipt_status: Literal["pending", "unconfirmed"] = "pending"
    reason: _UnconfirmedReason | None = None
    error_types: tuple[str, ...] = ()


@dataclass(frozen=True)
class TokenBalance:
    """剩余可分配额度与服务端确认的耗用, 两者分开记录."""

    output: int
    total: int | None
    input_used: int
    output_used: int
    attempts: int
    unconfirmed: int
    unconfirmed_details: tuple[UnconfirmedRequest, ...] = ()


@dataclass(frozen=True, eq=False)
class _Reservation:
    meter: RequestBudget
    output: int
    total: int | None
    request: UnconfirmedRequest
    thread: int
    task: object


def _token_counts(prompt: object, completion: object, total: object) -> tuple[int, int, int] | None:
    if type(prompt) is not int or type(completion) is not int or type(total) is not int:
        return None
    if min(prompt, completion) < 0 or total < prompt + completion:
        return None
    return prompt, completion, total


class RequestBudget:
    """同一工作流的并发请求共享一把锁, 预留也随快照持久化."""

    def __init__(
        self,
        balance: TokenBalance,
        context_limit: int | None,
        save: Callable[[TokenBalance], None],
        *,
        stage: str = "model",
        workflow_output_total: int | None = None,
    ) -> None:
        """加载上次保存的余额及部署申明的总量上界."""
        self.balance = balance
        self.context_limit = context_limit
        self.save = save
        self.stage = stage
        self.workflow_output_total = workflow_output_total
        self._condition = Condition()
        self._in_flight: set[_Reservation] = set()
        self._async_waiters: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}
        self._closed = False
        self.exhausted: str | None = None

    def _persist(self, balance: TokenBalance) -> None:
        self.save(balance)
        self.balance = balance

    def _can_fund_request(self) -> bool:
        balance = self.balance
        return balance.output > 0 and (balance.total is None or (self.context_limit is not None and balance.total >= self.context_limit))

    def _temporarily_reserved(self) -> bool:
        return not self._closed and self.exhausted is None and not self._can_fund_request() and bool(self._in_flight)

    async def _await_capacity(self) -> None:
        with self._condition:
            if not self._temporarily_reserved():
                return
            ready = asyncio.Event()
            self._async_waiters[ready] = asyncio.get_running_loop()
        try:
            await ready.wait()
        finally:
            with self._condition:
                self._async_waiters.pop(ready, None)

    def reserve(self, requested: int, *, asynchronous: bool = False) -> _Reservation:
        """预留一次物理尝试。启用总量时按部署的完整上下文上界预留."""
        thread = get_ident()
        task = asyncio.current_task() if asynchronous else None
        with self._condition:
            while self._temporarily_reserved():
                self._wait_for_other_requests(thread, task, asynchronous=asynchronous)
            if self._closed:
                msg = "Workflow model stage has already closed"
                raise ModelBudgetExhaustedError(msg)
            if self.exhausted or not self._can_fund_request():
                self.exhausted = self.exhausted or "Global token budget cannot fund another model request"
                raise ModelBudgetExhaustedError(self.exhausted)
            return self._reserve(requested, thread, task)

    def _wait_for_other_requests(self, thread: int, task: object, *, asynchronous: bool) -> None:
        # 同一调用者可暂停一条流再发下一次请求, 此时不能等它自己继续结算.
        if any(ticket.thread == thread and (not asynchronous or ticket.task is task) for ticket in self._in_flight):
            msg = "Global token budget is temporarily reserved by an active request in this execution"
            raise ModelBudgetExhaustedError(msg)
        if asynchronous:
            raise _BudgetBusyError(self)
        self._condition.wait()

    def _reserve(self, requested: int, thread: int, task: object) -> _Reservation:
        b = self.balance
        total = self.context_limit if b.total is not None else None
        output = min(requested, b.output, total if total is not None else requested)
        remaining = b.total - total if b.total is not None and total is not None else None
        request = UnconfirmedRequest(b.attempts + 1, self.stage, output, total)
        ticket = _Reservation(self, output, total, request, thread, task)
        self._persist(
            replace(
                b,
                output=b.output - output,
                total=remaining,
                attempts=request.attempt,
                unconfirmed=b.unconfirmed + 1,
                unconfirmed_details=(*b.unconfirmed_details, request),
            )
        )
        if audit := current_evidence():
            audit.emit("reserved", reservation=request.attempt, output_reserved=output, total_reserved=total)
        self._in_flight.add(ticket)
        return ticket

    def settle(self, ticket: _Reservation, prompt: object, completion: object, total: object) -> None:
        """服务端未回传可用用量时保留整次预留, 不复用可能已消费的额度."""
        counts = _token_counts(prompt, completion, total)
        if counts is None:
            self.abandon(ticket, reason="invalid_usage")
            return
        with self._condition:
            if ticket not in self._in_flight:
                return
            try:
                self._settle(ticket, *counts)
            finally:
                self._release(ticket)

    def _settle(self, ticket: _Reservation, prompt: int, completion: int, total: int) -> None:
        b = self.balance
        remaining_total = b.total
        if remaining_total is not None and ticket.total is not None:
            remaining_total = max(0, remaining_total + ticket.total - total)
        self._persist(
            replace(
                b,
                output=max(0, b.output + ticket.output - completion),
                total=remaining_total,
                input_used=b.input_used + prompt,
                output_used=b.output_used + completion,
                unconfirmed=b.unconfirmed - 1,
                unconfirmed_details=tuple(row for row in b.unconfirmed_details if row.attempt != ticket.request.attempt),
            )
        )
        if audit := current_evidence():
            audit.emit("usage_confirmed", reservation=ticket.request.attempt, input_tokens=prompt, output_tokens=completion, total_tokens=total)
        if completion > ticket.output or (ticket.total is not None and total > ticket.total):
            self.exhausted = "Model usage exceeded the declared request limit; workflow archived"
            raise ModelBudgetExhaustedError(self.exhausted)

    def abandon(self, ticket: _Reservation, *, reason: _UnconfirmedReason = "missing_usage", error_types: tuple[str, ...] = ()) -> None:
        """结束在途占用, 保留已持久化的无回执额度."""
        with self._condition:
            if ticket not in self._in_flight:
                return
            try:
                balance = self.balance
                record = replace(ticket.request, receipt_status="unconfirmed", reason=reason, error_types=error_types)
                details = tuple(record if row.attempt == record.attempt else row for row in balance.unconfirmed_details)
                self._persist(replace(balance, unconfirmed_details=details))
                if audit := current_evidence():
                    audit.emit("usage_unconfirmed", reservation=record.attempt, reason=reason, errors=error_types)
            finally:
                self._release(ticket)

    def _release(self, ticket: _Reservation) -> None:
        self._in_flight.remove(ticket)
        if not self._temporarily_reserved():
            self._wake_waiters()

    def close(self) -> None:
        """结算阶段前停止旧账本, 迟到的异步清理不得覆盖下一阶段余额."""
        with self._condition:
            self._closed = True
            try:
                if self._in_flight:
                    pending = {ticket.request.attempt for ticket in self._in_flight}
                    details = tuple(
                        replace(row, receipt_status="unconfirmed", reason="stage_closed") if row.attempt in pending else row
                        for row in self.balance.unconfirmed_details
                    )
                    self._persist(replace(self.balance, unconfirmed_details=details))
            finally:
                self._in_flight.clear()
                self._wake_waiters()

    def _wake_waiters(self) -> None:
        self._condition.notify_all()
        for ready, loop in self._async_waiters.items():
            # 异步等待者可位于另一线程的事件循环, 或已随被关闭的循环结束.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(ready.set)
        self._async_waiters.clear()


_active: ContextVar[RequestBudget | None] = ContextVar("shader_request_budget", default=None)
_async_stream_exit: ContextVar[AsyncExitStack | None] = ContextVar("shader_async_stream_exit", default=None)


@contextmanager
def meter_requests(meter: RequestBudget) -> Iterator[None]:
    """将额度关联到当前阶段, 子请求继承同一个线程安全账本."""
    token = _active.set(meter)
    try:
        yield
    finally:
        _active.reset(token)


def budget_active() -> bool:
    """判断本次构造的模型是否使用逐请求预算."""
    return _active.get() is not None


def workflow_default_output_limit(default: int, *, workflow_output_total: int | None = None) -> int:
    """小预算的默认请求保留再发送两次的空间, 显式限额由调用方直接保留."""
    meter = _active.get()
    total = workflow_output_total if workflow_output_total is not None else meter.workflow_output_total if meter is not None else None
    return default if total is None else min(default, max(1, total // _DEFAULT_REQUEST_SLOTS))


def _positive(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass
class _RequestReceipt:
    asynchronous: bool
    ticket: _Reservation | None = None
    counts: tuple[int, int, int] | None = None
    invalid_usage: bool = False

    def record_usage(self, prompt: object, completion: object, total: object) -> None:
        counts = _token_counts(prompt, completion, total)
        if counts is not None:
            self.counts = counts
        else:
            self.invalid_usage = True

    def finish(self, error: BaseException | None = None) -> None:
        ticket = self.ticket
        if ticket is None:
            return
        if self.counts is not None:
            ticket.meter.settle(ticket, *self.counts)
            return
        reason, types = _unconfirmed_failure(error)
        if error is None and self.invalid_usage:
            reason = "invalid_usage"
        ticket.meter.abandon(ticket, reason=reason, error_types=types)


def _unconfirmed_failure(error: BaseException | None) -> tuple[_UnconfirmedReason, tuple[str, ...]]:
    if error is None:
        return "missing_usage", ()
    if isinstance(error, GeneratorExit):
        return "stream_closed", ()
    if isinstance(error, (KeyboardInterrupt, asyncio.CancelledError)):
        return "request_cancelled", (type(error).__name__,)
    types = []
    current: BaseException | None = error
    # 仅记录错误类型, 不把异常携带的服务地址、消息或请求正文写入账本.
    for _ in range(5):
        if current is None:
            break
        types.append(type(current).__name__)
        current = current.__cause__
    return "request_error", tuple(types)


@contextmanager
def _account_request(receipt: _RequestReceipt) -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        receipt.finish(error)
        raise
    else:
        receipt.finish()


class BudgetChatOpenAI(OpenRouterChatOpenAI):
    """为应用的 Chat Completions 请求加上真实传输额度与用量回执."""

    _receipt: _RequestReceipt | None = PrivateAttr(default=None)

    @contextmanager
    def _metered_request(self, *, asynchronous: bool = False) -> Iterator[BudgetChatOpenAI]:
        audit = current_evidence()
        if not budget_active() and audit is None:
            yield self
            return
        # 连接保持共享, 每个物理请求独占预留及最后的有效回执.
        request = self.model_copy()
        receipt = _RequestReceipt(asynchronous)
        request._receipt = receipt
        if audit is not None:
            attach_transport(request, audit, lambda: receipt.ticket.request.attempt if receipt.ticket else None, asynchronous=asynchronous)
        with _account_request(receipt):
            yield request
        if audit is not None and receipt.ticket is None:
            audit.emit("direct_usage", reported_tokens=receipt.counts, physical_attempt=audit.sends)

    def _convert_cached_generations(self, cache_val: list[Generation]) -> list[ChatGeneration]:
        result = super()._convert_cached_generations(cache_val)
        if audit := current_evidence():
            audit.cache_hit()
        return result

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: CallbackManagerForLLMRun | None = None, **kwargs: object
    ) -> ChatResult:
        with self._metered_request() as request:
            return super(BudgetChatOpenAI, request)._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _agenerate(
        self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: AsyncCallbackManagerForLLMRun | None = None, **kwargs: object
    ) -> ChatResult:
        while True:
            try:
                with self._metered_request(asynchronous=True) as request:
                    return await super(BudgetChatOpenAI, request)._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
            except _BudgetBusyError as error:
                await error.meter._await_capacity()

    def _stream(
        self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: CallbackManagerForLLMRun | None = None, **kwargs: object
    ) -> Iterator[ChatGenerationChunk]:
        with self._metered_request() as request:
            yield from super(BudgetChatOpenAI, request)._stream(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def astream(
        self,
        input: LanguageModelInput,  # noqa: A002  # 与 SDK 的公开关键字保持兼容.
        config: RunnableConfig | None = None,
        *,
        stop: list[str] | None = None,
        **kwargs: object,
    ) -> AsyncIterator[AIMessageChunk]:
        """异步流显式关闭时, 等待本次请求完成账本清理再返回."""
        source = cast("AsyncGenerator[AIMessageChunk, None]", super().astream(input, config, stop=stop, **kwargs))
        async with AsyncExitStack() as exit_stack:
            await exit_stack.enter_async_context(aclosing(source))
            while True:
                # 仅在迭代时关联底层流. 同一调用者交叉消费两条流时, 两个退出栈互不覆盖.
                token = _async_stream_exit.set(exit_stack)
                try:
                    chunk = await anext(source)
                except StopAsyncIteration:
                    break
                finally:
                    _async_stream_exit.reset(token)
                yield chunk

    def _astream(
        self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: AsyncCallbackManagerForLLMRun | None = None, **kwargs: object
    ) -> AsyncIterator[ChatGenerationChunk]:
        source = self._metered_astream(messages, stop, run_manager, **kwargs)
        exit_stack = _async_stream_exit.get()
        if exit_stack is not None:
            exit_stack.push_async_callback(source.aclose)
        return source

    async def _metered_astream(
        self, messages: list[BaseMessage], stop: list[str] | None, run_manager: AsyncCallbackManagerForLLMRun | None, **kwargs: object
    ) -> AsyncGenerator[ChatGenerationChunk, None]:
        while True:
            try:
                with self._metered_request(asynchronous=True) as request:
                    source = super(BudgetChatOpenAI, request)._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
                    async with aclosing(cast("AsyncGenerator[ChatGenerationChunk, None]", source)) as stream:
                        async for chunk in stream:
                            yield chunk
            except _BudgetBusyError as error:
                await error.meter._await_capacity()
            else:
                return

    def _get_request_payload(self, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: object) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        meter = _active.get()
        receipt = self._receipt
        if meter is None or receipt is None:
            return payload
        extra = dict(payload.get("extra_body") or {})
        limits = [source.get(key) for source in (payload, extra) for key in ("max_tokens", "max_completion_tokens")]
        requested = min((value for value in limits if _positive(value)), default=workflow_default_output_limit(_DEFAULT_REQUEST_OUTPUT))
        if payload.get("n", 1) != 1 or extra.get("n", 1) != 1 or self._use_responses_api(payload):
            msg = "Workflow budgets require one Chat Completions response per request"
            raise ValueError(msg)
        ticket = receipt.ticket = meter.reserve(requested, asynchronous=receipt.asynchronous)
        for key in ("max_tokens", "max_completion_tokens"):
            payload.pop(key, None)
            extra.pop(key, None)
        if self.model_name.lower().startswith("deepseek") or is_openrouter(self.openai_api_base):
            extra["max_tokens"] = ticket.output
        else:
            payload["max_completion_tokens"] = ticket.output
        if extra or "extra_body" in payload:
            payload["extra_body"] = extra
        if payload.get("stream"):
            payload["stream_options"] = {**(payload.get("stream_options") or {}), "include_usage": True}
        return payload

    def _create_chat_result(self, response: dict | BaseModel, generation_info: dict | None = None) -> ChatResult:
        data = response if isinstance(response, dict) else response.model_dump()
        self._record_usage(data.get("usage"))
        if audit := current_evidence():
            audit.received(data)
        return super()._create_chat_result(response, generation_info)

    def _record_usage(self, raw: object) -> None:
        receipt = self._receipt
        if receipt is not None and isinstance(raw, dict):
            receipt.record_usage(raw.get("prompt_tokens"), raw.get("completion_tokens"), raw.get("total_tokens"))
        elif receipt is not None and raw is not None:
            receipt.invalid_usage = True

    def _convert_chunk_to_generation_chunk(
        self, chunk: dict, default_chunk_class: type, base_generation_info: dict | None
    ) -> ChatGenerationChunk | None:
        choices = chunk.get("choices")
        if choices == [] or (choices and choices[0].get("finish_reason")):
            self._record_usage(chunk.get("usage"))
            if audit := current_evidence():
                audit.received(chunk)
        return super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)


class _InjectedModel(BaseChatModel):
    """让调用方注入的 LangChain 模型也逐次收到本工作流分配的输出上限."""

    source: BaseChatModel
    bound: Runnable | None = None

    @property
    def _llm_type(self) -> str:
        return self.source._llm_type

    def bind_tools(self, tools: Sequence, *, tool_choice: str | None = None, **kwargs: object) -> Runnable:
        bound = self.source.bind_tools(tools, tool_choice=tool_choice, **kwargs)
        return self.model_copy(update={"bound": bound})

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: CallbackManagerForLLMRun | None = None, **kwargs: object
    ) -> ChatResult:
        meter = _active.get()
        if meter is None:
            msg = "Injected workflow model must run inside its request budget"
            raise RuntimeError(msg)
        requested = kwargs.get("max_tokens")
        ticket = meter.reserve(requested if _positive(requested) else workflow_default_output_limit(_DEFAULT_REQUEST_OUTPUT))
        receipt = _RequestReceipt(asynchronous=False, ticket=ticket)
        arguments = {**kwargs, "max_tokens": ticket.output}
        runnable = self.bound or self.source
        config: RunnableConfig = {"metadata": {"workflow_parent_model_run": str(run_manager.run_id)}} if run_manager else {}
        with _account_request(receipt):
            observe_injection(messages, ticket.request.attempt, ticket.output)
            message = runnable.invoke(messages, config=config, stop=stop, **arguments)
            if not isinstance(message, AIMessage):
                msg = "Injected workflow model returned an invalid response"
                raise TypeError(msg)
            usage = message.usage_metadata
            if usage is not None:
                receipt.record_usage(usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"))
        return ChatResult(generations=[ChatGeneration(message=message)])


def workflow_model(model: BaseChatModel | None) -> BaseChatModel | None:
    """保留所注入的模型与连接, 对真实 SDK 禁用不可单独记账的内部重试."""
    if model is None or isinstance(model, _InjectedModel):
        return model
    if not isinstance(model, ChatOpenAI):
        return _InjectedModel(source=model)
    return _guarded_openai(model, disable_retries=True)


def observed_generation_model(model: BaseChatModel) -> BaseChatModel:
    """独立生成只适配原生客户端的可观测发送边界, 不更改重试及预算."""
    if type(model) in (ChatOpenAI, OpenRouterChatOpenAI):
        return _guarded_openai(cast("ChatOpenAI", model), disable_retries=False)
    return model


def _guarded_openai(model: ChatOpenAI, *, disable_retries: bool) -> BudgetChatOpenAI:
    sync = model.root_client.with_options(max_retries=0) if disable_retries else model.root_client
    asynchronous = model.root_async_client.with_options(max_retries=0) if disable_retries else model.root_async_client
    guarded = BudgetChatOpenAI.model_construct(**model.__dict__)
    # 普通客户端可能没有私有字段, 保留预算适配器自己的逐请求回执槽.
    guarded.__pydantic_private__ = {**(guarded.__pydantic_private__ or {}), **(model.__pydantic_private__ or {})}
    return guarded.model_copy(
        update={
            "root_client": sync,
            "client": sync.chat.completions,
            "root_async_client": asynchronous,
            "async_client": asynchronous.chat.completions,
            "max_retries": 0 if disable_retries else model.max_retries,
        }
    )
