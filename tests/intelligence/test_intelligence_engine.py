# tests/intelligence/test_engine.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from aegis.intelligence.engine import analyze_market_intelligence, detect_confirmed_swings
from aegis.market_data.models import Candle, Timeframe


def _c(idx: int, o: str, h: str, l: str, cl: str, v: str = "100") -> Candle:
    base = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    open_t = base + timedelta(minutes=15 * idx)
    return Candle(
        provider="bybit",
        symbol="BTCUSDT",
        timeframe=Timeframe.M15,
        open_time=open_t,
        close_time=open_t + timedelta(minutes=15),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(cl),
        volume=Decimal(v),
        is_closed=True,
    )


def test_detects_sell_side_liquidity_sweep_without_lookahead():
    candles = [
        _c(0, "100", "102", "99", "101"),
        _c(1, "101", "104", "100", "103"),
        _c(2, "103", "103", "97", "98"),    # Swing low @ 97 at idx=2
        _c(3, "98", "102", "98", "101"),
        _c(4, "101", "106", "100", "105"),  # Swing high @ 106 at idx=4
        _c(5, "105", "105", "101", "102"),
        _c(6, "102", "103", "100", "101"),
        _c(7, "101", "102", "96", "99.5"), # Wick sweeps 97, closes above 97 at 99.5
    ]

    swings = detect_confirmed_swings(candles, lookback=2)
    assert any(s.index == 2 and not s.is_high and s.price == Decimal("97") for s in swings)

    snap = analyze_market_intelligence(candles, swing_lookback=2)
    assert len(snap.recent_sweeps) == 1
    assert snap.recent_sweeps[0].side == "sell_side"
    assert snap.recent_sweeps[0].swept_level == Decimal("97")