# src/aegis/signals/models.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum

from aegis.intelligence.models import MarketIntelligenceSnapshot, TrendDirection


class TradeDirection(str, Enum):
    LONG = "long"
    SHORT = "short"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class SignalStatus(str, Enum):
    ANALYSING = "analysing"
    SETUP_DETECTED = "setup_detected"
    CONFIRMED = "confirmed"
    PENDING = "pending"
    ACTIVE = "active"
    TP1_HIT = "tp1_hit"
    TP2_HIT = "tp2_hit"
    TP3_HIT = "tp3_hit"
    STOP_LOSS_HIT = "stop_loss_hit"
    BREAKEVEN = "breakeven"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class NoTradeReason(str, Enum):
    INSUFFICIENT_DATA = "insufficient_data"
    STALE_DATA = "stale_data"
    NO_VALID_SETUP = "no_valid_setup"
    POOR_RISK_REWARD = "poor_risk_reward"
    INVALID_STOP_DISTANCE = "invalid_stop_distance"
    RISK_LIMIT_EXCEEDED = "risk_limit_exceeded"
    LOW_QUALITY_SCORE = "low_quality_score"


@dataclass(frozen=True)
class MultiTimeframeContext:
    symbol: str
    as_of: datetime
    snapshots_by_tf: dict[str, MarketIntelligenceSnapshot]
    higher_tf_bias: TrendDirection
    alignment_score: int  # 0 to 100


@dataclass(frozen=True)
class RiskConfig:
    account_equity_quote: Decimal
    risk_per_trade_pct: Decimal = Decimal("1.0")      # e.g., 1.0% of account equity
    min_rr_tp1: Decimal = Decimal("1.5")
    min_quality_score: int = 70
    max_open_risk_pct: Decimal = Decimal("3.0")
    current_open_risk_pct: Decimal = Decimal("0.0")
    max_leverage: Decimal = Decimal("20")


@dataclass(frozen=True)
class PositionSizingResult:
    approved: bool
    quantity: Decimal
    notional_quote: Decimal
    risk_amount_quote: Decimal
    actual_risk_pct: Decimal
    required_margin_quote: Decimal
    rejection_reason: NoTradeReason | None = None


@dataclass(frozen=True)
class TradeSignal:
    signal_id: str
    symbol: str
    direction: TradeDirection
    timeframe: str
    order_type: OrderType
    entry_price: Decimal
    stop_loss: Decimal
    tp1: Decimal
    tp2: Decimal
    tp3: Decimal
    rr_tp1: Decimal
    rr_tp2: Decimal
    rr_tp3: Decimal
    quantity: Decimal
    risk_pct: Decimal
    quality_score: int
    quality_breakdown: dict[str, int]
    rationale: str
    invalidation_price: Decimal
    created_at: datetime
    expires_at: datetime
    status: SignalStatus = SignalStatus.CONFIRMED


@dataclass(frozen=True)
class SignalAuditEntry:
    signal_id: str
    from_status: SignalStatus | None
    to_status: SignalStatus
    changed_at: datetime
    reason: str
    metadata: dict[str, str] = field(default_factory=dict)