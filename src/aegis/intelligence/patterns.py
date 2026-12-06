# src/aegis/intelligence/patterns.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from aegis.market_data.models import Candle


@dataclass(frozen=True)
class FairValueGap:
    direction: str          # "bullish" or "bearish"
    created_at: datetime
    low_price: Decimal
    high_price: Decimal
    mitigated: bool


@dataclass(frozen=True)
class LiquidityPool:
    side: str               # "buy_side" (equal highs) or "sell_side" (equal lows)
    level_price: Decimal
    touch_count: int
    first_seen: datetime
    last_seen: datetime


@dataclass(frozen=True)
class SupplyDemandZone:
    zone_type: str          # "demand" or "supply"
    created_at: datetime
    low_price: Decimal
    high_price: Decimal
    tested: bool


def compute_ema(candles: list[Candle], period: int) -> Decimal | None:
    if period < 1 or len(candles) < period:
        return None
    multiplier = Decimal("2") / Decimal(period + 1)
    ema = sum((c.close for c in candles[:period]), Decimal("0")) / Decimal(period)
    for c in candles[period:]:
        ema = (c.close - ema) * multiplier + ema
    return ema


def compute_macd(
    candles: list[Candle],
    fast_period: int = 12,
    slow_period: int = 26,
) -> tuple[Decimal | None, Decimal | None]:
    """
    Returns (macd_line, signal_line) where signal_line is a 9-period EMA of MACD values
    computed across closed candles without lookahead bias.
    """
    if len(candles) < slow_period + 9:
        return None, None

    macd_series: list[Decimal] = []
    for end_idx in range(slow_period, len(candles) + 1):
        sub = candles[:end_idx]
        fast_ema = compute_ema(sub, fast_period)
        slow_ema = compute_ema(sub, slow_period)
        if fast_ema is not None and slow_ema is not None:
            macd_series.append(fast_ema - slow_ema)

    if len(macd_series) < 9:
        return None, None

    k = Decimal("2") / Decimal(9 + 1)
    signal = sum(macd_series[:9], Decimal("0")) / Decimal(9)
    for val in macd_series[9:]:
        signal = (val - signal) * k + signal

    return macd_series[-1], signal


def detect_fair_value_gaps(candles: list[Candle]) -> list[FairValueGap]:
    """
    3-candle imbalance check:
    - Bullish FVG: candle[i-2].high < candle[i].low (gap up across candle[i-1])
    - Bearish FVG: candle[i-2].low > candle[i].high (gap down across candle[i-1])
    Checks subsequent candles up to len(candles)-1 for mitigation.
    """
    if len(candles) < 3:
        return []

    gaps: list[FairValueGap] = []
    for i in range(2, len(candles)):
        c0, _c1, c2 = candles[i - 2], candles[i - 1], candles[i]
        later = candles[i + 1 :]

        if c0.high < c2.low:
            mitigated = any(x.low <= c2.low for x in later)
            gaps.append(
                FairValueGap(
                    direction="bullish",
                    created_at=c2.close_time,
                    low_price=c0.high,
                    high_price=c2.low,
                    mitigated=mitigated,
                )
            )
        elif c0.low > c2.high:
            mitigated = any(x.high >= c2.high for x in later)
            gaps.append(
                FairValueGap(
                    direction="bearish",
                    created_at=c2.close_time,
                    low_price=c2.high,
                    high_price=c0.low,
                    mitigated=mitigated,
                )
            )

    return gaps


def detect_equal_highs_lows(
    candles: list[Candle],
    tolerance_bps: Decimal = Decimal("10"),
    min_touches: int = 2,
) -> list[LiquidityPool]:
    """
    Clusters candle highs and lows within `tolerance_bps` (10 bps = 0.10%) to spot liquidity pools.
    """
    if len(candles) < min_touches:
        return []

    pools: list[LiquidityPool] = []
    tol_factor = tolerance_bps / Decimal("10000")

    def _cluster(prices_and_times: list[tuple[Decimal, datetime]], side: str) -> None:
        used = [False] * len(prices_and_times)
        for idx, (px, ts) in enumerate(prices_and_times):
            if used[idx]:
                continue
            cluster_px = [px]
            cluster_ts = [ts]
            used[idx] = True
            for j in range(idx + 1, len(prices_and_times)):
                if used[j]:
                    continue
                other_px, other_ts = prices_and_times[j]
                if abs(other_px - px) <= px * tol_factor:
                    cluster_px.append(other_px)
                    cluster_ts.append(other_ts)
                    used[j] = True
            if len(cluster_px) >= min_touches:
                avg_px = sum(cluster_px, Decimal("0")) / Decimal(len(cluster_px))
                pools.append(
                    LiquidityPool(
                        side=side,
                        level_price=avg_px,
                        touch_count=len(cluster_px),
                        first_seen=min(cluster_ts),
                        last_seen=max(cluster_ts),
                    )
                )

    _cluster([(c.high, c.close_time) for c in candles], "buy_side")
    _cluster([(c.low, c.close_time) for c in candles], "sell_side")
    pools.sort(key=lambda p: p.last_seen)
    return pools


def detect_supply_demand_zones(
    candles: list[Candle],
    impulse_multiplier: Decimal = Decimal("1.8"),
) -> list[SupplyDemandZone]:
    """
    Identifies base candles preceding a strong directional impulse move.
    """
    if len(candles) < 10:
        return []

    bodies = [abs(c.close - c.open) for c in candles[:-1]]
    avg_body = sum(bodies, Decimal("0")) / Decimal(len(bodies))
    if avg_body <= Decimal("0"):
        return []

    zones: list[SupplyDemandZone] = []
    for i in range(1, len(candles) - 1):
        base = candles[i - 1]
        impulse = candles[i]
        impulse_body = abs(impulse.close - impulse.open)
        later = candles[i + 1 :]

        if impulse_body >= avg_body * impulse_multiplier:
            if impulse.close > impulse.open:
                tested = any(x.low <= base.high for x in later)
                zones.append(
                    SupplyDemandZone(
                        zone_type="demand",
                        created_at=impulse.close_time,
                        low_price=base.low,
                        high_price=base.high,
                        tested=tested,
                    )
                )
            elif impulse.close < impulse.open:
                tested = any(x.high >= base.low for x in later)
                zones.append(
                    SupplyDemandZone(
                        zone_type="supply",
                        created_at=impulse.close_time,
                        low_price=base.low,
                        high_price=base.high,
                        tested=tested,
                    )
                )

    return zones