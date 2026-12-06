# tests/api/test_api_endpoints.py
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from aegis.api.app import RuntimeDependencies, create_app
from aegis.storage.postgres import PostgresPersistenceStore
from aegis.storage.redis_cache import RedisStateCache


class _MemConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.rows: list[dict] = []

    async def execute(self, query: str, *args: object) -> str:
        self.executed.append((query, args))
        return "OK"

    async def fetch(self, query: str, *args: object) -> list[dict]:
        return list(self.rows)


class _MemPool:
    def __init__(self, conn: _MemConn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


class _MemRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


def _sample_candles_payload(count: int = 40) -> list[dict]:
    base = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    items = []
    for i in range(count):
        t0 = base + timedelta(minutes=15 * i)
        px = 90000 + i * 25
        items.append(
            {
                "provider": "bybit",
                "symbol": "BTCUSDT",
                "timeframe": "15m",
                "open_time": t0.isoformat(),
                "close_time": (t0 + timedelta(minutes=15)).isoformat(),
                "open": str(px),
                "high": str(px + 120),
                "low": str(px - 80),
                "close": str(px + 40),
                "volume": "150",
                "is_closed": True,
            }
        )
    return items


@pytest.mark.asyncio
async def test_health_cors_ingest_intelligence_and_paper_order():
    conn = _MemConn()
    redis_client = _MemRedis()
    deps = RuntimeDependencies(
        postgres_store=PostgresPersistenceStore(_MemPool(conn)),
        redis_cache=RedisStateCache(redis_client),
    )
    test_app = create_app(deps)

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        health_resp = await client.get("/health", headers={"Origin": "http://localhost:3000"})
        assert health_resp.status_code == 200
        assert health_resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
        assert health_resp.json()["postgres_configured"] is True
        assert health_resp.json()["redis_configured"] is True

        ingest_resp = await client.post("/market-data/candles", json=_sample_candles_payload(40))
        assert ingest_resp.status_code == 200
        assert ingest_resp.json() == {"ingested": 40}
        assert len(conn.executed) == 40

        intel_resp = await client.get("/intelligence/BTCUSDT/15m")
        assert intel_resp.status_code == 200
        assert intel_resp.json()["symbol"] == "BTCUSDT"

        order_body = {
            "idempotency_key": "idem-api-1",
            "signal_id": "sig-api-1",
            "symbol": "BTCUSDT",
            "direction": "long",
            "order_type": "market",
            "quantity": "0.100",
            "price": "91000",
            "stop_loss": "90500",
            "take_profit": "91800",
        }
        order_resp_1 = await client.post("/execution/paper-order", json=order_body)
        assert order_resp_1.status_code == 200
        assert order_resp_1.json()["status"] == "filled"

        order_resp_2 = await client.post("/execution/paper-order", json=order_body)
        assert order_resp_2.status_code == 409

        alert_scan = await client.post(
            "/alerts/scan-and-notify",
            json={"symbol": "BTCUSDT", "timeframes": ["15m"], "setup_timeframe": "15m"},
        )
        assert alert_scan.status_code == 200
        assert "dispatched" in alert_scan.json()

        alert_hist = await client.get("/alerts/history")
        assert alert_hist.status_code == 200
        assert "alerts" in alert_hist.json()

        # Invalid LONG order (SL above entry price) must return HTTP 400
        bad_long = await client.post(
            "/execution/paper-order",
            json={
                "idempotency_key": "idem-bad-long-1",
                "signal_id": "sig-bad-long",
                "symbol": "SOLUSDT",
                "direction": "long",
                "order_type": "market",
                "quantity": "1.0",
                "price": "150",
                "stop_loss": "43500",
                "take_profit": "44800",
            },
        )
        assert bad_long.status_code == 400
        assert "stop_loss" in bad_long.json()["detail"]

        # Invalid SHORT order (SL below entry price) must return HTTP 400
        bad_short = await client.post(
            "/execution/paper-order",
            json={
                "idempotency_key": "idem-bad-short-1",
                "signal_id": "sig-bad-short",
                "symbol": "SOLUSDT",
                "direction": "short",
                "order_type": "market",
                "quantity": "1.0",
                "price": "150",
                "stop_loss": "140",
                "take_profit": "130",
            },
        )
        assert bad_short.status_code == 400
        assert "stop_loss" in bad_short.json()["detail"]

        # Invalid LONG order (TP below entry price) must return HTTP 400
        bad_tp = await client.post(
            "/execution/paper-order",
            json={
                "idempotency_key": "idem-bad-tp-1",
                "signal_id": "sig-bad-tp",
                "symbol": "SOLUSDT",
                "direction": "long",
                "order_type": "market",
                "quantity": "1.0",
                "price": "150",
                "stop_loss": "145",
                "take_profit": "148",
            },
        )
        assert bad_tp.status_code == 400
        assert "take_profit" in bad_tp.json()["detail"]