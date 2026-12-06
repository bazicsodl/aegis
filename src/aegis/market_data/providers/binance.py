# src/aegis/market_data/providers/binance.py
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import os
from typing import Awaitable, Callable

import aiohttp

from aegis.market_data.models import (
    Candle,
    FeedHealthStatus,
    MarketType,
    Ticker,
    Timeframe,
)
from aegis.market_data.rate_limiter import AsyncRateLimiter

HttpGetJsonFn = Callable[[str, dict[str, str]], Awaitable[object]]

_INTERVAL_MAP: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.H1: "1h",
    Timeframe.H4: "4h",
    Timeframe.D1: "1d",
    Timeframe.W1: "1w",
    Timeframe.MN1: "1M",
}

_TIMEFRAME_SECONDS: dict[Timeframe, int] = {
    Timeframe.M1: 60,
    Timeframe.M5: 300,
    Timeframe.M15: 900,
    Timeframe.H1: 3600,
    Timeframe.H4: 14400,
    Timeframe.D1: 86400,
    Timeframe.W1: 604800,
    Timeframe.MN1: 2592000,
}


async def _default_http_get_json(url: str, params: dict[str, str]) -> object:
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    resp.raise_for_status()
                    return await resp.json()
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def parse_binance_kline_row(
    row: list[object],
    symbol: str,
    timeframe: Timeframe,
    market_type: MarketType = MarketType.SPOT,
    now: datetime | None = None,
) -> Candle:
    """
    Converts a single Binance REST kline array into a normalized AEGIS Candle.
    """
    if len(row) < 8:
        raise ValueError("Binance kline row must contain at least 8 fields.")

    open_ms = int(row[0])
    close_ms = int(row[6])
    open_time = datetime.fromtimestamp(open_ms / 1000.0, tz=timezone.utc)
    close_time = datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc)
    ref_now = now or datetime.now(timezone.utc)
    is_closed = ref_now >= close_time

    quote_vol = Decimal(str(row[7])) if row[7] is not None else None

    return Candle(
        provider="binance",
        symbol=symbol.upper(),
        timeframe=timeframe,
        open_time=open_time,
        close_time=close_time,
        open=Decimal(str(row[1])),
        high=Decimal(str(row[2])),
        low=Decimal(str(row[3])),
        close=Decimal(str(row[4])),
        volume=Decimal(str(row[5])),
        quote_volume=quote_vol,
        is_closed=is_closed,
    )


class BinanceMarketDataProvider:
    """
    Async market data provider for Binance Spot (api.binance.com) and
    USD-M Futures / Perpetuals (fapi.binance.com).
    """

    def __init__(
        self,
        rate_limiter: AsyncRateLimiter | None = None,
        http_get_json: HttpGetJsonFn = _default_http_get_json,
        stale_after_seconds: int = 120,
        spot_base_url: str | None = None,
        futures_base_url: str | None = None,
    ) -> None:
        self._rate_limiter = rate_limiter or AsyncRateLimiter(max_calls=10, period_seconds=1.0)
        self._http_get_json = http_get_json
        self._stale_after_seconds = stale_after_seconds
        self._spot_base_url = (
            spot_base_url
            or os.getenv("AEGIS_BINANCE_SPOT_BASE_URL")
            or "https://data-api.binance.vision"
        ).rstrip("/")
        self._futures_base_url = (
            futures_base_url
            or os.getenv("AEGIS_BINANCE_FUTURES_BASE_URL")
            or "https://fapi.binance.com"
        ).rstrip("/")
        self._last_update_by_key: dict[str, datetime] = {}

    def _base_url(self, market_type: MarketType) -> str:
        if market_type == MarketType.SPOT:
            return self._spot_base_url
        return self._futures_base_url

    def _klines_path(self, market_type: MarketType) -> str:
        if market_type == MarketType.SPOT:
            return "/api/v3/klines"
        return "/fapi/v1/klines"

    async def fetch_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int = 200,
        market_type: MarketType = MarketType.SPOT,
        now: datetime | None = None,
    ) -> list[Candle]:
        await self._rate_limiter.acquire()
        sym = symbol.upper()
        url = f"{self._base_url(market_type)}{self._klines_path(market_type)}"
        params = {
            "symbol": sym,
            "interval": _INTERVAL_MAP[timeframe],
            "limit": str(limit),
        }
        raw = await self._http_get_json(url, params)
        if not isinstance(raw, list):
            raise ValueError("Unexpected Binance klines payload format.")

        candles = [
            parse_binance_kline_row(row, symbol=sym, timeframe=timeframe, market_type=market_type, now=now)
            for row in raw
        ]
        candles.sort(key=lambda c: c.open_time)
        self._last_update_by_key[f"{market_type.value}:{sym}:{timeframe.value}"] = now or datetime.now(timezone.utc)
        return candles

    async def fetch_ticker(
        self,
        symbol: str,
        market_type: MarketType = MarketType.SPOT,
        now: datetime | None = None,
    ) -> Ticker:
        await self._rate_limiter.acquire()
        sym = symbol.upper()
        base = self._base_url(market_type)
        path = "/api/v3/ticker/bookTicker" if market_type == MarketType.SPOT else "/fapi/v1/ticker/bookTicker"
        raw = await self._http_get_json(f"{base}{path}", {"symbol": sym})
        if not isinstance(raw, dict):
            raise ValueError("Unexpected Binance bookTicker payload.")

        bid = Decimal(str(raw["bidPrice"]))
        ask = Decimal(str(raw["askPrice"]))
        mid = (bid + ask) / Decimal("2")
        ts = now or datetime.now(timezone.utc)
        self._last_update_by_key[f"{market_type.value}:{sym}:ticker"] = ts

        return Ticker(
            provider="binance",
            symbol=sym,
            bid=bid,
            ask=ask,
            last_price=mid,
            timestamp=ts,
        )

    def get_health_status(
        self,
        symbol: str,
        timeframe: Timeframe = Timeframe.M15,
        market_type: MarketType = MarketType.SPOT,
        now: datetime | None = None,
    ) -> FeedHealthStatus:
        sym = symbol.upper()
        key = f"{market_type.value}:{sym}:{timeframe.value}"
        last_seen = self._last_update_by_key.get(key)
        ref_now = now or datetime.now(timezone.utc)

        if last_seen is None:
            return FeedHealthStatus(
                provider="binance",
                symbol=sym,
                is_healthy=False,
                is_stale=True,
                last_update=None,
                reason="No data received yet from Binance feed.",
            )

        age_seconds = (ref_now - last_seen).total_seconds()
        tf_window = max(self._stale_after_seconds, _TIMEFRAME_SECONDS[timeframe] * 2)
        is_stale = age_seconds > tf_window
        return FeedHealthStatus(
            provider="binance",
            symbol=sym,
            is_healthy=not is_stale,
            is_stale=is_stale,
            last_update=last_seen,
            reason="Healthy" if not is_stale else f"Stale feed ({int(age_seconds)}s elapsed).",
        )