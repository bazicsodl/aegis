# src/aegis/backtest/engine.py
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from typing import Callable

from aegis.backtest.models import BacktestConfig, BacktestReport, BacktestTrade
from aegis.intelligence.engine import analyze_market_intelligence, compute_atr
from aegis.market_data.models import Candle, InstrumentSpec
from aegis.signals.engine import (
    evaluate_mtf_context,
    generate_reclaim_snapback_signal,
    generate_sweep_reversal_signal,
    generate_trend_breakout_signal,
)
from aegis.signals.models import RiskConfig, TradeDirection, TradeSignal

SignalGeneratorFn = Callable[[list[Candle], int, Decimal], TradeSignal | None]


def _apply_slippage_and_spread(
    price: Decimal,
    direction: TradeDirection,
    is_entry: bool,
    cfg: BacktestConfig,
) -> Decimal:
    bps = cfg.slippage_bps + cfg.spread_bps
    factor = bps / Decimal("10000")
    if direction == TradeDirection.LONG:
        return price * (Decimal("1") + factor) if is_entry else price * (Decimal("1") - factor)
    return price * (Decimal("1") - factor) if is_entry else price * (Decimal("1") + factor)


def _fee_for_notional(notional: Decimal, cfg: BacktestConfig) -> Decimal:
    return abs(notional) * (cfg.fee_bps / Decimal("10000"))


def run_candle_replay_backtest(
    candles: list[Candle],
    spec: InstrumentSpec,
    risk_cfg: RiskConfig,
    bt_cfg: BacktestConfig,
    warmup_bars: int = 55,
    signal_fn: SignalGeneratorFn | None = None,
    htf_candles_by_tf: dict[str, list[Candle]] | None = None,
    max_lookback: int = 230,
) -> BacktestReport:
    """
    Replays closed candles chronologically without lookahead bias.
    Supports optional higher-timeframe candle alignment (strictly filtered by close_time <= bar.close_time),
    Chandelier ATR trailing stops, and Donchian opposite-channel trend exits.
    """
    effective_warmup = warmup_bars
    if len(candles) < effective_warmup + 2:
        if len(candles) >= 32:
            effective_warmup = 30
        else:
            raise ValueError("Not enough candles to run backtest with requested warmup.")

    equity = bt_cfg.initial_equity
    peak_equity = equity
    max_dd_pct = Decimal("0")
    equity_curve: list[tuple[datetime, Decimal]] = []
    closed_trades: list[BacktestTrade] = []

    active_signal: TradeSignal | None = None
    remaining_qty = Decimal("0")
    active_sl = Decimal("0")
    best_favorable = Decimal("0")
    bars_held = 0
    tp1_done = False
    tp2_done = False
    trade_pnl_gross = Decimal("0")
    trade_fees = Decimal("0")
    trade_entry_px = Decimal("0")
    trade_entry_time: datetime | None = None
    exit_reasons: list[str] = []

    is_reclaim = signal_fn is None and bt_cfg.strategy_mode == "reclaim_snapback"
    fixed_tp_enabled = True if (signal_fn is not None or is_reclaim) else bt_cfg.use_fixed_tp_exits
    trail_mult = None if (signal_fn is not None or is_reclaim) else bt_cfg.trailing_atr_mult
    ch_exit_n = None if (signal_fn is not None or is_reclaim) else bt_cfg.channel_exit_bars
    max_hold = (bt_cfg.max_hold_bars or 24) if is_reclaim else bt_cfg.max_hold_bars
    tp1_pct = Decimal("100") if is_reclaim else bt_cfg.tp1_close_pct

    htf_cursors: dict[str, int] = {tf: 0 for tf in (htf_candles_by_tf or {})}

    def _default_signal_fn(history: list[Candle], idx: int, cur_equity: Decimal) -> TradeSignal | None:
        snap = analyze_market_intelligence(history, swing_lookback=3)
        snaps = {history[-1].timeframe.value: snap}
        if htf_candles_by_tf:
            bar_close = history[-1].close_time
            for tf_name, htf_bars in htf_candles_by_tf.items():
                cur_pos = htf_cursors[tf_name]
                while cur_pos < len(htf_bars) and htf_bars[cur_pos].close_time <= bar_close:
                    cur_pos += 1
                htf_cursors[tf_name] = cur_pos
                if cur_pos >= 25:
                    htf_window = htf_bars[max(0, cur_pos - max_lookback) : cur_pos]
                    snaps[tf_name] = analyze_market_intelligence(htf_window, swing_lookback=3)

        mtf = evaluate_mtf_context(
            symbol=spec.symbol,
            as_of=history[-1].close_time,
            snapshots_by_tf=snaps,
        )
        dyn_risk = RiskConfig(
            account_equity_quote=cur_equity,
            risk_per_trade_pct=risk_cfg.risk_per_trade_pct,
            min_rr_tp1=risk_cfg.min_rr_tp1,
            min_quality_score=risk_cfg.min_quality_score,
            max_open_risk_pct=risk_cfg.max_open_risk_pct,
            current_open_risk_pct=Decimal("1.0") if active_signal else Decimal("0.0"),
            max_leverage=risk_cfg.max_leverage,
        )
        if bt_cfg.strategy_mode == "reclaim_snapback":
            res = generate_reclaim_snapback_signal(
                mtf=mtf,
                setup_timeframe=history[-1].timeframe.value,
                current_price=history[-1].close,
                spec=spec,
                risk_cfg=dyn_risk,
                now=history[-1].close_time,
            )
            return res if isinstance(res, TradeSignal) else None

        if bt_cfg.strategy_mode == "sweep_reversal":
            res = generate_sweep_reversal_signal(
                mtf=mtf,
                setup_timeframe=history[-1].timeframe.value,
                current_price=history[-1].close,
                spec=spec,
                risk_cfg=dyn_risk,
                now=history[-1].close_time,
            )
            return res if isinstance(res, TradeSignal) else None

        res = generate_trend_breakout_signal(
            mtf=mtf,
            setup_timeframe=history[-1].timeframe.value,
            current_price=history[-1].close,
            spec=spec,
            risk_cfg=dyn_risk,
            now=history[-1].close_time,
        )
        return res if isinstance(res, TradeSignal) else None

    gen = signal_fn or _default_signal_fn

    for i in range(effective_warmup, len(candles)):
        bar = candles[i]
        window_start = max(0, i + 1 - max_lookback)
        history_slice = candles[window_start : i + 1]

        if active_signal is not None and remaining_qty > Decimal("0"):
            sig = active_signal
            bars_held += 1
            sl_hit = (
                (sig.direction == TradeDirection.LONG and bar.low <= active_sl)
                or (sig.direction == TradeDirection.SHORT and bar.high >= active_sl)
            )
            if sl_hit:
                exit_px = _apply_slippage_and_spread(active_sl, sig.direction, is_entry=False, cfg=bt_cfg)
                leg_pnl = (
                    (exit_px - trade_entry_px) * remaining_qty
                    if sig.direction == TradeDirection.LONG
                    else (trade_entry_px - exit_px) * remaining_qty
                )
                leg_fee = _fee_for_notional(exit_px * remaining_qty, bt_cfg)
                trade_pnl_gross += leg_pnl
                trade_fees += leg_fee
                equity += leg_pnl - leg_fee
                exit_reasons.append("SL")
                remaining_qty = Decimal("0")
            else:
                if fixed_tp_enabled:
                    if not tp1_done:
                        tp1_hit = (
                            (sig.direction == TradeDirection.LONG and bar.high >= sig.tp1)
                            or (sig.direction == TradeDirection.SHORT and bar.low <= sig.tp1)
                        )
                        if tp1_hit:
                            part_qty = (
                                remaining_qty
                                if tp1_pct >= Decimal("100")
                                else (sig.quantity * (tp1_pct / Decimal("100"))).quantize(
                                    spec.qty_step, rounding=ROUND_DOWN
                                )
                            )
                            part_qty = min(part_qty, remaining_qty)
                            if part_qty > Decimal("0"):
                                exit_px = _apply_slippage_and_spread(sig.tp1, sig.direction, is_entry=False, cfg=bt_cfg)
                                leg_pnl = (
                                    (exit_px - trade_entry_px) * part_qty
                                    if sig.direction == TradeDirection.LONG
                                    else (trade_entry_px - exit_px) * part_qty
                                )
                                leg_fee = _fee_for_notional(exit_px * part_qty, bt_cfg)
                                trade_pnl_gross += leg_pnl
                                trade_fees += leg_fee
                                equity += leg_pnl - leg_fee
                                remaining_qty -= part_qty
                                tp1_done = True
                                exit_reasons.append("TP1")
                                if bt_cfg.move_sl_to_breakeven_on_tp1:
                                    active_sl = trade_entry_px

                    if remaining_qty > Decimal("0") and not tp2_done:
                        tp2_hit = (
                            (sig.direction == TradeDirection.LONG and bar.high >= sig.tp2)
                            or (sig.direction == TradeDirection.SHORT and bar.low <= sig.tp2)
                        )
                        if tp2_hit:
                            part_qty = (sig.quantity * (bt_cfg.tp2_close_pct / Decimal("100"))).quantize(
                                spec.qty_step, rounding=ROUND_DOWN
                            )
                            part_qty = min(part_qty, remaining_qty)
                            if part_qty > Decimal("0"):
                                exit_px = _apply_slippage_and_spread(sig.tp2, sig.direction, is_entry=False, cfg=bt_cfg)
                                leg_pnl = (
                                    (exit_px - trade_entry_px) * part_qty
                                    if sig.direction == TradeDirection.LONG
                                    else (trade_entry_px - exit_px) * part_qty
                                )
                                leg_fee = _fee_for_notional(exit_px * part_qty, bt_cfg)
                                trade_pnl_gross += leg_pnl
                                trade_fees += leg_fee
                                equity += leg_pnl - leg_fee
                                remaining_qty -= part_qty
                                tp2_done = True
                                exit_reasons.append("TP2")

                    if remaining_qty > Decimal("0"):
                        tp3_hit = (
                            (sig.direction == TradeDirection.LONG and bar.high >= sig.tp3)
                            or (sig.direction == TradeDirection.SHORT and bar.low <= sig.tp3)
                        )
                        if tp3_hit:
                            exit_px = _apply_slippage_and_spread(sig.tp3, sig.direction, is_entry=False, cfg=bt_cfg)
                            leg_pnl = (
                                (exit_px - trade_entry_px) * remaining_qty
                                if sig.direction == TradeDirection.LONG
                                else (trade_entry_px - exit_px) * remaining_qty
                            )
                            leg_fee = _fee_for_notional(exit_px * remaining_qty, bt_cfg)
                            trade_pnl_gross += leg_pnl
                            trade_fees += leg_fee
                            equity += leg_pnl - leg_fee
                            remaining_qty = Decimal("0")
                            exit_reasons.append("TP3")

                # Opposite Donchian channel exit on bar close (zero lookahead: prior ch_exit_n bars)
                if remaining_qty > Decimal("0") and ch_exit_n is not None and i >= ch_exit_n:
                    prior_win = candles[i - ch_exit_n : i]
                    channel_exit = (
                        (sig.direction == TradeDirection.LONG and bar.close < min(c.low for c in prior_win))
                        or (sig.direction == TradeDirection.SHORT and bar.close > max(c.high for c in prior_win))
                    )
                    if channel_exit:
                        exit_px = _apply_slippage_and_spread(bar.close, sig.direction, is_entry=False, cfg=bt_cfg)
                        leg_pnl = (
                            (exit_px - trade_entry_px) * remaining_qty
                            if sig.direction == TradeDirection.LONG
                            else (trade_entry_px - exit_px) * remaining_qty
                        )
                        leg_fee = _fee_for_notional(exit_px * remaining_qty, bt_cfg)
                        trade_pnl_gross += leg_pnl
                        trade_fees += leg_fee
                        equity += leg_pnl - leg_fee
                        remaining_qty = Decimal("0")
                        exit_reasons.append("CH_EXIT")

                # Time-stop exit (e.g. 24-bar max hold for mean-reversion snapback)
                if remaining_qty > Decimal("0") and max_hold is not None and bars_held >= max_hold:
                    exit_px = _apply_slippage_and_spread(bar.close, sig.direction, is_entry=False, cfg=bt_cfg)
                    leg_pnl = (
                        (exit_px - trade_entry_px) * remaining_qty
                        if sig.direction == TradeDirection.LONG
                        else (trade_entry_px - exit_px) * remaining_qty
                    )
                    leg_fee = _fee_for_notional(exit_px * remaining_qty, bt_cfg)
                    trade_pnl_gross += leg_pnl
                    trade_fees += leg_fee
                    equity += leg_pnl - leg_fee
                    remaining_qty = Decimal("0")
                    exit_reasons.append("TIME_EXIT")

                # Chandelier ATR trailing stop update for next bar
                if remaining_qty > Decimal("0") and trail_mult is not None:
                    cur_atr = compute_atr(history_slice, period=14)
                    if cur_atr is not None and cur_atr > Decimal("0"):
                        if sig.direction == TradeDirection.LONG:
                            best_favorable = max(best_favorable, bar.high)
                            trailed = best_favorable - (cur_atr * trail_mult)
                            if trailed > active_sl:
                                active_sl = trailed
                        else:
                            best_favorable = min(best_favorable, bar.low)
                            trailed = best_favorable + (cur_atr * trail_mult)
                            if trailed < active_sl:
                                active_sl = trailed

            if remaining_qty <= Decimal("0") and trade_entry_time is not None:
                net_trade_pnl = trade_pnl_gross - trade_fees
                initial_risk_quote = abs(trade_entry_px - sig.stop_loss) * sig.quantity
                r_mult = (net_trade_pnl / initial_risk_quote) if initial_risk_quote > Decimal("0") else Decimal("0")
                closed_trades.append(
                    BacktestTrade(
                        signal_id=sig.signal_id,
                        symbol=sig.symbol,
                        direction=sig.direction,
                        entry_time=trade_entry_time,
                        exit_time=bar.close_time,
                        entry_price=trade_entry_px,
                        initial_quantity=sig.quantity,
                        realized_pnl_quote=net_trade_pnl,
                        fees_paid_quote=trade_fees,
                        r_multiple=r_mult,
                        exit_reasons=list(exit_reasons),
                    )
                )
                active_signal = None
                trade_entry_time = None
                exit_reasons = []

        if active_signal is None:
            candidate = gen(history_slice, i, equity)
            if candidate is not None and candidate.quantity > Decimal("0"):
                fill_px = _apply_slippage_and_spread(candidate.entry_price, candidate.direction, is_entry=True, cfg=bt_cfg)
                entry_fee = _fee_for_notional(fill_px * candidate.quantity, bt_cfg)
                equity -= entry_fee
                active_signal = candidate
                remaining_qty = candidate.quantity
                active_sl = candidate.stop_loss
                best_favorable = bar.high if candidate.direction == TradeDirection.LONG else bar.low
                bars_held = 0
                tp1_done = False
                tp2_done = False
                trade_pnl_gross = Decimal("0")
                trade_fees = entry_fee
                trade_entry_px = fill_px
                trade_entry_time = bar.close_time
                exit_reasons = []

        equity_curve.append((bar.close_time, equity))
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > Decimal("0"):
            dd_pct = ((peak_equity - equity) / peak_equity) * Decimal("100")
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    total_trades = len(closed_trades)
    wins = [t for t in closed_trades if t.realized_pnl_quote > Decimal("0")]
    losses = [t for t in closed_trades if t.realized_pnl_quote < Decimal("0")]
    win_rate_pct = (
        (Decimal(len(wins)) / Decimal(total_trades)) * Decimal("100")
        if total_trades > 0
        else Decimal("0")
    )
    gross_win = sum((t.realized_pnl_quote for t in wins), Decimal("0"))
    gross_loss = abs(sum((t.realized_pnl_quote for t in losses), Decimal("0")))
    profit_factor = (gross_win / gross_loss) if gross_loss > Decimal("0") else None
    net_profit = equity - bt_cfg.initial_equity
    expectancy = (net_profit / Decimal(total_trades)) if total_trades > 0 else Decimal("0")
    avg_r = (
        sum((t.r_multiple for t in closed_trades), Decimal("0")) / Decimal(total_trades)
        if total_trades > 0
        else Decimal("0")
    )

    return BacktestReport(
        symbol=spec.symbol,
        timeframe=candles[-1].timeframe.value,
        start_time=candles[effective_warmup].open_time,
        end_time=candles[-1].close_time,
        initial_equity=bt_cfg.initial_equity,
        final_equity=equity,
        net_profit=net_profit,
        total_trades=total_trades,
        winning_trades=len(wins),
        losing_trades=len(losses),
        win_rate_pct=win_rate_pct,
        profit_factor=profit_factor,
        expectancy_quote=expectancy,
        avg_r_multiple=avg_r,
        max_drawdown_pct=max_dd_pct,
        trades=closed_trades,
        equity_curve=equity_curve,
    )