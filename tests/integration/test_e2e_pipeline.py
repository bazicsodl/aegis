# tests/integration/test_e2e_pipeline.py
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from aegis.api.app import RuntimeDependencies, create_app
from aegis.market_data.models import Candle, MarketType, Timeframe
from aegis.market_data.runner import FeedSubscription, LiveMarketFeedRunner
from aegis.market_data.store import MarketDataStore
from aegis.security.kill_switch import KillSwitchController
from aegis.storage.postgres import PostgresPersistenceStore
from aegis.storage.redis_cache import RedisStateCache


class _E2EConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.rows: list[dict] = []

    async def execute(self, query: str, *args: object) -> str:
        self.executed.append((query, args))
        return "OK"

    async def fetch(self, query: str, *args: object) -> list[dict]:
        return list(self.rows)


class _E2EPool:
    def __init__(self, conn: _E2EConn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


class _E2ERedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0


class _StubExchangeProvider:
    def __init__(self, candles: list[Candle]) -> None:
        self._candles = candles

    async def fetch_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int = 200,
        market_type: MarketType = MarketType.SPOT,
        now: datetime | None = None,
    ) -> list[Candle]:
        return self._candles[-limit:]


def _build_candles(count: int = 45) -> list[Candle]:
    base = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    out: list[Candle] = []
    for i in range(count):
        t0 = base + timedelta(minutes=15 * i)
        px = Decimal("90000") + Decimal(i * 20)
        out.append(
            Candle(
                provider="bybit",
                symbol="BTCUSDT",
                timeframe=Timeframe.M15,
                open_time=t0,
                close_time=t0 + timedelta(minutes=15),
                open=px,
                high=px + Decimal("150"),
                low=px - Decimal("90"),
                close=px + Decimal("50"),
                volume=Decimal("180"),
                is_closed=True,
            )
        )
    return out


@pytest.mark.asyncio
async def test_e2e_feed_runner_intelligence_backtest_execution_and_kill_switch():
    candles = _build_candles(45)
    store = MarketDataStore()
    conn = _E2EConn()
    redis_client = _E2ERedis()
    pg_store = PostgresPersistenceStore(_E2EPool(conn))
    redis_cache = RedisStateCache(redis_client)

    runner = LiveMarketFeedRunner(
        providers={"bybit": _StubExchangeProvider(candles)},
        subscriptions=[FeedSubscription("bybit", "BTCUSDT", Timeframe.M15, limit=45)],
        store=store,
        postgres_store=pg_store,
        redis_cache=redis_cache,
    )

    deps = RuntimeDependencies(
        store=store,
        postgres_store=pg_store,
        redis_cache=redis_cache,
        kill_switch=KillSwitchController(),
        feed_runner=runner,
    )
    app = create_app(deps)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        feed_resp = await client.post("/market-data/feed/run-once")
        assert feed_resp.status_code == 200
        assert feed_resp.json()["ingested_by_sub"]["bybit:BTCUSDT:15m"] == 45
        assert len(conn.executed) == 45

        intel_resp = await client.get("/intelligence/BTCUSDT/15m")
        assert intel_resp.status_code == 200
        assert intel_resp.json()["symbol"] == "BTCUSDT"

        bt_resp = await client.post(
            "/backtest/run",
            json={"symbol": "BTCUSDT", "timeframe": "15m", "initial_equity": "10000"},
        )
        assert bt_resp.status_code == 200
        assert "final_equity" in bt_resp.json()

        order_payload = {
            "idempotency_key": "e2e-order-1",
            "signal_id": "e2e-sig-1",
            "symbol": "BTCUSDT",
            "direction": "long",
            "order_type": "market",
            "quantity": "0.100",
            "price": "90800",
            "stop_loss": "90300",
        }
        order_ok = await client.post("/execution/paper-order", json=order_payload)
        assert order_ok.status_code == 200
        assert order_ok.json()["status"] == "filled"

        halt_resp = await client.post(
            "/security/kill-switch/engage",
            json={"reason": "Volatility spike circuit breaker", "actor": "risk-guard"},
        )
        assert halt_resp.status_code == 200
        assert halt_resp.json()["global_halted"] is True

        blocked_order = await client.post(
            "/execution/paper-order",
            json={**order_payload, "idempotency_key": "e2e-order-2"},
        )
        assert blocked_order.status_code == 423

        release_resp = await client.post(
            "/security/kill-switch/release",
            json={"reason": "Volatility normalized", "actor": "risk-guard"},
        )
        assert release_resp.status_code == 200
        assert release_resp.json()["global_halted"] is False

        resumed_order = await client.post(
            "/execution/paper-order",
            json={**order_payload, "idempotency_key": "e2e-order-3"},
        )
        assert resumed_order.status_code == 200