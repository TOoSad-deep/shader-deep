"""验证传输重试边界及生成轮次记账."""

from unittest import TestCase
from unittest.mock import Mock, call, patch

import httpx2
from langchain_core.exceptions import ModelAPIError, ModelConnectionError, OutputParserException
from pydantic import ValidationError

from shader_deep.infrastructure.llm.budget import ModelBudgetExhaustedError, RequestBudget, TokenBalance, meter_requests
from shader_deep.infrastructure.llm.transport import invoke_with_transport_retry, transport_failure_chain
from shader_deep.workflows.generation import run_generation
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture


class TransportRetryTests(TestCase):
    def test_recovers_within_retry_limit(self) -> None:
        operation = Mock(side_effect=[httpx2.RemoteProtocolError("断流"), ModelAPIError("服务暂不可用"), 42])
        with patch("shader_deep.infrastructure.llm.transport.sleep") as sleep:
            self.assertEqual(invoke_with_transport_retry(operation), 42)
        self.assertEqual(operation.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_propagates_final_transport_error(self) -> None:
        error = ModelAPIError("服务暂不可用")
        operation = Mock(side_effect=error)
        with patch("shader_deep.infrastructure.llm.transport.sleep") as sleep, self.assertRaises(ModelAPIError) as raised:
            invoke_with_transport_retry(operation, max_retries=1)
        self.assertIs(raised.exception, error)
        self.assertEqual(operation.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_transport_diagnostic_records_only_exception_types(self) -> None:
        connection = ModelConnectionError("service unavailable")
        connection.__cause__ = httpx2.ConnectError("private endpoint and request details")
        self.assertEqual(transport_failure_chain(connection), ["ModelConnectionError", "ConnectError"])
        self.assertEqual(transport_failure_chain(ValueError("invalid workflow input")), [])

    def test_does_not_retry_permanent_errors_or_interrupts(self) -> None:
        for error in (
            ValueError(),
            ValidationError.from_exception_data("无效", []),
            OutputParserException("无效"),
            ModelBudgetExhaustedError(),
            KeyboardInterrupt(),
        ):
            operation = Mock(side_effect=error)
            with self.subTest(error=type(error)), self.assertRaises(type(error)):
                invoke_with_transport_retry(operation)
            operation.assert_called_once_with()


class GenerationTransportRetryTests(GenerationFixture):
    def test_counts_two_requests_as_one_generation_turn(self) -> None:
        self.response = Mock(
            side_effect=[httpx2.RemoteProtocolError("断流"), self.call("stop_generation", {"reason": "需要明确背景", "next_action": "provide_input"})]
        )
        meter = RequestBudget(TokenBalance(100_000, None, 0, 0, 0, 0), None, lambda _: None)
        with meter_requests(meter), patch("langchain.agents.middleware.model_retry.time.sleep"):
            outcome = run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(outcome.stop_reason, "blocked")
        self.assertEqual(outcome.model_calls, 1)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]["messages"], self.requests[1]["messages"])
        self.assertEqual((meter.balance.attempts, meter.balance.unconfirmed, meter.balance.output_used), (2, 1, 1))
        self.assertEqual(meter.balance.output, 100_000 - self.requests[0]["max_completion_tokens"] - 1)

    def test_unconfirmed_request_can_exhaust_budget_before_retry(self) -> None:
        self.response = Mock(side_effect=httpx2.RemoteProtocolError("断流"))
        meter = RequestBudget(TokenBalance(1, None, 0, 0, 0, 0), None, lambda _: None)
        with (
            meter_requests(meter),
            patch("langchain.agents.middleware.model_retry.time.sleep") as sleep,
            self.assertRaises(ModelBudgetExhaustedError),
        ):
            run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual((meter.balance.attempts, meter.balance.unconfirmed, meter.balance.output), (1, 1, 0))
        sleep.assert_called_once()

    def test_standalone_generation_keeps_sdk_retry_limit(self) -> None:
        self.response = Mock(side_effect=httpx2.RemoteProtocolError("断流"))
        with patch("openai._base_client.time.sleep"), self.assertRaises(ModelConnectionError):
            run_generation(self.state, "G1", asset_root=self.root, options=self.options)
        self.assertEqual(len(self.requests), 3)
