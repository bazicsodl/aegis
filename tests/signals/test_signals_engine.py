# tests/signals/test_engine.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from aegis.market_data.models import InstrumentSpec
from aegis.signals.engine import SignalLifecycleTracker, calculate_position_size
from aegis.signals.models import NoTradeReason, RiskConfig, SignalStatus, TradeDirection, TradeSignal


def test_position_sizing_rounds_down_to_step_and_checks_risk():
    spec = InstrumentSpec(
        provider="bybit",
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.10"),
        qty_step=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("5.0"),
        max_leverage=Decimal("20"),
    )
    risk = RiskConfig(
        account_equity_quote=Decimal("10000"),
        risk_per_trade_pct=Decimal("1.0"),  # $100 risk budget
        max_open_risk_pct=Decimal("3.0"),
        current_open_risk_pct=Decimal("1.0"),
    )

    # Entry 88000, SL 87500 -> $500 stop distance -> raw qty = 100 / 500 = 0.200 BTC
    res = calculate_position_size(Decimal("88000"), Decimal("87500"), spec, risk)
    assert res.approved is True
    assert res.quantity == Decimal("0.200")
    assert res.risk_amount_quote == Decimal("100.000")
    assert res.actual_risk_pct == Decimal("1.0")


def test_position_sizing_blocks_when_max_open_risk_exceeded():
    spec = InstrumentSpec(provider="bybit", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT")
    risk = RiskConfig(
        account_equity_quote=Decimal("10000"),
        risk_per_trade_pct=Decimal("1.5"),
        max_open_risk_pct=Decimal("3.0"),
        current_open_risk_pct=Decimal("2.0"),
    )
    res = calculate_position_size(Decimal("88000"), Decimal("87500"), spec, risk)
    assert res.approved is False
    assert res.rejection_reason == NoTradeReason.RISK_LIMIT_EXCEEDED


def test_lifecycle_tracker_enforces_valid_transitions():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    sig = TradeSignal(
        signal_id="sig-1",
        symbol="BTCUSDT",
        direction=TradeDirection.LONG,
        timeframe="15m",
        order_type=None,  # type: ignore[arg-type]
        entry_price=Decimal("88000"),
        stop_loss=Decimal("87500"),
        tp1=Decimal("88750"),
        tp2=Decimal("89250"),
        tp3=Decimal("90000"),
        rr_tp1=Decimal("1.5"),
        rr_tp2=Decimal("2.5"),
        rr_tp3=Decimal("4.0"),
        quantity=Decimal("0.200"),
        risk_pct=Decimal("1.0"),
        quality_score=82,
        quality_breakdown={"mtf_alignment": 35},
        rationale="test",
        invalidation_price=Decimal("87500"),
        created_at=now,
        expires_at=now + timedelta(hours=2),
        status=SignalStatus.CONFIRMED,
    )
    # Fix order_type cleanly
    sig = TradeSignal(**{**sig.__dict__, "order_type": __import__("aegis.signals.models", fromlist=["OrderType"]).OrderType.MARKET})

    tracker = SignalLifecycleTracker()
    tracker.register(sig)
    tracker.transition("sig-1", SignalStatus.ACTIVE, now + timedelta(minutes=1), "Filled")
    tracker.transition("sig-1", SignalStatus.TP1_HIT, now + timedelta(minutes=30), "TP1 reached")

    assert tracker.get_status("sig-1") == SignalStatus.TP1_HIT
    assert len(tracker.history("sig-1")) == 3

    with pytest.raises(ValueError):
        tracker.transition("sig-1", SignalStatus.PENDING, now + timedelta(minutes=31), "Illegal jump")


def test_trend_breakout_signal_triggers_on_confirmed_20bar_breakout():
    from aegis.intelligence.engine import analyze_market_intelligence
    from aegis.market_data.models import Candle, Timeframe
    from aegis.signals.engine import evaluate_mtf_context, generate_trend_breakout_signal

    start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    candles: list[Candle] = []
    for i in range(61):
        t0 = start + timedelta(days=i)
        base = Decimal("40000") + Decimal(i * 150)
        if i == 60:
            open_px = base
            close_px = base + Decimal("1800")
            high_px = close_px + Decimal("200")
            low_px = open_px - Decimal("100")
            vol = Decimal("500")
        else:
            open_px = base
            close_px = base + Decimal("100")
            high_px = close_px + Decimal("150")
            low_px = open_px - Decimal("150")
            vol = Decimal("200")
        candles.append(
            Candle(
                provider="binance",
                symbol="BTCUSDT",
                timeframe=Timeframe.D1,
                open_time=t0,
                close_time=t0 + timedelta(days=1),
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
                volume=vol,
                is_closed=True,
            )
        )

    snap = analyze_market_intelligence(candles)
    assert snap.ema_20 is not None and snap.ema_50 is not None and snap.ema_20 > snap.ema_50
    assert snap.donchian_high_20 is not None and candles[-1].close > snap.donchian_high_20

    mtf = evaluate_mtf_context("BTCUSDT", candles[-1].close_time, {"1d": snap})
    spec = InstrumentSpec(provider="binance", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT")
    risk_cfg = RiskConfig(account_equity_quote=Decimal("10000"), risk_per_trade_pct=Decimal("1.0"))

    sig = generate_trend_breakout_signal(
        mtf=mtf,
        setup_timeframe="1d",
        current_price=candles[-1].close,
        spec=spec,
        risk_cfg=risk_cfg,
        now=candles[-1].close_time,
    )
    assert isinstance(sig, TradeSignal)
    assert sig.direction == TradeDirection.LONG
    assert sig.stop_loss < sig.entry_price < sig.tp1
    assert sig.quality_score >= 75

    tracker = SignalLifecycleTracker()
    tracker.register_signal(sig, reason="Test breakout registration", at=candles[-1].close_time)
    assert tracker.get_status(sig.signal_id) == SignalStatus.CONFIRMED


def test_reclaim_snapback_signal_triggers_on_bb_rsi3_dip_and_reclaim():
    from aegis.intelligence.engine import analyze_market_intelligence
    from aegis.market_data.models import Candle, Timeframe
    from aegis.signals.engine import evaluate_mtf_context, generate_reclaim_snapback_signal

    start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    htf_candles: list[Candle] = []
    for i in range(60):
        t0 = start + timedelta(days=i)
        px = Decimal("2500") + Decimal(i * 8)
        htf_candles.append(
            Candle(
                provider="binance",
                symbol="ETHUSDT",
                timeframe=Timeframe.D1,
                open_time=t0,
                close_time=t0 + timedelta(days=1),
                open=px,
                high=px + Decimal("20"),
                low=px - Decimal("10"),
                close=px + Decimal("10"),
                volume=Decimal("500"),
                is_closed=True,
            )
        )

    ltf_candles: list[Candle] = []
    for i in range(210):
        t0 = start + timedelta(hours=4 * i)
        base = Decimal("2600") + Decimal(i * 2)
        if i == 207:
            o, h, l, c = base, base + Decimal("5"), base - Decimal("40"), base - Decimal("35")
        elif i == 208:
            prev_c = ltf_candles[-1].close
            o, h, l, c = prev_c, prev_c + Decimal("4"), prev_c - Decimal("90"), prev_c - Decimal("85")
        elif i == 209:
            prev_c = ltf_candles[-1].close
            o, h, l, c = prev_c, prev_c + Decimal("45"), prev_c - Decimal("5"), prev_c + Decimal("40")
        else:
            o, h, l, c = base, base + Decimal("16"), base - Decimal("12"), base + Decimal("4")
        ltf_candles.append(
            Candle(
                provider="binance",
                symbol="ETHUSDT",
                timeframe=Timeframe.H4,
                open_time=t0,
                close_time=t0 + timedelta(hours=4),
                open=o,
                high=h,
                low=l,
                close=c,
                volume=Decimal("250"),
                is_closed=True,
            )
        )

    snap_4h = analyze_market_intelligence(ltf_candles)
    snap_1d = analyze_market_intelligence(htf_candles)
    mtf = evaluate_mtf_context("ETHUSDT", ltf_candles[-1].close_time, {"4h": snap_4h, "1d": snap_1d})
    spec = InstrumentSpec(provider="binance", symbol="ETHUSDT", base_asset="ETH", quote_asset="USDT")
    risk_cfg = RiskConfig(account_equity_quote=Decimal("10000"), risk_per_trade_pct=Decimal("1.0"))

    sig = generate_reclaim_snapback_signal(
        mtf=mtf,
        setup_timeframe="4h",
        current_price=ltf_candles[-1].close,
        spec=spec,
        risk_cfg=risk_cfg,
        now=ltf_candles[-1].close_time,
    )
    assert isinstance(sig, TradeSignal)
    assert sig.direction == TradeDirection.LONG
    assert "reclaim_snapback" in sig.quality_breakdown
    assert sig.stop_loss < sig.entry_price < sig.tp1
    assert sig.quality_score >= 82

    # Verify A-grade pair hygiene skips BTCUSDT on 4h Reclaim Snapback by default
    btc_spec = InstrumentSpec(provider="binance", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT")
    btc_res = generate_reclaim_snapback_signal(
        mtf=mtf,
        setup_timeframe="4h",
        current_price=ltf_candles[-1].close,
        spec=btc_spec,
        risk_cfg=risk_cfg,
        now=ltf_candles[-1].close_time,
    )
    assert btc_res == NoTradeReason.NO_VALID_SETUP