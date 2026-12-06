# src/aegis/intelligence/engine.py
from __future__ import annotations

from decimal import Decimal

from aegis.intelligence.models import (
    LiquiditySweep,
    MarketIntelligenceSnapshot,
    StructureEvent,
    StructureEventType,
    SwingPoint,
    TrendDirection,
)
from aegis.market_data.models import Candle


def detect_confirmed_swings(candles: list[Candle], lookback: int = 3) -> list[SwingPoint]:
    """
    Detects fractal swing highs and lows without lookahead bias.
    A swing at index `i` is only emitted once `i + lookback` is present.
    """
    if lookback < 1 or len(candles) < (lookback * 2 + 1):
        return []

    swings: list[SwingPoint] = []
    last_confirmable = len(candles) - lookback - 1

    for i in range(lookback, last_confirmable + 1):
        c = candles[i]
        left_slice = candles[i - lookback : i]
        right_slice = candles[i + 1 : i + lookback + 1]

        is_swing_high = all(c.high > x.high for x in left_slice) and all(
            c.high >= x.high for x in right_slice
        )
        is_swing_low = all(c.low < x.low for x in left_slice) and all(
            c.low <= x.low for x in right_slice
        )

        if is_swing_high:
            swings.append(
                SwingPoint(
                    index=i,
                    timestamp=c.close_time,
                    price=c.high,
                    is_high=True,
                    confirmed_at_index=i + lookback,
                )
            )
        if is_swing_low:
            swings.append(
                SwingPoint(
                    index=i,
                    timestamp=c.close_time,
                    price=c.low,
                    is_high=False,
                    confirmed_at_index=i + lookback,
                )
            )

    swings.sort(key=lambda s: (s.confirmed_at_index, s.index))
    return swings


def compute_atr(candles: list[Candle], period: int = 14) -> Decimal | None:
    if len(candles) < period + 1:
        return None
    trs: list[Decimal] = []
    for i in range(1, len(candles)):
        cur = candles[i]
        prev_close = candles[i - 1].close
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev_close),
            abs(cur.low - prev_close),
        )
        trs.append(tr)
    recent = trs[-period:]
    return sum(recent, Decimal("0")) / Decimal(period)


def compute_rsi(candles: list[Candle], period: int = 14) -> Decimal | None:
    if len(candles) < period + 1:
        return None
    gains: list[Decimal] = []
    losses: list[Decimal] = []
    for i in range(1, len(candles)):
        delta = candles[i].close - candles[i - 1].close
        gains.append(max(delta, Decimal("0")))
        losses.append(max(-delta, Decimal("0")))

    avg_gain = sum(gains[:period], Decimal("0")) / Decimal(period)
    avg_loss = sum(losses[:period], Decimal("0")) / Decimal(period)

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * Decimal(period - 1) + gains[i]) / Decimal(period)
        avg_loss = (avg_loss * Decimal(period - 1) + losses[i]) / Decimal(period)

    if avg_loss == Decimal("0"):
        return Decimal("100")
    rs = avg_gain / avg_loss
    return Decimal("100") - (Decimal("100") / (Decimal("1") + rs))


def compute_relative_volume(candles: list[Candle], period: int = 20) -> Decimal | None:
    if len(candles) < period + 1:
        return None
    baseline = candles[-(period + 1) : -1]
    avg_vol = sum((c.volume for c in baseline), Decimal("0")) / Decimal(period)
    if avg_vol <= Decimal("0"):
        return None
    return candles[-1].volume / avg_vol


def compute_ema(candles: list[Candle], period: int) -> Decimal | None:
    if len(candles) < period:
        return None
    k = Decimal("2") / Decimal(period + 1)
    one_minus_k = Decimal("1") - k
    ema = sum((c.close for c in candles[:period]), Decimal("0")) / Decimal(period)
    for c in candles[period:]:
        ema = c.close * k + ema * one_minus_k
    return ema


def compute_adx(candles: list[Candle], period: int = 14) -> Decimal | None:
    n = len(candles)
    if n < period * 2 + 1:
        return None
    trs: list[Decimal] = []
    pdms: list[Decimal] = []
    mdms: list[Decimal] = []
    for i in range(1, n):
        cur, prev = candles[i], candles[i - 1]
        up = cur.high - prev.high
        dn = prev.low - cur.low
        pdms.append(up if (up > dn and up > Decimal("0")) else Decimal("0"))
        mdms.append(dn if (dn > up and dn > Decimal("0")) else Decimal("0"))
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))

    p_dec = Decimal(period)
    atr_s = sum(trs[:period], Decimal("0"))
    p_s = sum(pdms[:period], Decimal("0"))
    m_s = sum(mdms[:period], Decimal("0"))
    dxs: list[Decimal] = []
    for i in range(period - 1, len(trs)):
        if i > period - 1:
            atr_s = atr_s - (atr_s / p_dec) + trs[i]
            p_s = p_s - (p_s / p_dec) + pdms[i]
            m_s = m_s - (m_s / p_dec) + mdms[i]
        if atr_s > Decimal("0"):
            pdi = (Decimal("100") * p_s) / atr_s
            mdi = (Decimal("100") * m_s) / atr_s
            denom = pdi + mdi
            dxs.append((Decimal("100") * abs(pdi - mdi)) / denom if denom > Decimal("0") else Decimal("0"))
        else:
            dxs.append(Decimal("0"))

    if len(dxs) < period:
        return None
    adx = sum(dxs[:period], Decimal("0")) / p_dec
    for dx in dxs[period:]:
        adx = (adx * (p_dec - Decimal("1")) + dx) / p_dec
    return adx


def compute_donchian_prior(candles: list[Candle], period: int) -> tuple[Decimal | None, Decimal | None]:
    """Computes prior N-bar high/low excluding the current candle (zero lookahead)."""
    if len(candles) < period + 1:
        return None, None
    window = candles[-(period + 1) : -1]
    return max(c.high for c in window), min(c.low for c in window)


def compute_bollinger_bands(
    candles: list[Candle],
    period: int = 20,
    num_std: Decimal = Decimal("2.0"),
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Computes (upper, mid, lower) Bollinger Bands ending on the last candle of `candles`."""
    if len(candles) < period:
        return None, None, None
    closes = [c.close for c in candles[-period:]]
    mean = sum(closes, Decimal("0")) / Decimal(period)
    variance = sum(((x - mean) * (x - mean) for x in closes), Decimal("0")) / Decimal(period)
    std = variance.sqrt() if variance > Decimal("0") else Decimal("0")
    return mean + num_std * std, mean, mean - num_std * std


def analyze_market_intelligence(
    candles: list[Candle],
    swing_lookback: int = 3,
) -> MarketIntelligenceSnapshot:
    if not candles:
        raise ValueError("Cannot analyze an empty candle list.")

    swings = detect_confirmed_swings(candles, lookback=swing_lookback)
    highs = [s for s in swings if s.is_high]
    lows = [s for s in swings if not s.is_high]

    last_high = highs[-1] if highs else None
    last_low = lows[-1] if lows else None

    trend = TrendDirection.RANGE
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1].price > highs[-2].price
        hl = lows[-1].price > lows[-2].price
        lh = highs[-1].price < highs[-2].price
        ll = lows[-1].price < lows[-2].price
        if hh and hl:
            trend = TrendDirection.BULLISH
        elif lh and ll:
            trend = TrendDirection.BEARISH

    structure_events: list[StructureEvent] = []
    sweeps: list[LiquiditySweep] = []

    latest = candles[-1]
    latest_idx = len(candles) - 1

    if last_high and latest.close > last_high.price:
        ev_type = StructureEventType.BOS if trend == TrendDirection.BULLISH else StructureEventType.CHOCH
        if trend == TrendDirection.BEARISH:
            ev_type = StructureEventType.MSS
        structure_events.append(
            StructureEvent(
                event_type=ev_type,
                direction=TrendDirection.BULLISH,
                timestamp=latest.close_time,
                broken_level=last_high.price,
                close_price=latest.close,
                index=latest_idx,
            )
        )

    if last_low and latest.close < last_low.price:
        ev_type = StructureEventType.BOS if trend == TrendDirection.BEARISH else StructureEventType.CHOCH
        if trend == TrendDirection.BULLISH:
            ev_type = StructureEventType.MSS
        structure_events.append(
            StructureEvent(
                event_type=ev_type,
                direction=TrendDirection.BEARISH,
                timestamp=latest.close_time,
                broken_level=last_low.price,
                close_price=latest.close,
                index=latest_idx,
            )
        )

    # Liquidity sweeps: wick pierces prior swing extreme, body closes back inside
    if last_high and latest.high > last_high.price and latest.close <= last_high.price:
        sweeps.append(
            LiquiditySweep(
                side="buy_side",
                timestamp=latest.close_time,
                swept_level=last_high.price,
                extreme_price=latest.high,
                close_price=latest.close,
                index=latest_idx,
            )
        )

    if last_low and latest.low < last_low.price and latest.close >= last_low.price:
        sweeps.append(
            LiquiditySweep(
                side="sell_side",
                timestamp=latest.close_time,
                swept_level=last_low.price,
                extreme_price=latest.low,
                close_price=latest.close,
                index=latest_idx,
            )
        )

    range_high = last_high.price if last_high else None
    range_low = last_low.price if last_low else None
    equilibrium: Decimal | None = None
    price_zone = "equilibrium"

    if range_high is not None and range_low is not None and range_high > range_low:
        equilibrium = (range_high + range_low) / Decimal("2")
        if latest.close > equilibrium:
            price_zone = "premium"
        elif latest.close < equilibrium:
            price_zone = "discount"

    ema_20 = compute_ema(candles, 20)
    ema_50 = compute_ema(candles, 50)
    ema_100 = compute_ema(candles, 100)
    ema_200 = compute_ema(candles, 200)
    adx_14 = compute_adx(candles, 14)
    rsi_3 = compute_rsi(candles, period=3)
    don_hi_20, don_lo_20 = compute_donchian_prior(candles, 20)
    don_hi_10, don_lo_10 = compute_donchian_prior(candles, 10)

    prev_candles = candles[:-1] if len(candles) >= 2 else []
    prev_close = prev_candles[-1].close if prev_candles else None
    prev_rsi_3 = compute_rsi(prev_candles, period=3) if len(prev_candles) >= 4 else None
    prev_ema_20 = compute_ema(prev_candles, 20) if len(prev_candles) >= 20 else None
    prev_atr_14 = compute_atr(prev_candles, period=14) if len(prev_candles) >= 15 else None
    prev_bb_u, _, prev_bb_l = compute_bollinger_bands(prev_candles, period=20, num_std=Decimal("2.0")) if len(prev_candles) >= 20 else (None, None, None)

    return MarketIntelligenceSnapshot(
        symbol=latest.symbol,
        timeframe=latest.timeframe.value,
        as_of=latest.close_time,
        trend=trend,
        range_high=range_high,
        range_low=range_low,
        equilibrium=equilibrium,
        price_zone=price_zone,
        atr_14=compute_atr(candles, period=14),
        rsi_14=compute_rsi(candles, period=14),
        relative_volume=compute_relative_volume(candles, period=20),
        recent_swings=swings[-10:],
        structure_events=structure_events,
        recent_sweeps=sweeps,
        latest_close=latest.close,
        latest_open=latest.open,
        ema_20=ema_20,
        ema_50=ema_50,
        ema_100=ema_100,
        ema_200=ema_200,
        adx_14=adx_14,
        rsi_3=rsi_3,
        donchian_high_20=don_hi_20,
        donchian_low_20=don_lo_20,
        donchian_high_10=don_hi_10,
        donchian_low_10=don_lo_10,
        prev_close=prev_close,
        prev_rsi_3=prev_rsi_3,
        prev_ema_20=prev_ema_20,
        prev_atr_14=prev_atr_14,
        prev_bb_upper_20=prev_bb_u,
        prev_bb_lower_20=prev_bb_l,
    )