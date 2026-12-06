# tests/intelligence_and_distribution/test_patterns_and_dist.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from aegis.distribution.models import DeliveryChannel, SubscriberProfile
from aegis.distribution.service import SignalDistributionService, compute_subscriber_quantity
from aegis.intelligence.patterns import detect_equal_highs_lows, detect_fair_value_gaps
from aegis.market_data.models import Candle, InstrumentSpec, Timeframe
from aegis.signals.models import OrderType, TradeDirection, TradeSignal


def _candle(i: int, o: str, h: str, l: str, c: str) -> Candle:
    base = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    t0 = base + timedelta(minutes=15 * i)
    return Candle(
        provider="bybit",
        symbol="BTCUSDT",
        timeframe=Timeframe.M15,
        open_time=t0,
        close_time=t0 + timedelta(minutes=15),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=Decimal("100"),
    )


def test_detects_bullish_fvg_and_equal_highs():
    candles = [
        _candle(0, "100", "101", "99", "100.5"),
        _candle(1, "100.5", "105", "100.5", "104.5"),
        _candle(2, "102", "106", "101.5", "105"),  # FVG between 101.0 (c0.high) and 101.5 (c2.low)
        _candle(3, "105", "105.05", "103", "104"), # Equal high near 105
    ]
    fvgs = detect_fair_value_gaps(candles)
    assert len(fvgs) == 1
    assert fvgs[0].direction == "bullish"
    assert fvgs[0].low_price == Decimal("101")
    assert fvgs[0].high_price == Decimal("101.5")

    pools = detect_equal_highs_lows(candles, tolerance_bps=Decimal("10"), min_touches=2)
    assert any(p.side == "buy_side" and p.touch_count >= 2 for p in pools)


@pytest.mark.asyncio
async def test_subscriber_risk_is_isolated_and_dispatches_webhook():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    spec = InstrumentSpec(provider="bybit", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT")
    sig = TradeSignal(
        signal_id="sig-dist-1",
        symbol="BTCUSDT",
        direction=TradeDirection.LONG,
        timeframe="15m",
        order_type=OrderType.MARKET,
        entry_price=Decimal("88000"),
        stop_loss=Decimal("87500"),  # $500 risk/unit
        tp1=Decimal("88750"),
        tp2=Decimal("89250"),
        tp3=Decimal("90000"),
        rr_tp1=Decimal("1.5"),
        rr_tp2=Decimal("2.5"),
        rr_tp3=Decimal("4.0"),
        quantity=Decimal("0.200"),
        risk_pct=Decimal("1.0"),
        quality_score=84,
        quality_breakdown={"mtf": 35},
        rationale="Sweep + HTF alignment",
        invalidation_price=Decimal("87500"),
        created_at=now,
        expires_at=now + timedelta(hours=2),
    )

    sub_a = SubscriberProfile(
        subscriber_id="u1",
        tier="pro",
        account_equity_quote=Decimal("10000"),
        risk_per_trade_pct=Decimal("1.0"),  # $100 -> 0.200 BTC
        channels=[DeliveryChannel.WEBHOOK],
        webhook_url="https://example.test/hook-a",
    )
    sub_b = SubscriberProfile(
        subscriber_id="u2",
        tier="vip",
        account_equity_quote=Decimal("50000"),
        risk_per_trade_pct=Decimal("0.5"),  # $250 -> 0.500 BTC
        channels=[DeliveryChannel.WEBHOOK],
        webhook_url="https://example.test/hook-b",
    )

    qty_a, risk_a = compute_subscriber_quantity(sig, sub_a, spec)
    qty_b, risk_b = compute_subscriber_quantity(sig, sub_b, spec)
    assert qty_a == Decimal("0.200") and risk_a == Decimal("100.000")
    assert qty_b == Decimal("0.500") and risk_b == Decimal("250.000")

    mock_post = AsyncMock(return_value=(200, "ok"))
    svc = SignalDistributionService(http_post=mock_post)
    deliveries = await svc.distribute_signal(sig, [sub_a, sub_b], spec)
    assert len(deliveries) == 2
    assert all(d.delivered for d in deliveries)