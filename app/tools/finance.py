"""금융 데이터 조회 도구. 실패도 상태가 명시된 JSON 문자열로 반환한다."""

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import requests
import yfinance as yf
from langchain_core.tools.base import ArgsSchema
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.memory import resolve_ticker
from app.schemas.finance import (
    FinanceToolResult,
    GetExchangeRateInput,
    GetInterestRateInput,
    GetStockPriceInput,
)
from app.tools.base import BaseTool

FRANKFURTER_RATES_URL = "https://api.frankfurter.dev/v2/rates"
ECOS_SEARCH_URL = "https://ecos.bok.or.kr/api/StatisticSearch"
ECOS_BASE_RATE_STAT = "722Y001"
ECOS_BASE_RATE_ITEM = "0101000"
KOREA_ALIASES = {"KR", "KOR", "KOREA", "한국", "대한민국"}
REQUEST_TIMEOUT = 5


class FinanceToolSettings(BaseSettings):
    """금융 전용 설정. 공용 에이전트 설정과 분리한다."""

    ecos_api_key: str | None = None
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )


finance_settings = FinanceToolSettings()


def finite_number(value: Any, *, positive: bool = False) -> float:
    """결측값·불리언·NaN·무한대가 금융 수치로 전달되지 않게 한다."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise TypeError("숫자가 아닙니다.")
    number = float(value)
    if not math.isfinite(number) or (positive and number <= 0):
        raise ValueError("유효한 금융 수치가 아닙니다.")
    return number


def failure(message: str, source: str, source_url: str) -> str:
    # 원본 예외에는 ECOS 키를 포함한 요청 URL이 들어갈 수 있다.
    # 외부 응답의 오류 문구도 그대로 사용자나 LLM에 전달하지 않는다.
    return FinanceToolResult(
        status="error", message=message, source=source, source_url=source_url
    ).model_dump_json()


class GetStockPriceTool(BaseTool):
    name: str = "get_stock_price"
    description: str = (
        "주식·ETF·주가지수의 최근 가격을 조회합니다. "
        "한글 종목명 또는 Yahoo Finance 심볼을 넘기세요. "
        "예: 삼성전자, AAPL, ^KS11. 과거 날짜 조회는 지원하지 않습니다. "
        "결과 JSON의 status가 success일 때만 value를 사용하세요. "
        "unit, source_url을 함께 안내하고 retrieved_at을 시세 기준 시각으로 "
        "해석하지 마세요. 실시간 시세가 아니며 지연 정도는 시장에 따라 다릅니다."
    )
    args_schema: ArgsSchema | None = GetStockPriceInput

    def _run(self, ticker: str) -> str:
        source = "Yahoo Finance"
        source_url = "https://finance.yahoo.com/"
        symbol = resolve_ticker(ticker) or resolve_ticker(ticker.strip().upper())
        if symbol is None:
            return failure(
                "종목을 찾지 못했습니다. 정식 종목명이나 Yahoo Finance 심볼을 입력하세요.",
                source,
                source_url,
            )
        source_url = f"https://finance.yahoo.com/quote/{quote(symbol, safe='')}/"
        try:
            info = yf.Ticker(symbol).fast_info
            price = finite_number(info["last_price"], positive=True)
            currency = info["currency"]
            if not isinstance(currency, str) or not currency.strip():
                raise ValueError("통화 누락")
            # GBp 등 보조 통화 단위는 대소문자에 의미가 있어 원문을 유지한다.
            unit = "포인트" if symbol.startswith("^") else currency.strip()
        except Exception:  # noqa: BLE001
            # yfinance의 비공식 API는 예외 형식이 일정하지 않다.
            return failure(
                "가격 또는 통화 정보를 확인하지 못했습니다.", source, source_url
            )
        return FinanceToolResult(
            status="success",
            message="최근 조회 가능한 가격입니다. 실시간 및 시세 기준 시각은 보장하지 않습니다.",
            source=source,
            source_url=source_url,
            value=price,
            unit=unit,
            symbol=symbol,
        ).model_dump_json()


class GetExchangeRateTool(BaseTool):
    name: str = "get_exchange_rate"
    description: str = (
        "두 통화 사이의 ECB 기준 환율을 조회합니다. "
        "ISO 통화 코드(USD, KRW, JPY, EUR 등)를 사용하세요. "
        "'달러 환율'은 USD/KRW입니다. value는 기준 통화 1단위당 대상 통화 금액입니다. "
        "JSON의 status, as_of, source_url을 확인하세요. "
        "영업일 고시 환율로 실시간이나 은행 매매 환율과 다릅니다. "
        "ECB가 고시하지 않는 통화와 암호화폐는 지원하지 않습니다."
    )
    args_schema: ArgsSchema | None = GetExchangeRateInput

    def _run(self, base_currency: str, target_currency: str) -> str:
        base = base_currency.strip().upper()
        target = target_currency.strip().upper()
        source = "Frankfurter / European Central Bank"
        source_url = "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html"
        if base == target:
            return FinanceToolResult(
                status="success",
                message="동일 통화 간 환산 비율은 1입니다. 시장 고시값이 아닙니다.",
                source="동일 통화 환산",
                source_url="",
                value=1,
                unit=f"{target}/{base}",
            ).model_dump_json()
        try:
            res = requests.get(
                FRANKFURTER_RATES_URL,
                # v2 기본값은 혼합값이다. ECB 출처를 명시하려면 제공자를 제한한다.
                params={"base": base, "quotes": target, "providers": "ecb"},
                timeout=REQUEST_TIMEOUT,
            )
            res.raise_for_status()
            rows = res.json()
            if not isinstance(rows, list):
                raise TypeError("응답 형식 오류")
            if not rows:
                return failure(
                    "해당 통화 쌍의 고시 환율이 없습니다.", source, source_url
                )
            candidates = []
            for row in rows:
                if not isinstance(row, dict):
                    raise TypeError("응답 행 오류")
                if row.get("base") != base or row.get("quote") != target:
                    continue
                observed = date.fromisoformat(row["date"])
                if observed > datetime.now(UTC).date():
                    raise ValueError("미래 기준일")
                candidates.append((observed, finite_number(row["rate"], positive=True)))
            if not candidates:
                raise ValueError("요청과 다른 통화 쌍")
            observed, rate = max(candidates, key=lambda item: item[0])
        except requests.RequestException:
            return failure(
                "환율 서버 요청에 실패했습니다. 잠시 후 다시 시도하세요.",
                source,
                source_url,
            )
        except ValueError, TypeError, KeyError, OverflowError:
            return failure(
                "환율 응답의 통화·수치·기준일을 확인하지 못했습니다.",
                source,
                source_url,
            )
        return FinanceToolResult(
            status="success",
            message=f"1 {base}당 {target} 고시 환율입니다. 은행 수수료는 포함하지 않습니다.",
            source=source,
            source_url=source_url,
            as_of=observed.isoformat(),
            value=rate,
            unit=f"{target}/{base}",
        ).model_dump_json()


class GetInterestRateTool(BaseTool):
    name: str = "get_interest_rate"
    description: str = (
        "한국은행 정책금리(기준금리)를 조회합니다. 한국, KR, KOR을 넘기세요. "
        "국가가 생략되면 한국으로 봅니다. 다른 국가·예적금·대출 금리는 지원하지 않습니다. "
        "JSON의 status가 success일 때만 value(%)를 사용하고 as_of(YYYYMM)를 "
        "반드시 함께 안내하세요. ECOS 월 단위 통계라 금리 결정 직후 반영이 늦을 수 있습니다."
    )
    args_schema: ArgsSchema | None = GetInterestRateInput

    def _run(self, country: str) -> str:
        source = "한국은행 ECOS"
        source_url = "https://ecos.bok.or.kr/"
        if country.strip().upper() not in KOREA_ALIASES:
            return failure("현재 한국 기준금리만 지원합니다.", source, source_url)
        api_key = finance_settings.ecos_api_key
        if not api_key or not api_key.strip():
            return failure("ECOS_API_KEY 설정이 필요합니다.", source, source_url)
        today = datetime.now(UTC).date()
        start = (today - timedelta(days=365)).strftime("%Y%m")
        end = today.strftime("%Y%m")
        url = (
            f"{ECOS_SEARCH_URL}/{api_key}/json/kr/1/100/"
            f"{ECOS_BASE_RATE_STAT}/M/{start}/{end}/{ECOS_BASE_RATE_ITEM}"
        )
        try:
            res = requests.get(url, timeout=REQUEST_TIMEOUT)
            res.raise_for_status()
            payload = res.json()
            if not isinstance(payload, dict):
                raise TypeError("응답 형식 오류")
            if "StatisticSearch" not in payload:
                return failure(
                    "ECOS 조회 결과가 없습니다. API 키와 서비스 상태를 확인하세요.",
                    source,
                    source_url,
                )
            rows = payload["StatisticSearch"]["row"]
            if not isinstance(rows, list) or not rows:
                raise ValueError("빈 통계")
            candidates = []
            for row in rows:
                month = row["TIME"]
                if not isinstance(month, str) or len(month) != 6 or not month.isdigit():
                    raise ValueError("기준월 오류")
                date(int(month[:4]), int(month[4:]), 1)
                if not start <= month <= end:
                    raise ValueError("조회 범위를 벗어난 기준월")
                candidates.append((month, finite_number(row["DATA_VALUE"])))
            # 반환 순서에 의존하지 않아 오래된 행을 최신 금리로 안내하지 않는다.
            month, rate = max(candidates, key=lambda item: item[0])
        except requests.RequestException:
            return failure(
                "금리 서버 요청에 실패했습니다. 잠시 후 다시 시도하세요.",
                source,
                source_url,
            )
        except ValueError, TypeError, KeyError, OverflowError:
            return failure(
                "금리 응답의 수치·기준월을 확인하지 못했습니다.", source, source_url
            )
        return FinanceToolResult(
            status="success",
            message="한국은행 기준금리의 월 단위 최신 관측값입니다. 결정 직후에는 반영이 늦을 수 있습니다.",
            source=source,
            source_url=source_url,
            as_of=month,
            value=rate,
            unit="%",
        ).model_dump_json()
