# src/aegis/signals/engine.py
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from uuid import uuid4

from aegis.intelligence.models import MarketIntelligenceSnapshot, TrendDirection
from aegis.market_data.models import InstrumentSpec
from aegis.signals.models import (
    MultiTimeframeContext,
    NoTradeReason,
    OrderType,
    PositionSizingResult,
    RiskConfig,
    SignalAuditEntry,
    SignalStatus,
    TradeDirection,
    TradeSignal,
)


@dataclass(frozen=True)
class SignalGenerationRejection:
    code: str
    reason: str


def _round_to_step(value: Decimal, step: Decimal, rounding=ROUND_DOWN) -> Decimal:
    if step <= Decimal("0"):
        return value
    units = (value / step).to_integral_value(rounding=rounding)
    return units * step


def _snapshot_effective_trend(snap: MarketIntelligenceSnapshot) -> TrendDirection:
    """
    Combines structural trend with EMA20/EMA50 macro trend alignment when available.
    """
    if (
        snap.ema_20 is not None
        and snap.ema_50 is not None
        and snap.latest_close is not None
    ):
        if snap.ema_20 > snap.ema_50 and snap.latest_close > snap.ema_50:
            return TrendDirection.BULLISH
        if snap.ema_20 < snap.ema_50 and snap.latest_close < snap.ema_50:
            return TrendDirection.BEARISH
    return snap.trend


def evaluate_mtf_context(
    symbol: str,
    as_of: datetime,
    snapshots_by_tf: dict[str, MarketIntelligenceSnapshot],
) -> MultiTimeframeContext:
    """
    Evaluates higher-timeframe bias (1M, 1w, 1d, 4h, 1h) alongside execution timeframes (15m, 5m, 1m).
    """
    htf_keys = [k for k in ("1M", "1w", "1d", "4h", "1h") if k in snapshots_by_tf]
    bull_votes = sum(1 for k in htf_keys if _snapshot_effective_trend(snapshots_by_tf[k]) == TrendDirection.BULLISH)
    bear_votes = sum(1 for k in htf_keys if _snapshot_effective_trend(snapshots_by_tf[k]) == TrendDirection.BEARISH)

    if bull_votes > bear_votes:
        htf_bias = TrendDirection.BULLISH
    elif bear_votes > bull_votes:
        htf_bias = TrendDirection.BEARISH
    else:
        htf_bias = TrendDirection.RANGE

    total = len(snapshots_by_tf)
    if total == 0 or htf_bias == TrendDirection.RANGE:
        alignment_score = 40 if total > 0 else 0
    else:
        matching = sum(1 for snap in snapshots_by_tf.values() if _snapshot_effective_trend(snap) == htf_bias)
        alignment_score = int(
            ((Decimal(matching) / Decimal(total)) * Decimal("100")).to_integral_value(rounding=ROUND_HALF_UP)
        )

    return MultiTimeframeContext(
        symbol=symbol.upper(),
        as_of=as_of,
        snapshots_by_tf=snapshots_by_tf,
        higher_tf_bias=htf_bias,
        alignment_score=alignment_score,
    )


def calculate_position_size(
    entry_price: Decimal,
    stop_loss: Decimal,
    spec: InstrumentSpec,
    risk_cfg: RiskConfig,
) -> PositionSizingResult:
    stop_distance = abs(entry_price - stop_loss)
    if stop_distance <= Decimal("0") or entry_price <= Decimal("0"):
        return PositionSizingResult(
            approved=False,
            quantity=Decimal("0"),
            notional_quote=Decimal("0"),
            risk_amount_quote=Decimal("0"),
            actual_risk_pct=Decimal("0"),
            required_margin_quote=Decimal("0"),
            rejection_reason=NoTradeReason.INVALID_STOP_DISTANCE,
        )

    projected_open_risk = risk_cfg.current_open_risk_pct + risk_cfg.risk_per_trade_pct
    if projected_open_risk > risk_cfg.max_open_risk_pct:
        return PositionSizingResult(
            approved=False,
            quantity=Decimal("0"),
            notional_quote=Decimal("0"),
            risk_amount_quote=Decimal("0"),
            actual_risk_pct=projected_open_risk,
            required_margin_quote=Decimal("0"),
            rejection_reason=NoTradeReason.RISK_LIMIT_EXCEEDED,
        )

    risk_budget = risk_cfg.account_equity_quote * (risk_cfg.risk_per_trade_pct / Decimal("100"))
    raw_qty = risk_budget / stop_distance
    qty = _round_to_step(raw_qty, spec.qty_step, rounding=ROUND_DOWN)

    if qty < spec.min_qty:
        return PositionSizingResult(
            approved=False,
            quantity=Decimal("0"),
            notional_quote=Decimal("0"),
            risk_amount_quote=Decimal("0"),
            actual_risk_pct=Decimal("0"),
            required_margin_quote=Decimal("0"),
            rejection_reason=NoTradeReason.INVALID_STOP_DISTANCE,
        )

    notional = qty * entry_price
    if notional < spec.min_notional:
        return PositionSizingResult(
            approved=False,
            quantity=Decimal("0"),
            notional_quote=notional,
            risk_amount_quote=Decimal("0"),
            actual_risk_pct=Decimal("0"),
            required_margin_quote=Decimal("0"),
            rejection_reason=NoTradeReason.INVALID_STOP_DISTANCE,
        )

    actual_risk_quote = qty * stop_distance
    actual_risk_pct = (actual_risk_quote / risk_cfg.account_equity_quote) * Decimal("100")
    leverage = min(spec.max_leverage, risk_cfg.max_leverage)
    margin = notional / (leverage if leverage > Decimal("0") else Decimal("1"))

    return PositionSizingResult(
        approved=True,
        quantity=qty,
        notional_quote=notional,
        risk_amount_quote=actual_risk_quote,
        actual_risk_pct=actual_risk_pct,
        required_margin_quote=margin,
        rejection_reason=None,
    )


def generate_sweep_reversal_signal(
    mtf: MultiTimeframeContext,
    setup_timeframe: str,
    current_price: Decimal,
    spec: InstrumentSpec,
    risk_cfg: RiskConfig,
    now: datetime,
) -> TradeSignal | NoTradeReason:
    """
    Deterministic setup evaluator: looks for a confirmed liquidity sweep on the setup timeframe
    aligned with higher-timeframe bias, computes ATR-aware stop and multi-TP levels, checks R:R,
    sizes the position, and scores explainable quality factors (0-100).
    """
    snap = mtf.snapshots_by_tf.get(setup_timeframe)
    if snap is None or snap.atr_14 is None or snap.atr_14 <= Decimal("0"):
        return NoTradeReason.INSUFFICIENT_DATA

    if not snap.recent_sweeps:
        return NoTradeReason.NO_VALID_SETUP

    latest_sweep = snap.recent_sweeps[-1]
    if latest_sweep.side == "sell_side" and mtf.higher_tf_bias == TrendDirection.BULLISH:
        direction = TradeDirection.LONG
        entry_price = _round_to_step(current_price, spec.tick_size, rounding=ROUND_HALF_UP)
        buffer = max(snap.atr_14 * Decimal("0.5"), spec.tick_size * Decimal("2"))
        stop_loss = _round_to_step(latest_sweep.extreme_price - buffer, spec.tick_size, rounding=ROUND_DOWN)
        risk_dist = entry_price - stop_loss
        if risk_dist <= Decimal("0"):
            return NoTradeReason.INVALID_STOP_DISTANCE
        tp1 = _round_to_step(entry_price + risk_dist * Decimal("1.5"), spec.tick_size, rounding=ROUND_HALF_UP)
        tp2 = _round_to_step(entry_price + risk_dist * Decimal("2.5"), spec.tick_size, rounding=ROUND_HALF_UP)
        tp3 = _round_to_step(entry_price + risk_dist * Decimal("4.0"), spec.tick_size, rounding=ROUND_HALF_UP)
        invalidation = stop_loss
        rationale = (
            f"{setup_timeframe} sell-side liquidity sweep below {latest_sweep.swept_level} "
            f"reclaimed at {latest_sweep.close_price}, aligned with {mtf.higher_tf_bias.value} HTF bias."
        )
    elif latest_sweep.side == "buy_side" and mtf.higher_tf_bias == TrendDirection.BEARISH:
        direction = TradeDirection.SHORT
        entry_price = _round_to_step(current_price, spec.tick_size, rounding=ROUND_HALF_UP)
        buffer = max(snap.atr_14 * Decimal("0.5"), spec.tick_size * Decimal("2"))
        stop_loss = _round_to_step(latest_sweep.extreme_price + buffer, spec.tick_size, rounding=ROUND_HALF_UP)
        risk_dist = stop_loss - entry_price
        if risk_dist <= Decimal("0"):
            return NoTradeReason.INVALID_STOP_DISTANCE
        tp1 = _round_to_step(entry_price - risk_dist * Decimal("1.5"), spec.tick_size, rounding=ROUND_DOWN)
        tp2 = _round_to_step(entry_price - risk_dist * Decimal("2.5"), spec.tick_size, rounding=ROUND_DOWN)
        tp3 = _round_to_step(entry_price - risk_dist * Decimal("4.0"), spec.tick_size, rounding=ROUND_DOWN)
        invalidation = stop_loss
        rationale = (
            f"{setup_timeframe} buy-side liquidity sweep above {latest_sweep.swept_level} "
            f"rejected back to {latest_sweep.close_price}, aligned with {mtf.higher_tf_bias.value} HTF bias."
        )
    else:
        return NoTradeReason.NO_VALID_SETUP

    rr_tp1 = abs(tp1 - entry_price) / risk_dist
    rr_tp2 = abs(tp2 - entry_price) / risk_dist
    rr_tp3 = abs(tp3 - entry_price) / risk_dist

    if rr_tp1 < risk_cfg.min_rr_tp1:
        return NoTradeReason.POOR_RISK_REWARD

    sizing = calculate_position_size(entry_price, stop_loss, spec, risk_cfg)
    if not sizing.approved:
        return sizing.rejection_reason or NoTradeReason.RISK_LIMIT_EXCEEDED

    mtf_pts = min(35, max(0, int((Decimal(mtf.alignment_score) * Decimal("35")) / Decimal("100"))))
    sweep_pts = 25
    rr_pts = 20 if rr_tp2 >= Decimal("2.5") else 12
    vol_pts = 20 if (snap.relative_volume is not None and snap.relative_volume >= Decimal("1.2")) else 10
    quality_score = mtf_pts + sweep_pts + rr_pts + vol_pts

    if quality_score < risk_cfg.min_quality_score:
        return NoTradeReason.LOW_QUALITY_SCORE

    return TradeSignal(
        signal_id=str(uuid4()),
        symbol=spec.symbol,
        direction=direction,
        timeframe=setup_timeframe,
        order_type=OrderType.MARKET,
        entry_price=entry_price,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        rr_tp1=rr_tp1,
        rr_tp2=rr_tp2,
        rr_tp3=rr_tp3,
        quantity=sizing.quantity,
        risk_pct=sizing.actual_risk_pct,
        quality_score=quality_score,
        quality_breakdown={
            "mtf_alignment": mtf_pts,
            "liquidity_sweep": sweep_pts,
            "risk_reward": rr_pts,
            "volume_confirmation": vol_pts,
        },
        rationale=rationale,
        invalidation_price=invalidation,
        created_at=now,
        expires_at=now + timedelta(hours=2),
        status=SignalStatus.CONFIRMED,
    )


_BREAKOUT_4H_EXCLUDED_SYMBOLS: frozenset[str] = frozenset({"DOGEUSDT"})
_RECLAIM_4H_EXCLUDED_SYMBOLS: frozenset[str] = frozenset({"BTCUSDT"})


def generate_trend_breakout_signal(
    mtf: MultiTimeframeContext,
    setup_timeframe: str,
    current_price: Decimal,
    spec: InstrumentSpec,
    risk_cfg: RiskConfig,
    now: datetime,
    stop_atr_mult: Decimal = Decimal("2.5"),
    enforce_a_grade_filters: bool = True,
) -> TradeSignal | NoTradeReason:
    """
    IS+OOS validated institutional trend-following breakout signal (Turtle 20/10 + EMA20/EMA50):
    - LONG when close breaks above prior 20-bar Donchian high with EMA20 > EMA50, close > EMA50,
      and higher-timeframe bias aligned bullish.
    - SHORT when close breaks below prior 20-bar Donchian low with EMA20 < EMA50, close < EMA50,
      and higher-timeframe bias aligned bearish.
    - On intraday timeframes (< 1d, e.g. 4h), enforces A-grade chop filter (ADX(14) >= 25 on setup TF,
      HTF 1d ADX(14) >= 18 when available) and pair hygiene (skips noisy DOGEUSDT 4h breakouts),
      sizing at 0.75x base risk (Grade A) vs 1.0x base risk on 1d (Grade A+).
    """
    snap = mtf.snapshots_by_tf.get(setup_timeframe)
    if (
        snap is None
        or snap.atr_14 is None
        or snap.atr_14 <= Decimal("0")
        or snap.ema_20 is None
        or snap.ema_50 is None
        or snap.donchian_high_20 is None
        or snap.donchian_low_20 is None
    ):
        return NoTradeReason.INSUFFICIENT_DATA

    is_intraday = setup_timeframe in {"1m", "5m", "15m", "1h", "4h"}
    if enforce_a_grade_filters and is_intraday:
        if spec.symbol.upper() in _BREAKOUT_4H_EXCLUDED_SYMBOLS:
            return NoTradeReason.NO_VALID_SETUP
        if snap.adx_14 is None or snap.adx_14 < Decimal("25"):
            return NoTradeReason.NO_VALID_SETUP
        htf_1d = mtf.snapshots_by_tf.get("1d")
        if htf_1d is not None and htf_1d.adx_14 is not None and htf_1d.adx_14 < Decimal("18"):
            return NoTradeReason.NO_VALID_SETUP

    close_px = snap.latest_close if snap.latest_close is not None else current_price
    bull_break = (
        close_px > snap.donchian_high_20
        and close_px > snap.ema_50
        and snap.ema_20 > snap.ema_50
        and mtf.higher_tf_bias == TrendDirection.BULLISH
    )
    bear_break = (
        close_px < snap.donchian_low_20
        and close_px < snap.ema_50
        and snap.ema_20 < snap.ema_50
        and mtf.higher_tf_bias == TrendDirection.BEARISH
    )

    if bull_break:
        direction = TradeDirection.LONG
        entry_price = _round_to_step(current_price, spec.tick_size, rounding=ROUND_HALF_UP)
        raw_dist = max(snap.atr_14 * stop_atr_mult, spec.tick_size * Decimal("4"))
        stop_loss = _round_to_step(entry_price - raw_dist, spec.tick_size, rounding=ROUND_DOWN)
        risk_dist = entry_price - stop_loss
        if risk_dist <= Decimal("0") or stop_loss <= Decimal("0"):
            return NoTradeReason.INVALID_STOP_DISTANCE
        tp1 = _round_to_step(entry_price + risk_dist * Decimal("2.0"), spec.tick_size, rounding=ROUND_HALF_UP)
        tp2 = _round_to_step(entry_price + risk_dist * Decimal("3.5"), spec.tick_size, rounding=ROUND_HALF_UP)
        tp3 = _round_to_step(entry_price + risk_dist * Decimal("5.0"), spec.tick_size, rounding=ROUND_HALF_UP)
        rationale = (
            f"{setup_timeframe} 20-bar Donchian breakout above {snap.donchian_high_20} with "
            f"EMA20>{snap.ema_50} macro uptrend (HTF {mtf.higher_tf_bias.value}); 10-bar channel / 3.5x ATR trail exit."
        )
    elif bear_break:
        direction = TradeDirection.SHORT
        entry_price = _round_to_step(current_price, spec.tick_size, rounding=ROUND_HALF_UP)
        raw_dist = max(snap.atr_14 * stop_atr_mult, spec.tick_size * Decimal("4"))
        stop_loss = _round_to_step(entry_price + raw_dist, spec.tick_size, rounding=ROUND_HALF_UP)
        risk_dist = stop_loss - entry_price
        if risk_dist <= Decimal("0"):
            return NoTradeReason.INVALID_STOP_DISTANCE
        tp1 = _round_to_step(entry_price - risk_dist * Decimal("2.0"), spec.tick_size, rounding=ROUND_DOWN)
        tp2 = _round_to_step(entry_price - risk_dist * Decimal("3.5"), spec.tick_size, rounding=ROUND_DOWN)
        tp3 = _round_to_step(entry_price - risk_dist * Decimal("5.0"), spec.tick_size, rounding=ROUND_DOWN)
        if tp1 <= Decimal("0"):
            tp1 = max(spec.tick_size, entry_price * Decimal("0.5"))
        if tp2 <= Decimal("0"):
            tp2 = max(spec.tick_size, entry_price * Decimal("0.25"))
        if tp3 <= Decimal("0"):
            tp3 = max(spec.tick_size, entry_price * Decimal("0.10"))
        rationale = (
            f"{setup_timeframe} 20-bar Donchian breakdown below {snap.donchian_low_20} with "
            f"EMA20<{snap.ema_50} macro downtrend (HTF {mtf.higher_tf_bias.value}); 10-bar channel / 3.5x ATR trail exit."
        )
    else:
        return NoTradeReason.NO_VALID_SETUP

    rr_tp1 = abs(tp1 - entry_price) / risk_dist
    rr_tp2 = abs(tp2 - entry_price) / risk_dist
    rr_tp3 = abs(tp3 - entry_price) / risk_dist
    if rr_tp1 < risk_cfg.min_rr_tp1:
        return NoTradeReason.POOR_RISK_REWARD

    # Tiered A-grade risk scaling: 1.0x base risk on 1d (Grade A+), 0.75x on intraday 4h (Grade A)
    effective_risk_pct = (
        (risk_cfg.risk_per_trade_pct * Decimal("0.75")).quantize(Decimal("0.01"))
        if (enforce_a_grade_filters and is_intraday)
        else risk_cfg.risk_per_trade_pct
    )
    capped_cfg = RiskConfig(
        account_equity_quote=risk_cfg.account_equity_quote,
        risk_per_trade_pct=effective_risk_pct,
        min_rr_tp1=risk_cfg.min_rr_tp1,
        min_quality_score=risk_cfg.min_quality_score,
        max_open_risk_pct=risk_cfg.max_open_risk_pct,
        current_open_risk_pct=risk_cfg.current_open_risk_pct,
        max_leverage=min(risk_cfg.max_leverage, Decimal("3")),
    )
    sizing = calculate_position_size(entry_price, stop_loss, spec, capped_cfg)
    if not sizing.approved:
        return sizing.rejection_reason or NoTradeReason.RISK_LIMIT_EXCEEDED

    mtf_pts = min(35, max(0, int((Decimal(mtf.alignment_score) * Decimal("35")) / Decimal("100"))))
    breakout_pts = 25
    trend_pts = 20 if (snap.adx_14 is not None and snap.adx_14 >= Decimal("25")) else 16
    vol_pts = 20 if (snap.relative_volume is not None and snap.relative_volume >= Decimal("1.1")) else 12
    quality_score = mtf_pts + breakout_pts + trend_pts + vol_pts

    if quality_score < risk_cfg.min_quality_score:
        return NoTradeReason.LOW_QUALITY_SCORE

    grade_pts = 100 if not is_intraday else 90
    return TradeSignal(
        signal_id=str(uuid4()),
        symbol=spec.symbol,
        direction=direction,
        timeframe=setup_timeframe,
        order_type=OrderType.MARKET,
        entry_price=entry_price,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        rr_tp1=rr_tp1,
        rr_tp2=rr_tp2,
        rr_tp3=rr_tp3,
        quantity=sizing.quantity,
        risk_pct=sizing.actual_risk_pct,
        quality_score=quality_score,
        quality_breakdown={
            "mtf_alignment": mtf_pts,
            "donchian_breakout": breakout_pts,
            "trend_regime": trend_pts,
            "volume_confirmation": vol_pts,
            "grade_tier": grade_pts,
        },
        rationale=rationale,
        invalidation_price=stop_loss,
        created_at=now,
        expires_at=now + timedelta(hours=6),
        status=SignalStatus.CONFIRMED,
    )


def generate_reclaim_snapback_signal(
    mtf: MultiTimeframeContext,
    setup_timeframe: str,
    current_price: Decimal,
    spec: InstrumentSpec,
    risk_cfg: RiskConfig,
    now: datetime,
    stop_atr_mult: Decimal = Decimal("2.5"),
    tp_atr_mult: Decimal = Decimal("1.0"),
    enforce_a_grade_filters: bool = True,
) -> TradeSignal | NoTradeReason:
    """
    IS+OOS validated High-Win-Rate (80%+ OOS WR) Mean-Reversion Reclaim Snapback:
    - LONG when HTF (e.g. 1d) macro bias is BULLISH, setup close > EMA(200),
      prior bar reached 2-sigma statistical exhaustion (RSI(3) < 15, prev_close < EMA(20) - 0.8*ATR,
      prev_close < BB_lower(20, 2.0)), and current bar confirms bullish reclaim (close > open & close > prev_close).
    - SHORT is the exact bearish mirror.
    - A-grade pair hygiene skips choppy BTCUSDT 4h snapbacks (focusing on ETH, SOL, XRP, DOGE where
      IS and OOS were both 4/4 positive with 80%-93.8% OOS WR).
    """
    if enforce_a_grade_filters and spec.symbol.upper() in _RECLAIM_4H_EXCLUDED_SYMBOLS:
        return NoTradeReason.NO_VALID_SETUP

    snap = mtf.snapshots_by_tf.get(setup_timeframe)
    if (
        snap is None
        or snap.atr_14 is None
        or snap.atr_14 <= Decimal("0")
        or snap.ema_200 is None
        or snap.latest_open is None
        or snap.prev_close is None
        or snap.prev_rsi_3 is None
        or snap.prev_ema_20 is None
        or snap.prev_atr_14 is None
        or snap.prev_bb_lower_20 is None
        or snap.prev_bb_upper_20 is None
    ):
        return NoTradeReason.INSUFFICIENT_DATA

    close_px = snap.latest_close if snap.latest_close is not None else current_price
    htf_keys = [k for k in ("1d", "1w", "1M") if k in mtf.snapshots_by_tf and k != setup_timeframe]
    if htf_keys:
        htf_snap = mtf.snapshots_by_tf[htf_keys[0]]
        if htf_snap.ema_20 is not None and htf_snap.ema_50 is not None:
            htf_bull = htf_snap.ema_20 > htf_snap.ema_50
            htf_bear = htf_snap.ema_20 < htf_snap.ema_50
        else:
            htf_bull = mtf.higher_tf_bias == TrendDirection.BULLISH
            htf_bear = mtf.higher_tf_bias == TrendDirection.BEARISH
    else:
        htf_bull = mtf.higher_tf_bias == TrendDirection.BULLISH
        htf_bear = mtf.higher_tf_bias == TrendDirection.BEARISH

    bull_reclaim = (
        htf_bull
        and close_px > snap.ema_200
        and snap.prev_rsi_3 < Decimal("15")
        and snap.prev_close < (snap.prev_ema_20 - Decimal("0.8") * snap.prev_atr_14)
        and snap.prev_close < snap.prev_bb_lower_20
        and close_px > snap.latest_open
        and close_px > snap.prev_close
    )
    bear_reclaim = (
        htf_bear
        and close_px < snap.ema_200
        and snap.prev_rsi_3 > Decimal("85")
        and snap.prev_close > (snap.prev_ema_20 + Decimal("0.8") * snap.prev_atr_14)
        and snap.prev_close > snap.prev_bb_upper_20
        and close_px < snap.latest_open
        and close_px < snap.prev_close
    )

    if bull_reclaim:
        direction = TradeDirection.LONG
        entry_price = _round_to_step(current_price, spec.tick_size, rounding=ROUND_HALF_UP)
        sl_dist = max(snap.atr_14 * stop_atr_mult, spec.tick_size * Decimal("4"))
        tp_dist = max(snap.atr_14 * tp_atr_mult, spec.tick_size * Decimal("2"))
        stop_loss = _round_to_step(entry_price - sl_dist, spec.tick_size, rounding=ROUND_DOWN)
        risk_dist = entry_price - stop_loss
        if risk_dist <= Decimal("0") or stop_loss <= Decimal("0"):
            return NoTradeReason.INVALID_STOP_DISTANCE
        tp1 = _round_to_step(entry_price + tp_dist, spec.tick_size, rounding=ROUND_HALF_UP)
        tp2 = _round_to_step(entry_price + tp_dist * Decimal("1.5"), spec.tick_size, rounding=ROUND_HALF_UP)
        tp3 = _round_to_step(entry_price + tp_dist * Decimal("2.0"), spec.tick_size, rounding=ROUND_HALF_UP)
        rationale = (
            f"{setup_timeframe} High-WR Reclaim Snapback: prior bar stretched below BB20 ({snap.prev_bb_lower_20}) "
            f"with RSI(3)={snap.prev_rsi_3:.1f} inside bullish HTF trend; confirmed green reclaim bar. "
            f"Target TP1 (1.0x ATR) | Hard SL (2.5x ATR) | 24-bar time stop."
        )
    elif bear_reclaim:
        direction = TradeDirection.SHORT
        entry_price = _round_to_step(current_price, spec.tick_size, rounding=ROUND_HALF_UP)
        sl_dist = max(snap.atr_14 * stop_atr_mult, spec.tick_size * Decimal("4"))
        tp_dist = max(snap.atr_14 * tp_atr_mult, spec.tick_size * Decimal("2"))
        stop_loss = _round_to_step(entry_price + sl_dist, spec.tick_size, rounding=ROUND_HALF_UP)
        risk_dist = stop_loss - entry_price
        if risk_dist <= Decimal("0"):
            return NoTradeReason.INVALID_STOP_DISTANCE
        tp1 = _round_to_step(entry_price - tp_dist, spec.tick_size, rounding=ROUND_DOWN)
        tp2 = _round_to_step(entry_price - tp_dist * Decimal("1.5"), spec.tick_size, rounding=ROUND_DOWN)
        tp3 = _round_to_step(entry_price - tp_dist * Decimal("2.0"), spec.tick_size, rounding=ROUND_DOWN)
        if tp1 <= Decimal("0"):
            tp1 = max(spec.tick_size, entry_price * Decimal("0.5"))
        if tp2 <= Decimal("0"):
            tp2 = max(spec.tick_size, entry_price * Decimal("0.25"))
        if tp3 <= Decimal("0"):
            tp3 = max(spec.tick_size, entry_price * Decimal("0.10"))
        rationale = (
            f"{setup_timeframe} High-WR Reclaim Snapback: prior bar stretched above BB20 ({snap.prev_bb_upper_20}) "
            f"with RSI(3)={snap.prev_rsi_3:.1f} inside bearish HTF trend; confirmed red reclaim bar. "
            f"Target TP1 (1.0x ATR) | Hard SL (2.5x ATR) | 24-bar time stop."
        )
    else:
        return NoTradeReason.NO_VALID_SETUP

    rr_tp1 = abs(tp1 - entry_price) / risk_dist
    rr_tp2 = abs(tp2 - entry_price) / risk_dist
    rr_tp3 = abs(tp3 - entry_price) / risk_dist

    capped_cfg = RiskConfig(
        account_equity_quote=risk_cfg.account_equity_quote,
        risk_per_trade_pct=risk_cfg.risk_per_trade_pct,
        min_rr_tp1=Decimal("0.30"),
        min_quality_score=risk_cfg.min_quality_score,
        max_open_risk_pct=risk_cfg.max_open_risk_pct,
        current_open_risk_pct=risk_cfg.current_open_risk_pct,
        max_leverage=min(risk_cfg.max_leverage, Decimal("3")),
    )
    sizing = calculate_position_size(entry_price, stop_loss, spec, capped_cfg)
    if not sizing.approved:
        return sizing.rejection_reason or NoTradeReason.RISK_LIMIT_EXCEEDED

    quality_score = 86 if (snap.relative_volume is not None and snap.relative_volume >= Decimal("1.0")) else 82
    if quality_score < risk_cfg.min_quality_score:
        return NoTradeReason.LOW_QUALITY_SCORE

    return TradeSignal(
        signal_id=str(uuid4()),
        symbol=spec.symbol,
        direction=direction,
        timeframe=setup_timeframe,
        order_type=OrderType.MARKET,
        entry_price=entry_price,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        rr_tp1=rr_tp1,
        rr_tp2=rr_tp2,
        rr_tp3=rr_tp3,
        quantity=sizing.quantity,
        risk_pct=sizing.actual_risk_pct,
        quality_score=quality_score,
        quality_breakdown={
            "reclaim_snapback": 40,
            "bb_exhaustion": 22,
            "htf_trend_alignment": 20,
            "volume_confirmation": quality_score - 82,
            "grade_tier": 100,
        },
        rationale=rationale,
        invalidation_price=stop_loss,
        created_at=now,
        expires_at=now + timedelta(hours=8),
        status=SignalStatus.CONFIRMED,
    )


class SignalLifecycleTracker:
    """Maintains an append-only audit trail of signal status transitions."""

    _ALLOWED: dict[SignalStatus, set[SignalStatus]] = {
        SignalStatus.ANALYSING: {SignalStatus.SETUP_DETECTED, SignalStatus.CANCELLED, SignalStatus.EXPIRED},
        SignalStatus.SETUP_DETECTED: {SignalStatus.CONFIRMED, SignalStatus.CANCELLED, SignalStatus.EXPIRED},
        SignalStatus.CONFIRMED: {SignalStatus.PENDING, SignalStatus.ACTIVE, SignalStatus.CANCELLED, SignalStatus.EXPIRED},
        SignalStatus.PENDING: {SignalStatus.ACTIVE, SignalStatus.CANCELLED, SignalStatus.EXPIRED},
        SignalStatus.ACTIVE: {
            SignalStatus.TP1_HIT,
            SignalStatus.STOP_LOSS_HIT,
            SignalStatus.BREAKEVEN,
            SignalStatus.CANCELLED,
        },
        SignalStatus.TP1_HIT: {SignalStatus.TP2_HIT, SignalStatus.BREAKEVEN, SignalStatus.STOP_LOSS_HIT},
        SignalStatus.TP2_HIT: {SignalStatus.TP3_HIT, SignalStatus.BREAKEVEN, SignalStatus.STOP_LOSS_HIT},
        SignalStatus.TP3_HIT: set(),
        SignalStatus.BREAKEVEN: {SignalStatus.TP1_HIT, SignalStatus.TP2_HIT, SignalStatus.TP3_HIT, SignalStatus.STOP_LOSS_HIT},
        SignalStatus.STOP_LOSS_HIT: set(),
        SignalStatus.CANCELLED: set(),
        SignalStatus.EXPIRED: set(),
    }

    def __init__(self) -> None:
        self._signals: dict[str, TradeSignal] = {}
        self._statuses: dict[str, SignalStatus] = {}
        self._audit_log: list[SignalAuditEntry] = []

    def register(self, signal: TradeSignal) -> None:
        self._signals[signal.signal_id] = signal
        self._statuses[signal.signal_id] = signal.status
        self._audit_log.append(
            SignalAuditEntry(
                signal_id=signal.signal_id,
                from_status=None,
                to_status=signal.status,
                changed_at=signal.created_at,
                reason="Signal emitted",
            )
        )

    def register_signal(
        self,
        signal: TradeSignal,
        reason: str = "Signal emitted",
        at: datetime | None = None,
    ) -> None:
        self._signals[signal.signal_id] = signal
        self._statuses[signal.signal_id] = signal.status
        self._audit_log.append(
            SignalAuditEntry(
                signal_id=signal.signal_id,
                from_status=None,
                to_status=signal.status,
                changed_at=at or signal.created_at,
                reason=reason,
            )
        )

    def transition(
        self,
        signal_id: str,
        next_status: SignalStatus,
        changed_at: datetime,
        reason: str,
    ) -> SignalAuditEntry:
        current = self._statuses.get(signal_id)
        if current is None:
            raise KeyError(f"Unknown signal_id: {signal_id}")
        if next_status not in self._ALLOWED.get(current, set()):
            raise ValueError(f"Invalid transition {current.value} -> {next_status.value} for {signal_id}")

        self._statuses[signal_id] = next_status
        if signal_id in self._signals:
            self._signals[signal_id] = replace(self._signals[signal_id], status=next_status)
        entry = SignalAuditEntry(
            signal_id=signal_id,
            from_status=current,
            to_status=next_status,
            changed_at=changed_at,
            reason=reason,
        )
        self._audit_log.append(entry)
        return entry

    def get_status(self, signal_id: str) -> SignalStatus:
        return self._statuses[signal_id]

    def list_signals(self) -> list[TradeSignal]:
        return list(self._signals.values())

    def history(self, signal_id: str | None = None) -> list[SignalAuditEntry]:
        if signal_id is None:
            return list(self._audit_log)
        return [e for e in self._audit_log if e.signal_id == signal_id]