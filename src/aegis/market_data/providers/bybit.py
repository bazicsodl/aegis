# src/aegis/market_data/providers/bybit.py
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import AsyncIterator

import aiohttp

from aegis.market_data.interfaces import MarketDataProvider
from aegis.market_data.models import (
    AssetClass,
    Candle,
    DataHealthStatus,
    InstrumentSpec,
    MarketType,
    Ticker,
    Timeframe,
)
from aegis.market_data.rate_limiter import AsyncTokenBucket
from aegis.market_data.validator import is_data_stale, to_utc, validate_and_normalize_candles

_BYBIT_INTERVALS: dict[Timeframe, str] = {
    Timeframe.M1: "1",
    Timeframe.M5: "5",
    Timeframe.M15: "15",
    Timeframe.H1: "60",
    Timeframe.H4: "240",
    Timeframe.D1: "D",
    Timeframe.W1: "W",
    Timeframe.MN1: "M",
}

_CATEGORY_MAP: dict[MarketType, str] = {
    MarketType.PERPETUAL: "linear",
    MarketType.SPOT: "spot",
}


class BybitMarketDataProvider(MarketDataProvider):
    name = "bybit"

    def __init__(
        self,
        rest_base_url: str | None = None,
        ws_linear_url: str = "wss://stream.bybitglobal.com/v5/public/linear",
        ws_spot_url: str = "wss://stream.bybitglobal.com/v5/public/spot",
        max_stale_seconds: float = 30.0,
        requests_per_second: float = 10.0,
    ) -> None:
        resolved_rest = rest_base_url or os.getenv("AEGIS_BYBIT_REST_URL") or "https://api.bybitglobal.com"
        self._rest_base_url = resolved_rest.rstrip("/")
        self._ws_linear_url = ws_linear_url
        self._ws_spot_url = ws_spot_url
        self._max_stale_seconds = max_stale_seconds
        self._limiter = AsyncTokenBucket(
            rate_per_second=requests_per_second,
            capacity=requests_per_second * 2,
        )
        self._last_seen: dict[str, datetime] = {}
        self._errors: dict[str, list[str]] = {}
        self._connected: dict[str, bool] = {}

    def _record_error(self, symbol: str, msg: str) -> None:
        bucket = self._errors.setdefault(symbol, [])
        bucket.append(msg)
        if len(bucket) > 50:
            del bucket[:-50]

    async def _get_json(self, path: str, params: dict[str, str | int]) -> dict:
        await self._limiter.acquire(1.0)
        url = f"{self._rest_base_url}{path}"
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                resp.raise_for_status()
                payload = await resp.json()
        if payload.get("retCode") != 0:
            raise RuntimeError(f"Bybit API error on {path}: {payload.get('retMsg')}")
        return payload["result"]

    async def get_instrument_spec(
        self,
        symbol: str,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> InstrumentSpec:
        category = _CATEGORY_MAP[market_type]
        result = await self._get_json(
            "/v5/market/instruments-info",
            {"category": category, "symbol": symbol.upper()},
        )
        items = result.get("list") or []
        if not items:
            raise ValueError(f"Instrument {symbol} not found on Bybit ({category}).")

        info = items[0]
        price_filter = info.get("priceFilter", {})
        lot_filter = info.get("lotSizeFilter", {})
        leverage_filter = info.get("leverageFilter", {})

        return InstrumentSpec(
            provider=self.name,
            symbol=info["symbol"],
            base_asset=info["baseCoin"],
            quote_asset=info["quoteCoin"],
            asset_class=AssetClass.CRYPTO,
            market_type=market_type,
            tick_size=Decimal(str(price_filter.get("tickSize", "0.01"))),
            qty_step=Decimal(str(lot_filter.get("qtyStep", lot_filter.get("basePrecision", "0.001")))),
            min_qty=Decimal(str(lot_filter.get("minOrderQty", "0.001"))),
            min_notional=Decimal(str(lot_filter.get("minNotionalValue", "5.0"))),
            max_leverage=Decimal(str(leverage_filter.get("maxLeverage", "1"))),
            is_24_7=True,
        )

    async def fetch_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start_time: datetime,
        end_time: datetime,
        market_type: MarketType = MarketType.PERPETUAL,
        limit: int = 1000,
    ) -> list[Candle]:
        category = _CATEGORY_MAP[market_type]
        interval = _BYBIT_INTERVALS[timeframe]
        start_ms = int(to_utc(start_time).timestamp() * 1000)
        end_ms = int(to_utc(end_time).timestamp() * 1000)

        result = await self._get_json(
            "/v5/market/kline",
            {
                "category": category,
                "symbol": symbol.upper(),
                "interval": interval,
                "start": start_ms,
                "end": end_ms,
                "limit": min(limit, 1000),
            },
        )

        step = timedelta(seconds=timeframe.seconds)
        raw_candles: list[Candle] = []
        for row in result.get("list", []):
            # Bybit kline row: [startTime, open, high, low, close, volume, turnover]
            open_dt = datetime.fromtimestamp(int(row[0]) / 1000.0, tz=timezone.utc)
            raw_candles.append(
                Candle(
                    provider=self.name,
                    symbol=symbol.upper(),
                    timeframe=timeframe,
                    open_time=open_dt,
                    close_time=open_dt + step,
                    open=Decimal(str(row[1])),
                    high=Decimal(str(row[2])),
                    low=Decimal(str(row[3])),
                    close=Decimal(str(row[4])),
                    volume=Decimal(str(row[5])),
                    quote_volume=Decimal(str(row[6])) if len(row) > 6 else None,
                    is_closed=True,
                )
            )

        validated = validate_and_normalize_candles(
            raw_candles,
            timeframe=timeframe,
            expected_start=start_time,
            expected_end=end_time,
        )
        if validated.valid_candles:
            self._last_seen[symbol.upper()] = validated.valid_candles[-1].close_time
        return validated.valid_candles

    async def fetch_ticker(
        self,
        symbol: str,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> Ticker:
        category = _CATEGORY_MAP[market_type]
        result = await self._get_json(
            "/v5/market/tickers",
            {"category": category, "symbol": symbol.upper()},
        )
        items = result.get("list") or []
        if not items:
            raise ValueError(f"Ticker not found for {symbol} on Bybit ({category}).")

        t = items[0]
        now_utc = datetime.now(timezone.utc)
        sym = symbol.upper()
        self._last_seen[sym] = now_utc

        funding_raw = t.get("fundingRate")
        oi_raw = t.get("openInterestValue") or t.get("openInterest")

        return Ticker(
            provider=self.name,
            symbol=sym,
            timestamp=now_utc,
            last_price=Decimal(str(t["lastPrice"])),
            bid_price=Decimal(str(t["bid1Price"])),
            ask_price=Decimal(str(t["ask1Price"])),
            volume_24h=Decimal(str(t.get("volume24h", "0"))),
            funding_rate=Decimal(str(funding_raw)) if funding_raw not in (None, "") else None,
            open_interest=Decimal(str(oi_raw)) if oi_raw not in (None, "") else None,
        )

    async def stream_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> AsyncIterator[Candle]:
        sym = symbol.upper()
        interval = _BYBIT_INTERVALS[timeframe]
        ws_url = self._ws_linear_url if market_type == MarketType.PERPETUAL else self._ws_spot_url
        topic = f"kline.{interval}.{sym}"
        step = timedelta(seconds=timeframe.seconds)
        backoff = 1.0

        while True:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(ws_url, heartbeat=20.0) as ws:
                        self._connected[sym] = True
                        backoff = 1.0
                        await ws.send_json({"op": "subscribe", "args": [topic]})

                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                data = json.loads(msg.data)
                                if data.get("topic") != topic:
                                    continue
                                for entry in data.get("data", []):
                                    open_dt = datetime.fromtimestamp(
                                        int(entry["start"]) / 1000.0,
                                        tz=timezone.utc,
                                    )
                                    now_utc = datetime.now(timezone.utc)
                                    self._last_seen[sym] = now_utc
                                    yield Candle(
                                        provider=self.name,
                                        symbol=sym,
                                        timeframe=timeframe,
                                        open_time=open_dt,
                                        close_time=open_dt + step,
                                        open=Decimal(str(entry["open"])),
                                        high=Decimal(str(entry["high"])),
                                        low=Decimal(str(entry["low"])),
                                        close=Decimal(str(entry["close"])),
                                        volume=Decimal(str(entry["volume"])),
                                        quote_volume=Decimal(str(entry["turnover"]))
                                        if "turnover" in entry
                                        else None,
                                        is_closed=bool(entry.get("confirm", False)),
                                    )
                            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                                break
            except asyncio.CancelledError:
                self._connected[sym] = False
                raise
            except Exception as exc:
                self._connected[sym] = False
                self._record_error(sym, str(exc))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    def health_status(self, symbol: str, now: datetime) -> DataHealthStatus:
        sym = symbol.upper()
        last_seen = self._last_seen.get(sym)
        stale = is_data_stale(last_seen, now, self._max_stale_seconds)
        age = (to_utc(now) - to_utc(last_seen)).total_seconds() if last_seen else None
        return DataHealthStatus(
            provider=self.name,
            symbol=sym,
            is_connected=self._connected.get(sym, False),
            last_message_at=last_seen,
            stale_seconds=age,
            is_stale=stale,
            errors=list(self._errors.get(sym, [])),
        )