# src/aegis/market_data/models.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Literal


class AssetClass(str, Enum):
    CRYPTO = "crypto"


class MarketType(str, Enum):
    SPOT = "spot"
    PERPETUAL = "perpetual"


class Timeframe(str, Enum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"
    MN1 = "1M"

    @property
    def seconds(self) -> int:
        mapping = {
            Timeframe.M1: 60,
            Timeframe.M5: 300,
            Timeframe.M15: 900,
            Timeframe.H1: 3600,
            Timeframe.H4: 14400,
            Timeframe.D1: 86400,
            Timeframe.W1: 604800,
            Timeframe.MN1: 2592000,
        }
        return mapping[self]


@dataclass(frozen=True)
class InstrumentSpec:
    provider: str
    symbol: str
    base_asset: str
    quote_asset: str
    asset_class: AssetClass = AssetClass.CRYPTO
    market_type: MarketType = MarketType.PERPETUAL
    tick_size: Decimal = Decimal("0.10")
    qty_step: Decimal = Decimal("0.001")
    min_qty: Decimal = Decimal("0.001")
    min_notional: Decimal = Decimal("5.0")
    maker_fee_bps: Decimal = Decimal("2.0")
    taker_fee_bps: Decimal = Decimal("5.5")
    max_leverage: Decimal = Decimal("50")
    is_24_7: bool = True


@dataclass(frozen=True)
class Candle:
    provider: str
    symbol: str
    timeframe: Timeframe
    open_time: datetime       # Normalized to UTC
    close_time: datetime      # Normalized to UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None = None
    funding_rate: Decimal | None = None
    open_interest: Decimal | None = None
    is_closed: bool = True

    def __post_init__(self) -> None:
        if self.open_time.tzinfo is None or self.close_time.tzinfo is None:
            raise ValueError("Candle timestamps must be timezone-aware UTC datetimes.")
        if self.close_time <= self.open_time:
            raise ValueError("Candle close_time must be strictly greater than open_time.")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("Invalid OHLC bounds: high/low must bound open/close.")
        if self.low <= Decimal("0") or self.volume < Decimal("0"):
            raise ValueError("Price must be positive and volume non-negative.")


@dataclass(frozen=True)
class Ticker:
    provider: str
    symbol: str
    timestamp: datetime       # Normalized to UTC
    last_price: Decimal
    bid_price: Decimal
    ask_price: Decimal
    volume_24h: Decimal
    funding_rate: Decimal | None = None
    open_interest: Decimal | None = None

    @property
    def spread(self) -> Decimal:
        return self.ask_price - self.bid_price


@dataclass
class DataHealthStatus:
    provider: str
    symbol: str
    is_connected: bool
    last_message_at: datetime | None
    stale_seconds: float | None
    is_stale: bool
    gaps_detected: int = 0
    duplicates_dropped: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class FeedHealthStatus:
    provider: str
    symbol: str
    is_healthy: bool
    is_stale: bool
    last_update: datetime | None = None
    reason: str = ""