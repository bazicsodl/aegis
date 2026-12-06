# tests/backtest/test_engine.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from aegis.backtest.engine import run_candle_replay_backtest
from aegis.backtest.models import BacktestConfig
from aegis.market_data.models import Candle, InstrumentSpec, Timeframe
from aegis.signals.models import OrderType, RiskConfig, TradeDirection, TradeSignal


def test_backtest_executes_tp1_and_records_fees():
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    candles: list[Candle] = []
    for i in range(40):
        t0 = base + timedelta(minutes=15 * i)
        px = Decimal("88000") + Decimal(i * 10)
        high = px + Decimal("1000") if i >= 33 else px + Decimal("200")
        candles.append(
            Candle(
                provider="bybit",
                symbol="BTCUSDT",
                timeframe=Timeframe.M15,
                open_time=t0,
                close_time=t0 + timedelta(minutes=15),
                open=px,
                high=high,
                low=px - Decimal("100"),
                close=px + Decimal("50"),
                volume=Decimal("100"),
                is_closed=True,
            )
        )

    spec = InstrumentSpec(provider="bybit", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT")
    risk_cfg = RiskConfig(account_equity_quote=Decimal("10000"), risk_per_trade_pct=Decimal("1.0"))
    bt_cfg = BacktestConfig(
        initial_equity=Decimal("10000"),
        fee_bps=Decimal("5.0"),
        slippage_bps=Decimal("0"),
        spread_bps=Decimal("0"),
    )

    def injected_signal(history, idx, cur_eq):
        if idx == 31:
            return TradeSignal(
                signal_id=str(uuid4()),
                symbol="BTCUSDT",
                direction=TradeDirection.LONG,
                timeframe="15m",
                order_type=OrderType.MARKET,
                entry_price=Decimal("88360"),
                stop_loss=Decimal("87860"),
                tp1=Decimal("89110"),
                tp2=Decimal("89610"),
                tp3=Decimal("90360"),
                rr_tp1=Decimal("1.5"),
                rr_tp2=Decimal("2.5"),
                rr_tp3=Decimal("4.0"),
                quantity=Decimal("0.200"),
                risk_pct=Decimal("1.0"),
                quality_score=85,
                quality_breakdown={"test": 85},
                rationale="test long",
                invalidation_price=Decimal("87860"),
                created_at=history[-1].close_time,
                expires_at=history[-1].close_time + timedelta(hours=2),
            )
        return None

    report = run_candle_replay_backtest(
        candles=candles,
        spec=spec,
        risk_cfg=risk_cfg,
        bt_cfg=bt_cfg,
        warmup_bars=30,
        signal_fn=injected_signal,
    )

    assert report.total_trades == 1
    assert report.trades[0].fees_paid_quote > Decimal("0")
    assert "TP1" in report.trades[0].exit_reasons