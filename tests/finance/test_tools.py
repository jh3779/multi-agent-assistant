"""외부 HTTP와 Yahoo를 모킹하는 금융 데이터 회귀 테스트."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import requests
from pydantic import ValidationError

from app.schemas.finance import (
    FinanceQuestionRequest,
    GetExchangeRateInput,
    GetInterestRateInput,
    GetStockPriceInput,
)
from app.tools.finance import (
    GetExchangeRateTool,
    GetInterestRateTool,
    GetStockPriceTool,
    finance_settings,
)


class InputTests(unittest.TestCase):
    def test_currency_normalization(self):
        data = GetExchangeRateInput(base_currency=" usd ", target_currency="krw")
        self.assertEqual(
            data.model_dump(), {"base_currency": "USD", "target_currency": "KRW"}
        )

    def test_invalid_currency_codes(self):
        for code in ("", "   ", "US", "USDD", "달러", "123", "U$D"):
            with self.subTest(code=code), self.assertRaises(ValidationError):
                GetExchangeRateInput(base_currency=code, target_currency="KRW")

    def test_blank_inputs(self):
        for schema, field in (
            (FinanceQuestionRequest, "question"),
            (GetStockPriceInput, "ticker"),
            (GetInterestRateInput, "country"),
        ):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                schema.model_validate({field: " \t\n "})

    def test_question_trimmed_and_length_limited(self):
        self.assertEqual(FinanceQuestionRequest(question="  환율  ").question, "환율")
        with self.assertRaises(ValidationError):
            FinanceQuestionRequest(question="가" * 501)


class FinanceToolsTests(unittest.TestCase):
    def setUp(self):
        self.get = self.enterContext(patch("app.tools.finance.requests.get"))
        self.yahoo = self.enterContext(patch("app.tools.finance.yf.Ticker"))
        self.enterContext(patch.object(finance_settings, "ecos_api_key", "test-secret"))
        self.stock = GetStockPriceTool()
        self.fx = GetExchangeRateTool()
        self.interest = GetInterestRateTool()
        self.today = datetime.now(UTC).date()

    def rate_row(self, **kwargs):
        return {
            "base": "USD",
            "quote": "KRW",
            "rate": 1400.5,
            "date": self.today.isoformat(),
            **kwargs,
        }

    def exchange(self, payload):
        self.get.return_value.json.return_value = payload
        return json.loads(
            self.fx.invoke({"base_currency": " usd ", "target_currency": "krw"})
        )

    def interest_rows(self, rows):
        self.get.return_value.json.return_value = {"StatisticSearch": {"row": rows}}
        return json.loads(self.interest.invoke({"country": "한국"}))

    def test_stock_provenance_and_currency(self):
        self.yahoo.return_value.fast_info = {"last_price": 65000, "currency": "KRW"}
        result = json.loads(self.stock.invoke({"ticker": "삼성전자"}))
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["symbol"], "005930.KS")
        self.assertEqual(result["unit"], "KRW")
        self.assertEqual(result["value"], 65000)
        self.assertIn("005930.KS", result["source_url"])
        self.assertIsNone(result["as_of"])
        self.assertIsNotNone(datetime.fromisoformat(result["retrieved_at"]).tzinfo)

    def test_stock_lowercase_symbol_and_minor_currency_unit(self):
        self.yahoo.return_value.fast_info = {"last_price": 123, "currency": "GBp"}
        result = json.loads(self.stock.invoke({"ticker": "azn.l"}))
        self.yahoo.assert_called_once_with("AZN.L")
        self.assertEqual(result["unit"], "GBp")

    def test_index_uses_points(self):
        self.yahoo.return_value.fast_info = {"last_price": 2500, "currency": "KRW"}
        result = json.loads(self.stock.invoke({"ticker": "^KS11"}))
        self.assertEqual(result["unit"], "포인트")

    def test_unknown_ticker_does_not_call_yahoo(self):
        result = json.loads(self.stock.invoke({"ticker": "없는종목입니다"}))
        self.assertEqual(result["status"], "error")
        self.yahoo.assert_not_called()

    def test_stock_rejects_invalid_prices(self):
        for price in (None, float("nan"), float("inf"), 0, -1, True, "N/A"):
            with self.subTest(price=price):
                self.yahoo.return_value.fast_info = {
                    "last_price": price,
                    "currency": "USD",
                }
                result = json.loads(self.stock.invoke({"ticker": "AAPL"}))
                self.assertEqual(result["status"], "error")
                self.assertIsNone(result["value"])

    def test_stock_missing_currency_and_provider_failure(self):
        self.yahoo.return_value.fast_info = {"last_price": 100}
        self.assertEqual(
            json.loads(self.stock.invoke({"ticker": "AAPL"}))["status"], "error"
        )
        self.yahoo.side_effect = RuntimeError("private-provider-secret")
        output = self.stock.invoke({"ticker": "AAPL"})
        self.assertNotIn("private-provider-secret", output)
        self.assertEqual(json.loads(output)["status"], "error")

    def test_exchange_selects_matching_pair_and_ecb(self):
        result = self.exchange([self.rate_row(quote="JPY", rate=150), self.rate_row()])
        self.assertEqual(result["value"], 1400.5)
        self.assertEqual(result["unit"], "KRW/USD")
        self.assertEqual(result["as_of"], self.today.isoformat())
        self.assertEqual(
            self.get.call_args.kwargs["params"],
            {
                "base": "USD",
                "quotes": "KRW",
                "providers": "ecb",
            },
        )
        self.assertEqual(self.get.call_args.kwargs["timeout"], 5)

    def test_exchange_uses_latest_observation(self):
        result = self.exchange(
            [
                self.rate_row(),
                self.rate_row(
                    date=(self.today - timedelta(days=3)).isoformat(), rate=1300
                ),
            ]
        )
        self.assertEqual(result["value"], 1400.5)

    def test_exchange_rejects_malformed_payloads(self):
        for payload in (
            None,
            {},
            [],
            [None],
            [{}],
            [self.rate_row(quote="JPY")],
            [self.rate_row(rate=None)],
            [self.rate_row(rate="NaN")],
            [self.rate_row(rate=0)],
            [self.rate_row(rate=True)],
            [self.rate_row(date="2026-99-99")],
            [self.rate_row(date=(self.today + timedelta(days=1)).isoformat())],
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.exchange(payload)["status"], "error")

    def test_exchange_same_currency_is_identity(self):
        result = json.loads(
            self.fx.invoke({"base_currency": "KRW", "target_currency": "krw"})
        )
        self.assertEqual(result["value"], 1)
        self.assertIsNone(result["as_of"])
        self.assertEqual(result["source"], "동일 통화 환산")
        self.get.assert_not_called()

    def test_exchange_network_and_json_failures(self):
        for error in (requests.Timeout("secret"), requests.HTTPError("secret")):
            with self.subTest(error=error):
                self.get.side_effect = error
                result = self.exchange([])
                self.assertEqual(result["status"], "error")
                self.assertNotIn("secret", str(result))
        self.get.side_effect = None
        self.get.return_value.json.side_effect = ValueError("invalid JSON")
        self.assertEqual(self.exchange([])["status"], "error")

    def test_interest_selects_latest_not_last_row(self):
        month = self.today.strftime("%Y%m")
        previous = (self.today.replace(day=1) - timedelta(days=1)).strftime("%Y%m")
        result = self.interest_rows(
            [
                {"TIME": month, "DATA_VALUE": "2.50"},
                {"TIME": previous, "DATA_VALUE": "3.00"},
            ]
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["value"], 2.5)
        self.assertEqual(result["as_of"], month)
        self.assertEqual(result["unit"], "%")
        self.assertNotIn("test-secret", str(result))

    def test_interest_zero_is_valid(self):
        result = self.interest_rows(
            [{"TIME": self.today.strftime("%Y%m"), "DATA_VALUE": "0"}]
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["value"], 0)

    def test_interest_invalid_rows(self):
        month = self.today.strftime("%Y%m")
        for rows in (
            None,
            {},
            [],
            [None],
            [{}],
            [{"TIME": month, "DATA_VALUE": "NaN"}],
            [{"TIME": "202613", "DATA_VALUE": "2.5"}],
            [{"TIME": "999901", "DATA_VALUE": "2.5"}],
            [{"TIME": "200001", "DATA_VALUE": "2.5"}],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(self.interest_rows(rows)["status"], "error")

    def test_interest_provider_error_and_bad_json(self):
        for payload in (
            None,
            [],
            {"RESULT": {"MESSAGE": "test-secret"}},
            {"StatisticSearch": None},
        ):
            with self.subTest(payload=payload):
                self.get.return_value.json.return_value = payload
                result = self.interest.invoke({"country": "KR"})
                self.assertEqual(json.loads(result)["status"], "error")
                self.assertNotIn("test-secret", result)
        self.get.return_value.json.side_effect = ValueError("test-secret")
        self.assertEqual(
            json.loads(self.interest.invoke({"country": "KR"}))["status"], "error"
        )

    def test_interest_key_not_exposed_by_http_error(self):
        self.get.side_effect = requests.HTTPError(
            "https://ecos.bok.or.kr/api/test-secret"
        )
        result = self.interest.invoke({"country": "KR"})
        self.assertEqual(json.loads(result)["status"], "error")
        self.assertNotIn("test-secret", result)

    def test_interest_missing_key_or_unsupported_country(self):
        self.assertEqual(
            json.loads(self.interest.invoke({"country": "US"}))["status"], "error"
        )
        with patch.object(finance_settings, "ecos_api_key", None):
            self.assertEqual(
                json.loads(self.interest.invoke({"country": "KR"}))["status"], "error"
            )
        self.get.assert_not_called()
