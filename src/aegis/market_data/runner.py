# src/aegis/market_data/runner.py
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import inspect
from typing import Awaitable, Callable, Protocol

from aegis.market_data.models import Candle, MarketType, Timeframe
from aegis.market_data.store import MarketDataStore
from aegis.market_data.validator import CandleValidator, to_utc
from aegis.storage.postgres import PostgresPersistenceStore
from aegis.storage.redis_cache import RedisStateCache

_FALLBACK_TF_SECONDS: dict[Timeframe, int] = {
    Timeframe.M1: 60,
    Timeframe.M5: 300,
    Timeframe.M15: 900,
    Timeframe.H1: 3600,
    Timeframe.H4: 14400,
    Timeframe.D1: 86400,
    Timeframe.W1: 604800,
    Timeframe.MN1: 2592000,
}


def _timeframe_seconds(timeframe: Timeframe) -> int:
    sec = getattr(timeframe, "seconds", None)
    if isinstance(sec, (int, float)) and sec > 0:
        return int(sec)
    return _FALLBACK_TF_SECONDS.get(timeframe, 900)


class CandleSourceProvider(Protocol):
    async def fetch_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start_time: datetime,
        end_time: datetime,
        market_type: MarketType = MarketType.PERPETUAL,
        limit: int = 1000,
    ) -> list[Candle]: ...


@dataclass(frozen=True)
class FeedSubscription:
    provider_name: str
    symbol: str
    timeframe: Timeframe
    market_type: MarketType = MarketType.PERPETUAL
    limit: int = 120


@dataclass
class FeedCycleReport:
    started_at: datetime
    completed_at: datetime
    ingested_by_sub: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class LiveMarketFeedRunner:
    """
    Runs bounded or continuous background ingestion cycles for configured
    exchange providers, symbols, and timeframes.
    """

    def __init__(
        self,
        providers: dict[str, CandleSourceProvider],
        subscriptions: list[FeedSubscription],
        store: MarketDataStore,
        validator: CandleValidator | None = None,
        postgres_store: PostgresPersistenceStore | None = None,
        redis_cache: RedisStateCache | None = None,
        poll_interval_seconds: float = 15.0,
        on_cycle_complete: Callable[[FeedCycleReport], Awaitable[None]] | None = None,
    ) -> None:
        self._providers = providers
        self._subscriptions = subscriptions
        self._store = store
        self._validator = validator or CandleValidator()
        self._postgres_store = postgres_store
        self._redis_cache = redis_cache
        self._poll_interval_seconds = poll_interval_seconds
        self._on_cycle_complete = on_cycle_complete
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def run_once(self, now: datetime | None = None) -> FeedCycleReport:
        started = to_utc(now) if now is not None else datetime.now(timezone.utc)
        ingested_by_sub: dict[str, int] = {}
        errors: list[str] = []

        for sub in self._subscriptions:
            sub_key = f"{sub.provider_name}:{sub.symbol.upper()}:{sub.timeframe.value}"
            provider = self._providers.get(sub.provider_name)
            if provider is None:
                errors.append(f"Unknown provider '{sub.provider_name}' for {sub_key}")
                ingested_by_sub[sub_key] = 0
                continue

            try:
                sig = inspect.signature(provider.fetch_historical_candles)
                params = sig.parameters
                call_kwargs: dict[str, object] = {
                    "symbol": sub.symbol,
                    "timeframe": sub.timeframe,
                }
                if "start_time" in params and "end_time" in params:
                    tf_sec = _timeframe_seconds(sub.timeframe)
                    call_kwargs["end_time"] = started
                    call_kwargs["start_time"] = started - timedelta(seconds=tf_sec * max(sub.limit, 1))
                if "market_type" in params:
                    call_kwargs["market_type"] = sub.market_type
                if "limit" in params:
                    call_kwargs["limit"] = sub.limit
                if "now" in params:
                    call_kwargs["now"] = started

                raw_candles = await provider.fetch_historical_candles(**call_kwargs)

                if hasattr(self._validator, "validate_candles"):
                    validation = self._validator.validate_candles(
                        candles=raw_candles,
                        timeframe=sub.timeframe,
                        now=started,
                    )
                    valid_candles = list(getattr(validation, "valid_candles", raw_candles))
                else:
                    valid_candles = list(raw_candles)

                count = self._store.upsert_candles(
                    provider=sub.provider_name,
                    symbol=sub.symbol.upper(),
                    timeframe=sub.timeframe,
                    candles=valid_candles,
                )
                if self._postgres_store is not None and valid_candles:
                    await self._postgres_store.upsert_candles(valid_candles)
                if self._redis_cache is not None and valid_candles:
                    latest = valid_candles[-1]
                    await self._redis_cache.set_json(
                        f"latest_candle:{sub.provider_name}:{sub.symbol.upper()}:{sub.timeframe.value}",
                        {
                            "open_time": latest.open_time.isoformat(),
                            "close_time": latest.close_time.isoformat(),
                            "close": str(latest.close),
                            "volume": str(latest.volume),
                        },
                        ttl_seconds=600,
                    )
                ingested_by_sub[sub_key] = count
            except Exception as exc:
                 detail = str(exc).strip() or repr(exc)
                 errors.append(f"{sub_key}: {type(exc).__name__}: {detail}")
                 ingested_by_sub[sub_key] = 0

        completed = datetime.now(timezone.utc)
        return FeedCycleReport(
            started_at=started,
            completed_at=completed,
            ingested_by_sub=ingested_by_sub,
            errors=errors,
        )

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            report = await self.run_once()
            if self._on_cycle_complete is not None:
                try:
                    await self._on_cycle_complete(report)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval_seconds)
            except asyncio.TimeoutError:
                continue

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())
        return self._task

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None