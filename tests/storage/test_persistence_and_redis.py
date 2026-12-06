# tests/storage/test_persistence_and_redis.py
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from aegis.market_data.models import Candle, Timeframe
from aegis.storage.postgres import PostgresPersistenceStore
from aegis.storage.redis_cache import RedisStateCache


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.rows: list[dict] = []

    async def execute(self, query: str, *args: object) -> str:
        self.executed.append((query, args))
        return "INSERT 0 1"

    async def fetch(self, query: str, *args: object) -> list[dict]:
        return list(self.rows)


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.mark.asyncio
async def test_postgres_store_upserts_and_reads_candles():
    conn = _FakeConn()
    t0 = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    conn.rows = [
        {
            "provider": "bybit",
            "symbol": "BTCUSDT",
            "timeframe": "15m",
            "open_time": t0,
            "close_time": t0 + timedelta(minutes=15),
            "open": Decimal("91000"),
            "high": Decimal("91500"),
            "low": Decimal("90800"),
            "close": Decimal("91300"),
            "volume": Decimal("250"),
            "quote_volume": Decimal("22800000"),
            "is_closed": True,
        }
    ]
    repo = PostgresPersistenceStore(_FakePool(conn))
    candle = Candle(
        provider="bybit",
        symbol="btcusdt",
        timeframe=Timeframe.M15,
        open_time=t0,
        close_time=t0 + timedelta(minutes=15),
        open=Decimal("91000"),
        high=Decimal("91500"),
        low=Decimal("90800"),
        close=Decimal("91300"),
        volume=Decimal("250"),
    )

    written = await repo.upsert_candles([candle])
    assert written == 1
    assert len(conn.executed) == 1
    assert conn.executed[0][1][1] == "BTCUSDT"

    loaded = await repo.get_candles("bybit", "BTCUSDT", Timeframe.M15)
    assert len(loaded) == 1
    assert loaded[0].close == Decimal("91300")


@pytest.mark.asyncio
async def test_redis_idempotency_and_json_roundtrip():
    cache = RedisStateCache(_FakeRedis())
    assert await cache.claim_idempotency_key("order-abc") is True
    assert await cache.claim_idempotency_key("order-abc") is False

    await cache.set_json("ticker:bybit:BTCUSDT", {"last_price": "91300.50"})
    got = await cache.get_json("ticker:bybit:BTCUSDT")
    assert got == {"last_price": "91300.50"}