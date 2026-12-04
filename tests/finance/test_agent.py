"""모델과 도구를 모킹해 실제 호출·비용 없이 금융 파이프라인을 검증한다."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.messages import AIMessage, ToolMessage
from langchain_openai import ChatOpenAI

from app.llms.business_agent import (
    MAX_ANSWER_ATTEMPTS,
    MAX_TOOL_CALLS,
    MAX_TOOL_ROUNDS,
    UNVERIFIED_ANSWER,
    BusinessAgent,
    ToolSelectAgent,
)
from app.schemas.evaluation import AnswerEvaluation
from app.schemas.finance import FinanceToolResult
from app.tools.finance import GetStockPriceTool


def model():
    # 클라이언트 구성만 한다. 모든 ainvoke는 테스트별로 교체한다.
    return ChatOpenAI(model="gpt-4o-mini", api_key="test-only", max_retries=0)


def calls(*items):
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": str(index), "type": "tool_call"}
            for index, (name, args) in enumerate(items)
        ],
    )


def quote_result():
    return FinanceToolResult(
        status="success",
        message="시세 기준 시각 미확인",
        source="Yahoo Finance",
        source_url="https://finance.yahoo.com/quote/AAPL/",
        value=100,
        unit="USD",
    ).model_dump_json()


def evaluation(**overrides):
    return AnswerEvaluation.model_validate(
        {
            "reason": "검증 결과",
            "unsupported_numbers": [],
            "hides_tool_failure": False,
            "answers_question": True,
            "is_valid": True,
            **overrides,
        }
    )


class ToolSelectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tool = Mock(name="stock")
        self.tool.name = "get_stock_price"
        self.tool.ainvoke = AsyncMock(return_value=quote_result())
        self.agent = ToolSelectAgent(model(), [GetStockPriceTool()])
        self.agent.tools_by_name = {"get_stock_price": self.tool}
        self.llm = AsyncMock()
        self.agent.model_with_tools = self.llm

    async def test_duplicate_calls_share_result_and_preserve_tool_messages(self):
        response = calls(("get_stock_price", {"ticker": "AAPL"}))
        self.llm.ainvoke.side_effect = [response, response, AIMessage(content="done")]
        results = await self.agent.collect("애플 주가")
        self.tool.ainvoke.assert_awaited_once_with({"ticker": "AAPL"})
        self.assertEqual(len(results), 1)
        messages = self.llm.ainvoke.call_args.args[0]
        tool_messages = [
            message for message in messages if isinstance(message, ToolMessage)
        ]
        self.assertEqual(len(tool_messages), 2)
        self.assertEqual(tool_messages[0].content, tool_messages[1].content)

    async def test_cache_is_request_scoped(self):
        self.llm.ainvoke.side_effect = [
            calls(("get_stock_price", {"ticker": "AAPL"})),
            AIMessage(content=""),
            calls(("get_stock_price", {"ticker": "AAPL"})),
            AIMessage(content=""),
        ]
        await self.agent.collect("첫 요청")
        await self.agent.collect("다음 요청")
        self.assertEqual(self.tool.ainvoke.await_count, 2)

    async def test_unknown_tool_does_not_abort_following_call(self):
        self.llm.ainvoke.side_effect = [
            calls(
                ("unknown", {}),
                ("get_stock_price", {"ticker": "AAPL"}),
            ),
            AIMessage(content=""),
        ]
        results = await self.agent.collect("주가")
        self.assertTrue(results[0].startswith("[실패]"))
        self.assertTrue(results[1].startswith("[성공]"))

    async def test_invalid_arguments_are_isolated(self):
        self.agent.tools_by_name = {"get_stock_price": GetStockPriceTool()}
        result = await self.agent.execute_tool("get_stock_price", {"ticker": "  "})
        self.assertIn("입력 형식", result)

    async def test_exceptions_do_not_expose_credentials(self):
        self.tool.ainvoke.side_effect = RuntimeError("secret-api-key")
        result = await self.agent.execute_tool("get_stock_price", {"ticker": "AAPL"})
        self.assertTrue(result.startswith("[실패]"))
        self.assertNotIn("secret-api-key", result)

    async def test_timeout_is_reported_and_async_tool_cancelled(self):
        cancelled = asyncio.Event()

        async def blocked(_):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.tool.ainvoke.side_effect = blocked
        with patch("app.llms.business_agent.TOOL_TIMEOUT_SECONDS", 0.01):
            result = await self.agent.execute_tool(
                "get_stock_price", {"ticker": "AAPL"}
            )
        self.assertIn("제한 시간", result)
        self.assertTrue(cancelled.is_set())

    async def test_cancellation_is_not_converted_to_failure(self):
        self.tool.ainvoke.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.agent.execute_tool("get_stock_price", {"ticker": "AAPL"})

    async def test_per_request_call_budget(self):
        self.llm.ainvoke.return_value = calls(
            *[
                ("get_stock_price", {"ticker": f"T{index}"})
                for index in range(MAX_TOOL_CALLS + 3)
            ]
        )
        results = await self.agent.collect("많은 종목")
        self.assertEqual(self.tool.ainvoke.await_count, MAX_TOOL_CALLS)
        self.assertIn("호출 한도", results[-1])
        self.llm.ainvoke.assert_awaited_once()

    async def test_tool_round_limit_even_with_duplicate_calls(self):
        self.llm.ainvoke.return_value = calls(("get_stock_price", {"ticker": "AAPL"}))
        await self.agent.collect("주가")
        self.assertEqual(self.llm.ainvoke.await_count, MAX_TOOL_ROUNDS)
        self.tool.ainvoke.assert_awaited_once()

    async def test_explicit_error_status_not_korean_substring(self):
        self.tool.ainvoke.return_value = FinanceToolResult(
            status="error",
            message="지원하지 않는 국가입니다.",
            source="ECOS",
            source_url="",
        ).model_dump_json()
        result = await self.agent.execute_tool("get_stock_price", {})
        self.assertTrue(result.startswith("[실패]"))

    async def test_malformed_finance_result_not_forwarded(self):
        for content in ("secret-raw-body", "{}", '{"status":"success"}'):
            with self.subTest(content=content):
                self.tool.ainvoke.return_value = content
                result = await self.agent.execute_tool("get_stock_price", {})
                self.assertTrue(result.startswith("[실패]"))
                self.assertNotIn(content, result)

    async def test_web_search_error_or_empty_results(self):
        search = Mock()
        search.ainvoke = AsyncMock()
        self.agent.tools_by_name["web_search"] = search
        for payload in ({"error": "private-key"}, {"results": []}, {}):
            with self.subTest(payload=payload):
                search.ainvoke.return_value = payload
                result = await self.agent.execute_tool("web_search", {"query": "금융"})
                self.assertTrue(result.startswith("[실패]"))
                self.assertNotIn("private-key", result)
        search.ainvoke.return_value = {
            "results": [{"title": "공식 자료", "content": "자료"}]
        }
        self.assertTrue(
            (await self.agent.execute_tool("web_search", {})).startswith("[성공]")
        )


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = BusinessAgent(model())
        self.collect = self.enterContext(
            patch.object(
                self.agent.tool_agent,
                "collect",
                new_callable=AsyncMock,
                return_value=["[성공] 근거"],
            )
        )
        self.write = self.enterContext(
            patch.object(
                self.agent.writer_agent,
                "write",
                new_callable=AsyncMock,
                return_value="검증된 답변",
            )
        )
        self.evaluate = self.enterContext(
            patch.object(
                self.agent.evaluator_agent,
                "answer_validation",
                new_callable=AsyncMock,
                return_value=evaluation(),
            )
        )
        self.enterContext(patch("app.llms.business_agent.ANSWER_CHUNK_DELAY", 0))

    async def answer(self):
        return "".join([chunk async for chunk in self.agent.astream("질문")])

    async def test_validated_answer_is_streamed(self):
        self.assertEqual(await self.answer(), "검증된 답변")
        self.write.assert_awaited_once()

    async def test_rewrite_receives_feedback_and_only_valid_answer_is_streamed(self):
        self.write.side_effect = ["잘못된 9999원", "수정된 답변"]
        self.evaluate.side_effect = [
            evaluation(is_valid=False, unsupported_numbers=["9999원"]),
            evaluation(),
        ]
        self.assertEqual(await self.answer(), "수정된 답변")
        self.assertIn("9999원", self.write.call_args.args[2])

    async def test_rejected_final_answer_is_never_streamed(self):
        self.write.return_value = "근거 없는 9999원"
        self.evaluate.return_value = evaluation(is_valid=False)
        answer = await self.answer()
        self.assertEqual(answer, UNVERIFIED_ANSWER)
        self.assertNotIn("9999", answer)
        self.assertEqual(self.write.await_count, MAX_ANSWER_ATTEMPTS)

    async def test_inconsistent_evaluator_cannot_approve(self):
        for flags in (
            {"unsupported_numbers": ["9999"]},
            {"hides_tool_failure": True},
            {"answers_question": False},
        ):
            with self.subTest(flags=flags):
                self.evaluate.return_value = evaluation(**flags)
                self.assertEqual(await self.answer(), UNVERIFIED_ANSWER)

    async def test_empty_answer_cannot_be_approved(self):
        self.write.return_value = "  "
        self.assertEqual(await self.answer(), UNVERIFIED_ANSWER)

    async def test_failed_next_request_does_not_keep_old_evidence(self):
        await self.answer()
        self.collect.side_effect = RuntimeError("model unavailable")
        with self.assertRaises(RuntimeError):
            await self.answer()
        self.assertEqual(self.agent.tool_results, [])
