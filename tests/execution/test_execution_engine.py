# tests/execution/test_engine.py
from datetime import datetime, timezone
from decimal import Decimal

from aegis.execution.engine import GuardedExecutionEngine
from aegis.execution.models import ExecutionMode, ExecutionOrderRequest, ExecutionStatus
from aegis.signals.models import OrderType, TradeDirection


def test_duplicate_order_idempotency_and_live_guard():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    engine = GuardedExecutionEngine(mode=ExecutionMode.LIVE, live_authorized=False)

    req = ExecutionOrderRequest(
        idempotency_key="ord-100",
        signal_id="sig-100",
        symbol="BTCUSDT",
        direction=TradeDirection.LONG,
        order_type=OrderType.MARKET,
        quantity=Decimal("0.1"),
        price=Decimal("88000"),
        stop_loss=Decimal("87500"),
        take_profit=Decimal("89000"),
        submitted_at=now,
    )

    r1 = engine.submit_order(req, now)
    assert r1.status == ExecutionStatus.REJECTED

    r2 = engine.submit_order(req, now)
    assert r2.status == ExecutionStatus.DUPLICATE_IGNORED