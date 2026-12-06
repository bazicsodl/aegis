# src/aegis/backtest/models.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from aegis.signals.models import TradeDirection


@dataclass(frozen=True)
class BacktestConfig:
    initial_equity: Decimal = Decimal("10000")
    fee_bps: Decimal = Decimal("5.5")          # Per-side taker/execution fee in bps
    slippage_bps: Decimal = Decimal("2.0")       # Adverse price slippage in bps
    spread_bps: Decimal = Decimal("1.0")         # Half-spread impact in bps
    tp1_close_pct: Decimal = Decimal("40")       # % of position closed at TP1
    tp2_close_pct: Decimal = Decimal("30")       # % of position closed at TP2
    tp3_close_pct: Decimal = Decimal("30")       # % of position closed at TP3
    move_sl_to_breakeven_on_tp1: bool = True
    strategy_mode: str = "trend_breakout"        # "reclaim_snapback" | "trend_breakout" | "sweep_reversal"
    trailing_atr_mult: Decimal | None = Decimal("3.5")
    channel_exit_bars: int | None = 10
    use_fixed_tp_exits: bool = False             # Trend runner exits via channel/ATR trail when False
    max_hold_bars: int | None = None             # Optional time stop (e.g. 24 bars for reclaim_snapback)


@dataclass
class BacktestTrade:
    signal_id: str
    symbol: str
    direction: TradeDirection
    entry_time: datetime
    exit_time: datetime
    entry_price: Decimal
    initial_quantity: Decimal
    realized_pnl_quote: Decimal
    fees_paid_quote: Decimal
    r_multiple: Decimal
    exit_reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BacktestReport:
    symbol: str
    timeframe: str
    start_time: datetime
    end_time: datetime
    initial_equity: Decimal
    final_equity: Decimal
    net_profit: Decimal
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: Decimal
    profit_factor: Decimal | None
    expectancy_quote: Decimal
    avg_r_multiple: Decimal
    max_drawdown_pct: Decimal
    trades: list[BacktestTrade]
    equity_curve: list[tuple[datetime, Decimal]]