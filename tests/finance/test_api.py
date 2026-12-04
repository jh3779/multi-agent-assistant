"""금융 HTTP/SSE 계약을 실제 FastAPI 라우팅으로 확인한다."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_finance_service
from app.routers.finance import router
from app.schemas.finance import FinanceStreamEvent
from app.services.finance import FinanceService


async def answer_chunks(question):
    yield "첫 줄\n"
    yield '둘째 줄 "인용"'


class FinanceAPITests(unittest.TestCase):
    def setUp(self):
        self.agent = Mock()
        self.agent.astream = answer_chunks
        self.agent.tool_results = ["[성공] 조회 근거"]
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_finance_service] = lambda: FinanceService(
            self.agent
        )
        self.client = self.enterContext(TestClient(app))

    def test_ask_preserves_answer_and_evidence_contract(self):
        response = self.client.post("/finance/ask", json={"question": " 주가 "})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "question": "주가",
                "answer": '첫 줄\n둘째 줄 "인용"',
                "tool_results": ["[성공] 조회 근거"],
            },
        )

    def test_sse_preserves_json_frames_and_done(self):
        response = self.client.get("/finance/stream", params={"question": "주가"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        events = [
            json.loads(line.removeprefix("data: "))
            for line in response.text.splitlines()
            if line
        ]
        self.assertEqual(
            [event["type"] for event in events], ["answer", "answer", "done"]
        )
        self.assertEqual(events[0]["text"], "첫 줄\n")

    def test_both_endpoints_reject_blank_and_overlong_questions(self):
        for question in ("", "  \n\t ", "가" * 501):
            with self.subTest(question=question):
                self.assertEqual(
                    self.client.post(
                        "/finance/ask", json={"question": question}
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    self.client.get(
                        "/finance/stream", params={"question": question}
                    ).status_code,
                    422,
                )


class FinanceStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = Mock()
        self.agent.astream = answer_chunks
        self.service = FinanceService(self.agent)

    async def test_disconnect_stops_without_done(self):
        disconnected = AsyncMock(return_value=True)
        events = [
            event async for event in self.service.astream_sse("주가", disconnected)
        ]
        self.assertEqual(events, [])
        disconnected.assert_awaited_once()

    async def test_stream_failure_sends_generic_error_without_done(self):
        async def broken(question):
            yield "답변 일부"
            raise RuntimeError("private-api-key")

        self.agent.astream = broken
        with self.assertLogs("app.services.finance", level="ERROR"):
            frames = [frame async for frame in self.service.astream_sse("주가")]
        events = [json.loads(frame.removeprefix("data: ")) for frame in frames]
        self.assertEqual([event["type"] for event in events], ["answer", "error"])
        self.assertNotIn("private-api-key", "".join(frames))

    async def test_cancellation_propagates(self):
        async def cancelled(question):
            raise asyncio.CancelledError()
            yield ""  # pragma: no cover

        self.agent.astream = cancelled
        with self.assertRaises(asyncio.CancelledError):
            _ = [frame async for frame in self.service.astream_sse("주가")]

    async def test_sse_escapes_newlines(self):
        frame = self.service.to_sse(FinanceStreamEvent(type="answer", text="a\nb"))
        self.assertEqual(len(frame.splitlines()), 2)
        self.assertEqual(json.loads(frame[6:])["text"], "a\nb")
