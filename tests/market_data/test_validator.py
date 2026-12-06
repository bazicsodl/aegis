# tests/market_data/test_validator.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from aegis.market_data.models import Candle, Timeframe
from aegis.market_data.validator import is_data_stale, validate_and_normalize_candles


def _make_candle(open_time: datetime, tf: Timeframe, close_px: str = "88000.0") -> Candle:
    return Candle(
        provider="bybit",
        symbol="BTCUSDT",
        timeframe=tf,
        open_time=open_time,
        close_time=open_time + timedelta(seconds=tf.seconds),
        open=Decimal("87500.0"),
        high=Decimal("88200.0"),
        low=Decimal("87400.0"),
        close=Decimal(close_px),
        volume=Decimal("125.5"),
        is_closed=True,
    )


def test_deduplicates_and_detects_missing_candles():
    t0 = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=15)
    t2 = t0 + timedelta(minutes=30)  # Intentionally missing

    c0 = _make_candle(t0, Timeframe.M15)
    c0_dup = _make_candle(t0, Timeframe.M15, close_px="88050.0")
    c1 = _make_candle(t1, Timeframe.M15)

    result = validate_and_normalize_candles(
        [c1, c0, c0_dup],
        timeframe=Timeframe.M15,
        expected_start=t0,
        expected_end=t2,
    )

    assert len(result.valid_candles) == 2
    assert result.valid_candles[0].open_time == t0
    assert result.valid_candles[1].open_time == t1
    assert result.duplicates_dropped == 1
    assert result.missing_open_times == [t2]


def test_rejects_invalid_ohlc_bounds():
    t0 = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="Invalid OHLC bounds"):
        Candle(
            provider="binance",
            symbol="ETHUSDT",
            timeframe=Timeframe.H1,
            open_time=t0,
            close_time=t0 + timedelta(hours=1),
            open=Decimal("3200.0"),
            high=Decimal("3190.0"),  # High below open
            low=Decimal("3150.0"),
            close=Decimal("3180.0"),
            volume=Decimal("500.0"),
        )


def test_staleness_check():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    fresh = now - timedelta(seconds=10)
    stale = now - timedelta(seconds=120)

    assert not is_data_stale(fresh, now, max_age_seconds=30)
    assert is_data_stale(stale, now, max_age_seconds=30)
    assert is_data_stale(None, now, max_age_seconds=30)