# src/aegis/execution/models.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from aegis.signals.models import OrderType, TradeDirection


class ExecutionMode(str, Enum):
    PAPER = "paper"
    LIVE = "live"


class ExecutionStatus(str, Enum):
    FILLED = "filled"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"
    DUPLICATE_IGNORED = "duplicate_ignored"
    SHUTDOWN_BLOCKED = "shutdown_blocked"
    DRY_RUN_LOCKED = "dry_run_locked"


@dataclass(frozen=True)
class ExecutionOrderRequest:
    idempotency_key: str
    signal_id: str
    symbol: str
    direction: TradeDirection
    order_type: OrderType
    quantity: Decimal
    price: Decimal
    stop_loss: Decimal
    take_profit: Decimal | None = None
    submitted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class ExecutionResult:
    idempotency_key: str
    signal_id: str
    mode: ExecutionMode
    status: ExecutionStatus
    filled_quantity: Decimal
    fill_price: Decimal
    message: str
    executed_at: datetime


def validate_order_geometry(
    direction: TradeDirection,
    quantity: Decimal,
    price: Decimal,
    stop_loss: Decimal,
    take_profit: Decimal | None = None,
) -> str | None:
    """
    Validates order quantity, price, stop-loss, and optional take-profit
    relative to trade direction. Returns an error message if invalid, else None.
    """
    if quantity <= Decimal("0"):
        return "Order quantity must be strictly positive."
    if price <= Decimal("0"):
        return "Order entry price must be strictly positive."
    if stop_loss <= Decimal("0"):
        return "Stop loss must be strictly positive."
    if take_profit is not None and take_profit <= Decimal("0"):
        return "Take profit must be strictly positive when provided."

    if direction == TradeDirection.LONG:
        if stop_loss >= price:
            return f"Invalid LONG order: stop_loss ({stop_loss}) must be below entry price ({price})."
        if take_profit is not None and take_profit <= price:
            return f"Invalid LONG order: take_profit ({take_profit}) must be above entry price ({price})."
    else:
        if stop_loss <= price:
            return f"Invalid SHORT order: stop_loss ({stop_loss}) must be above entry price ({price})."
        if take_profit is not None and take_profit >= price:
            return f"Invalid SHORT order: take_profit ({take_profit}) must be below entry price ({price})."

    return None