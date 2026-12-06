# src/aegis/market_data/ws_streams.py
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Protocol

import aiohttp

from aegis.market_data.models import Candle, MarketType, Timeframe
from aegis.market_data.store import MarketDataStore
from aegis.market_data.validator import CandleValidator
from aegis.storage.postgres import PostgresPersistenceStore
from aegis.storage.redis_cache import RedisStateCache

_BYBIT_INTERVAL_TO_TF: dict[str, Timeframe] = {
    "1": Timeframe.M1,
    "5": Timeframe.M5,
    "15": Timeframe.M15,
    "60": Timeframe.H1,
    "240": Timeframe.H4,
    "D": Timeframe.D1,
    "W": Timeframe.W1,
    "M": Timeframe.MN1,
}

_BINANCE_INTERVAL_TO_TF: dict[str, Timeframe] = {
    "1m": Timeframe.M1,
    "5m": Timeframe.M5,
    "15m": Timeframe.M15,
    "1h": Timeframe.H1,
    "4h": Timeframe.H4,
    "1d": Timeframe.D1,
    "1w": Timeframe.W1,
    "1M": Timeframe.MN1,
}

_TF_TO_BINANCE_INTERVAL: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.H1: "1h",
    Timeframe.H4: "4h",
    Timeframe.D1: "1d",
    Timeframe.W1: "1w",
    Timeframe.MN1: "1M",
}


class WsMessageTransport(Protocol):
    async def messages(self, url: str, subscribe_payload: dict[str, object] | None = None) -> AsyncIterator[str]: ...


class AiohttpWsTransport:
    async def messages(
        self,
        url: str,
        subscribe_payload: dict[str, object] | None = None,
    ) -> AsyncIterator[str]:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(url, heartbeat=20.0) as ws:
                if subscribe_payload is not None:
                    await ws.send_json(subscribe_payload)
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        yield msg.data
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break


def build_bybit_ws_url(market_type: MarketType = MarketType.SPOT, testnet: bool = False) -> str:
    host = "stream-testnet.bybit.com" if testnet else "stream.bybit.com"
    category = "spot" if market_type == MarketType.SPOT else "linear"
    return f"wss://{host}/v5/public/{category}"


def build_binance_ws_url(
    symbol: str,
    timeframe: Timeframe,
    market_type: MarketType = MarketType.SPOT,
    testnet: bool = False,
) -> str:
    sym = symbol.lower()
    interval = _TF_TO_BINANCE_INTERVAL[timeframe]
    if market_type == MarketType.SPOT:
        base = "wss://testnet.binance.vision/ws" if testnet else "wss://stream.binance.com:9443/ws"
    else:
        base = "wss://stream.binancefuture.com/ws" if testnet else "wss://fstream.binance.com/ws"
    return f"{base}/{sym}@kline_{interval}"


def parse_bybit_ws_kline_message(raw_message: str | dict[str, object]) -> list[Candle]:
    payload = json.loads(raw_message) if isinstance(raw_message, str) else raw_message
    if not isinstance(payload, dict):
        return []
    topic = str(payload.get("topic", ""))
    if not topic.startswith("kline."):
        return []
    parts = topic.split(".")
    if len(parts) < 3:
        return []
    tf = _BYBIT_INTERVAL_TO_TF.get(parts[1])
    symbol = parts[2].upper()
    if tf is None:
        return []

    items = payload.get("data")
    if not isinstance(items, list):
        return []

    candles: list[Candle] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        open_time = datetime.fromtimestamp(int(item["start"]) / 1000.0, tz=timezone.utc)
        close_time = datetime.fromtimestamp(int(item["end"]) / 1000.0, tz=timezone.utc)
        candles.append(
            Candle(
                provider="bybit",
                symbol=symbol,
                timeframe=tf,
                open_time=open_time,
                close_time=close_time,
                open=Decimal(str(item["open"])),
                high=Decimal(str(item["high"])),
                low=Decimal(str(item["low"])),
                close=Decimal(str(item["close"])),
                volume=Decimal(str(item["volume"])),
                quote_volume=Decimal(str(item["turnover"])) if item.get("turnover") is not None else None,
                is_closed=bool(item.get("confirm", False)),
            )
        )
    return candles


def parse_binance_ws_kline_message(raw_message: str | dict[str, object]) -> list[Candle]:
    payload = json.loads(raw_message) if isinstance(raw_message, str) else raw_message
    if not isinstance(payload, dict):
        return []
    k = payload.get("k")
    if not isinstance(k, dict):
        return []
    interval = str(k.get("i", ""))
    tf = _BINANCE_INTERVAL_TO_TF.get(interval)
    symbol = str(k.get("s", payload.get("s", ""))).upper()
    if tf is None or not symbol:
        return []

    open_time = datetime.fromtimestamp(int(k["t"]) / 1000.0, tz=timezone.utc)
    close_time = datetime.fromtimestamp(int(k["T"]) / 1000.0, tz=timezone.utc)
    return [
        Candle(
            provider="binance",
            symbol=symbol,
            timeframe=tf,
            open_time=open_time,
            close_time=close_time,
            open=Decimal(str(k["o"])),
            high=Decimal(str(k["h"])),
            low=Decimal(str(k["l"])),
            close=Decimal(str(k["c"])),
            volume=Decimal(str(k["v"])),
            quote_volume=Decimal(str(k["q"])) if k.get("q") is not None else None,
            is_closed=bool(k.get("x", False)),
        )
    ]


@dataclass(frozen=True)
class WsKlineSubscription:
    provider: str  # "bybit" | "binance"
    symbol: str
    timeframe: Timeframe
    market_type: MarketType = MarketType.SPOT
    testnet: bool = True
    closed_only: bool = False


class WebSocketKlineIngestor:
    """
    Consumes async WebSocket kline messages for Bybit or Binance, filters/normalizes
    Candles, updates MarketDataStore, and optionally writes to Postgres and Redis.
    """

    def __init__(
        self,
        store: MarketDataStore,
        transport: WsMessageTransport | None = None,
        validator: CandleValidator | None = None,
        postgres_store: PostgresPersistenceStore | None = None,
        redis_cache: RedisStateCache | None = None,
        parser_override: Callable[[str], list[Candle]] | None = None,
    ) -> None:
        self._store = store
        self._transport = transport or AiohttpWsTransport()
        self._validator = validator or CandleValidator()
        self._postgres_store = postgres_store
        self._redis_cache = redis_cache
        self._parser_override = parser_override

    def _parse(self, provider: str, raw_msg: str) -> list[Candle]:
        if self._parser_override is not None:
            return self._parser_override(raw_msg)
        if provider == "bybit":
            return parse_bybit_ws_kline_message(raw_msg)
        if provider == "binance":
            return parse_binance_ws_kline_message(raw_msg)
        raise ValueError(f"Unsupported WebSocket provider '{provider}'.")

    async def consume_stream(
        self,
        sub: WsKlineSubscription,
        max_messages: int | None = None,
    ) -> int:
        sym = sub.symbol.upper()
        if sub.provider == "bybit":
            url = build_bybit_ws_url(market_type=sub.market_type, testnet=sub.testnet)
            tf_code = next(k for k, v in _BYBIT_INTERVAL_TO_TF.items() if v == sub.timeframe)
            subscribe_payload: dict[str, object] | None = {
                "op": "subscribe",
                "args": [f"kline.{tf_code}.{sym}"],
            }
        elif sub.provider == "binance":
            url = build_binance_ws_url(
                symbol=sym,
                timeframe=sub.timeframe,
                market_type=sub.market_type,
                testnet=sub.testnet,
            )
            subscribe_payload = None
        else:
            raise ValueError(f"Unsupported WebSocket provider '{sub.provider}'.")

        ingested_total = 0
        seen = 0
        async for raw_msg in self._transport.messages(url, subscribe_payload):
            parsed = self._parse(sub.provider, raw_msg)
            if not parsed:
                continue
            seen += 1
            if sub.closed_only:
                parsed = [c for c in parsed if c.is_closed]
            if parsed:
                now = datetime.now(timezone.utc)
                val = self._validator.validate_candles(parsed, timeframe=sub.timeframe, now=now)
                valid = val.valid_candles
                if valid:
                    count = self._store.upsert_candles(sub.provider, sym, sub.timeframe, valid)
                    ingested_total += count
                    if self._postgres_store is not None:
                        await self._postgres_store.upsert_candles(valid)
                    if self._redis_cache is not None:
                        latest = valid[-1]
                        await self._redis_cache.set_json(
                            f"ws_candle:{sub.provider}:{sym}:{sub.timeframe.value}",
                            {
                                "open_time": latest.open_time.isoformat(),
                                "close_time": latest.close_time.isoformat(),
                                "close": str(latest.close),
                                "is_closed": latest.is_closed,
                            },
                            ttl_seconds=600,
                        )
            if max_messages is not None and seen >= max_messages:
                break
        return ingested_total