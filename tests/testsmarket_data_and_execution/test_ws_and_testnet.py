# tests/market_data_and_execution/test_ws_and_testnet.py
import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from aegis.execution.models import ExecutionOrderRequest, ExecutionStatus
from aegis.execution.testnet_adapter import TestnetAdapterConfig, TestnetOrderExecutionAdapter
from aegis.market_data.models import MarketType, Timeframe
from aegis.market_data.store import MarketDataStore
from aegis.market_data.ws_streams import WebSocketKlineIngestor, WsKlineSubscription
from aegis.security.kill_switch import KillSwitchController
from aegis.signals.models import OrderType, TradeDirection


class _FakeWsTransport:
    def __init__(self, raw_messages: list[str]) -> None:
        self._raw_messages = raw_messages

    async def messages(
        self,
        url: str,
        subscribe_payload: dict[str, object] | None = None,
    ) -> AsyncIterator[str]:
        for m in self._raw_messages:
            yield m


@pytest.mark.asyncio
async def test_ws_ingestor_bybit_and_binance_closed_candles():
    t0_ms = int(datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc).timestamp() * 1000)
    t1_ms = t0_ms + 900_000

    bybit_msg = json.dumps(
        {
            "topic": "kline.15.BTCUSDT",
            "data": [
                {
                    "start": t0_ms,
                    "end": t1_ms,
                    "open": "91000",
                    "high": "91400",
                    "low": "90900",
                    "close": "91250",
                    "volume": "140",
                    "turnover": "12775000",
                    "confirm": True,
                }
            ],
        }
    )
    binance_msg = json.dumps(
        {
            "e": "kline",
            "s": "BTCUSDT",
            "k": {
                "t": t1_ms,
                "T": t1_ms + 900_000,
                "s": "BTCUSDT",
                "i": "15m",
                "o": "91250",
                "h": "91600",
                "l": "91200",
                "c": "91500",
                "v": "160",
                "q": "14640000",
                "x": True,
            },
        }
    )

    store = MarketDataStore()
    ingestor = WebSocketKlineIngestor(store=store, transport=_FakeWsTransport([bybit_msg, binance_msg]))

    bybit_count = await ingestor.consume_stream(
        WsKlineSubscription(provider="bybit", symbol="BTCUSDT", timeframe=Timeframe.M15, closed_only=True),
        max_messages=1,
    )
    binance_count = await ingestor.consume_stream(
        WsKlineSubscription(provider="binance", symbol="BTCUSDT", timeframe=Timeframe.M15, closed_only=True),
        max_messages=1,
    )

    assert bybit_count == 1
    assert binance_count == 1
    assert len(store.get_candles("bybit", "BTCUSDT", Timeframe.M15)) == 1
    assert len(store.get_candles("binance", "BTCUSDT", Timeframe.M15)) == 1


@pytest.mark.asyncio
async def test_testnet_adapter_dry_run_lock_kill_switch_and_dispatch():
    now = datetime(2026, 12, 4, 21, 15, tzinfo=timezone.utc)
    req = ExecutionOrderRequest(
        idempotency_key="tn-order-1",
        signal_id="tn-sig-1",
        symbol="BTCUSDT",
        direction=TradeDirection.LONG,
        order_type=OrderType.MARKET,
        quantity=Decimal("0.050"),
        price=Decimal("91500"),
        stop_loss=Decimal("91000"),
        submitted_at=now,
    )

    mock_post = AsyncMock(return_value={"ok": True})
    locked_adapter = TestnetOrderExecutionAdapter(
        config=TestnetAdapterConfig(venue="bybit", testnet_enabled=True, dry_run=True),
        http_post_fn=mock_post,
    )
    locked_res = await locked_adapter.submit_testnet_order(req, now=now)
    assert locked_res.status == ExecutionStatus.DRY_RUN_LOCKED
    mock_post.assert_not_awaited()

    ks = KillSwitchController()
    ks.engage_global("Circuit breaker test", now=now)
    armed_adapter = TestnetOrderExecutionAdapter(
        config=TestnetAdapterConfig(venue="binance", testnet_enabled=True, dry_run=False),
        kill_switch=ks,
        http_post_fn=mock_post,
    )
    halted_res = await armed_adapter.submit_testnet_order(
        ExecutionOrderRequest(**{**req.__dict__, "idempotency_key": "tn-order-2"}),
        now=now,
    )
    assert halted_res.status == ExecutionStatus.REJECTED

    ks.release_global(now=now)
    filled_res = await armed_adapter.submit_testnet_order(
        ExecutionOrderRequest(**{**req.__dict__, "idempotency_key": "tn-order-3"}),
        now=now,
    )
    assert filled_res.status == ExecutionStatus.FILLED
    mock_post.assert_awaited_once()