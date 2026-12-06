# src/aegis/intelligence/models.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum


class TrendDirection(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    RANGE = "range"


class StructureEventType(str, Enum):
    BOS = "bos"       # Break of Structure (trend continuation)
    CHOCH = "choch"   # Change of Character (first sign of structural shift)
    MSS = "mss"       # Market Structure Shift (confirmed shift against prior trend)


@dataclass(frozen=True)
class SwingPoint:
    index: int
    timestamp: datetime
    price: Decimal
    is_high: bool
    confirmed_at_index: int


@dataclass(frozen=True)
class StructureEvent:
    event_type: StructureEventType
    direction: TrendDirection
    timestamp: datetime
    broken_level: Decimal
    close_price: Decimal
    index: int


@dataclass(frozen=True)
class LiquiditySweep:
    side: str  # "buy_side" (swept highs) or "sell_side" (swept lows)
    timestamp: datetime
    swept_level: Decimal
    extreme_price: Decimal
    close_price: Decimal
    index: int


@dataclass(frozen=True)
class MarketIntelligenceSnapshot:
    symbol: str
    timeframe: str
    as_of: datetime
    trend: TrendDirection
    range_high: Decimal | None
    range_low: Decimal | None
    equilibrium: Decimal | None
    price_zone: str  # "premium", "discount", or "equilibrium"
    atr_14: Decimal | None
    rsi_14: Decimal | None
    relative_volume: Decimal | None
    recent_swings: list[SwingPoint]
    structure_events: list[StructureEvent]
    recent_sweeps: list[LiquiditySweep]
    latest_close: Decimal | None = None
    latest_open: Decimal | None = None
    ema_20: Decimal | None = None
    ema_50: Decimal | None = None
    ema_100: Decimal | None = None
    ema_200: Decimal | None = None
    adx_14: Decimal | None = None
    rsi_3: Decimal | None = None
    donchian_high_20: Decimal | None = None
    donchian_low_20: Decimal | None = None
    donchian_high_10: Decimal | None = None
    donchian_low_10: Decimal | None = None
    prev_close: Decimal | None = None
    prev_rsi_3: Decimal | None = None
    prev_ema_20: Decimal | None = None
    prev_atr_14: Decimal | None = None
    prev_bb_upper_20: Decimal | None = None
    prev_bb_lower_20: Decimal | None = None