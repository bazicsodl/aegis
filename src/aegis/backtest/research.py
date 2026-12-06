# src/aegis/backtest/research.py
from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal

from aegis.backtest.engine import SignalGeneratorFn, run_candle_replay_backtest
from aegis.backtest.models import BacktestConfig, BacktestReport
from aegis.market_data.models import Candle, InstrumentSpec
from aegis.signals.models import RiskConfig


@dataclass(frozen=True)
class WalkForwardWindowResult:
    window_index: int
    in_sample_report: BacktestReport
    out_of_sample_report: BacktestReport


@dataclass(frozen=True)
class MonteCarloSummary:
    simulations: int
    median_final_equity: Decimal
    p05_final_equity: Decimal
    p95_final_equity: Decimal
    median_max_drawdown_pct: Decimal
    p95_max_drawdown_pct: Decimal


def run_walk_forward_validation(
    candles: list[Candle],
    spec: InstrumentSpec,
    risk_cfg: RiskConfig,
    bt_cfg: BacktestConfig,
    in_sample_bars: int = 120,
    out_of_sample_bars: int = 40,
    step_bars: int = 40,
    warmup_bars: int = 20,
    signal_fn: SignalGeneratorFn | None = None,
) -> list[WalkForwardWindowResult]:
    """
    Runs rolling in-sample (IS) and out-of-sample (OOS) backtest windows strictly in time order.
    """
    if in_sample_bars <= warmup_bars + 2 or out_of_sample_bars < 2 or step_bars < 1:
        raise ValueError("Invalid walk-forward window configuration.")

    results: list[WalkForwardWindowResult] = []
    window_idx = 0
    cursor = 0

    while cursor + in_sample_bars + out_of_sample_bars <= len(candles):
        is_slice = candles[cursor : cursor + in_sample_bars]
        oos_start = cursor + in_sample_bars
        oos_slice = candles[cursor : oos_start + out_of_sample_bars]

        is_report = run_candle_replay_backtest(
            candles=is_slice,
            spec=spec,
            risk_cfg=risk_cfg,
            bt_cfg=bt_cfg,
            warmup_bars=warmup_bars,
            signal_fn=signal_fn,
        )
        # Evaluate OOS using full history up to end of OOS while scoring OOS window trades
        raw_oos = run_candle_replay_backtest(
            candles=oos_slice,
            spec=spec,
            risk_cfg=risk_cfg,
            bt_cfg=bt_cfg,
            warmup_bars=in_sample_bars - 1,
            signal_fn=signal_fn,
        )
        results.append(
            WalkForwardWindowResult(
                window_index=window_idx,
                in_sample_report=is_report,
                out_of_sample_report=raw_oos,
            )
        )
        window_idx += 1
        cursor += step_bars

    return results


def run_monte_carlo_trade_resample(
    trade_pnls: list[Decimal],
    initial_equity: Decimal = Decimal("10000"),
    simulations: int = 500,
    seed: int = 42,
) -> MonteCarloSummary:
    """
    Bootstraps realized trade PnLs (with replacement) to estimate terminal equity and drawdown distribution.
    """
    if simulations < 1:
        raise ValueError("simulations must be >= 1")
    if not trade_pnls:
        return MonteCarloSummary(
            simulations=simulations,
            median_final_equity=initial_equity,
            p05_final_equity=initial_equity,
            p95_final_equity=initial_equity,
            median_max_drawdown_pct=Decimal("0"),
            p95_max_drawdown_pct=Decimal("0"),
        )

    rng = random.Random(seed)
    n = len(trade_pnls)
    finals: list[Decimal] = []
    drawdowns: list[Decimal] = []

    for _ in range(simulations):
        eq = initial_equity
        peak = eq
        max_dd = Decimal("0")
        for _ in range(n):
            pnl = rng.choice(trade_pnls)
            eq += pnl
            if eq > peak:
                peak = eq
            if peak > Decimal("0"):
                dd = ((peak - eq) / peak) * Decimal("100")
                if dd > max_dd:
                    max_dd = dd
        finals.append(eq)
        drawdowns.append(max_dd)

    finals.sort()
    drawdowns.sort()

    def _percentile(values: list[Decimal], pct: float) -> Decimal:
        idx = min(len(values) - 1, max(0, int(round(pct * (len(values) - 1)))))
        return values[idx]

    return MonteCarloSummary(
        simulations=simulations,
        median_final_equity=_percentile(finals, 0.50),
        p05_final_equity=_percentile(finals, 0.05),
        p95_final_equity=_percentile(finals, 0.95),
        median_max_drawdown_pct=_percentile(drawdowns, 0.50),
        p95_max_drawdown_pct=_percentile(drawdowns, 0.95),
    )