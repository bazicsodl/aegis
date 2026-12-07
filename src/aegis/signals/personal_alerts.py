# src/aegis/signals/personal_alerts.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
import html
import os
import re
from typing import Awaitable, Callable

from aegis.market_data.models import InstrumentSpec, Timeframe
from aegis.signals.models import RiskConfig, TradeSignal
from aegis.signals.scanner import MultiTimeframeSignalScanner

AlertSenderFn = Callable[[str, dict[str, object]], Awaitable[None]]
CooldownClaimFn = Callable[[str, int], Awaitable[bool]]


_TV_INTERVAL_MAP: dict[str, str] = {
    "1m": "1",
    "5m": "5",
    "15m": "15",
    "1h": "60",
    "4h": "240",
    "1d": "D",
    "1w": "W",
    "1M": "M",
}


def _fmt_card_price(raw: object) -> str:
    if raw is None or raw == "":
        return "—"
    try:
        val = Decimal(str(raw))
    except Exception:
        return str(raw)
    abs_v = abs(val)
    if abs_v >= Decimal("1000"):
        places = 2
    elif abs_v >= Decimal("10"):
        places = 3
    elif abs_v >= Decimal("1"):
        places = 4
    else:
        places = 5
    return f"{val:,.{places}f}"


def _pct_delta(entry_raw: object, target_raw: object) -> str:
    try:
        entry = Decimal(str(entry_raw))
        target = Decimal(str(target_raw))
        if entry <= Decimal("0"):
            return ""
        pct = ((target - entry) / entry) * Decimal("100")
        sign = "+" if pct >= Decimal("0") else ""
        return f" ({sign}{pct:.2f}%)"
    except Exception:
        return ""


def _score_bar(score: int) -> str:
    filled = max(0, min(10, round(score / 10)))
    return "█" * filled + "░" * (10 - filled)


def format_telegram_html_card(payload: dict[str, object], fallback_text: str = "") -> str:
    """
    Renders a rich institutional Telegram HTML signal card with tap-to-copy <code>
    price levels, score progress bar, and structured exit rules.
    """
    symbol = str(payload.get("symbol") or "").upper()
    direction = str(payload.get("direction") or "").lower()
    if not symbol or direction not in ("long", "short"):
        # Non-signal message (e.g., startup heartbeat)
        return f"🛡 <b>AEGIS SYSTEM</b>\n<pre>{html.escape(fallback_text or str(payload.get('text', '')))}</pre>"

    is_long = direction == "long"
    dir_badge = "🟢 LONG" if is_long else "🔴 SHORT"
    tf = str(payload.get("timeframe") or "4h")
    strategy = str(payload.get("strategy") or "MTF SIGNAL")
    grade = str(payload.get("grade") or "A+")
    grade_badge = "🏆 GRADE A+" if grade == "A+" else f"⭐ GRADE {grade}"
    exit_plan = str(payload.get("exit_plan") or "")
    is_test = bool(payload.get("is_test", False))
    test_tag = "  <i>[TEST]</i>" if is_test else ""

    entry_raw = payload.get("entry_price")
    sl_raw = payload.get("stop_loss")
    tp1_raw = payload.get("tp1")
    tp2_raw = payload.get("tp2")
    tp3_raw = payload.get("tp3")
    qty = str(payload.get("quantity") or "—")
    risk_pct = str(payload.get("risk_pct") or "1.0")
    score = int(payload.get("quality_score") or 80)
    rr_tp1 = str(payload.get("rr_tp1") or "")
    rationale = html.escape(str(payload.get("rationale") or ""))

    entry_fmt = _fmt_card_price(entry_raw)
    sl_fmt = _fmt_card_price(sl_raw)
    tp1_fmt = _fmt_card_price(tp1_raw)
    tp2_fmt = _fmt_card_price(tp2_raw)
    tp3_fmt = _fmt_card_price(tp3_raw)

    sl_pct = _pct_delta(entry_raw, sl_raw)
    tp1_pct = _pct_delta(entry_raw, tp1_raw)

    lines = [
        f"🛡 <b>AEGIS SIGNAL</b>  |  <b>{html.escape(symbol)}</b>  •  <b>{html.escape(grade_badge)}</b>{test_tag}",
        f"{dir_badge}  •  <b>{html.escape(tf.upper())}</b>  •  <i>{html.escape(strategy)}</i>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🎯 <b>Entry:</b>  <code>{entry_fmt}</code>",
        f"🛑 <b>Stop Loss:</b>  <code>{sl_fmt}</code>{sl_pct}",
        f"✅ <b>TP1:</b>  <code>{tp1_fmt}</code>{tp1_pct}" + (f"  <i>({rr_tp1}R)</i>" if rr_tp1 else ""),
    ]
    if tp2_raw is not None and "RECLAIM" not in strategy.upper():
        lines.append(f"✅ <b>TP2:</b>  <code>{tp2_fmt}</code>  |  <b>TP3:</b>  <code>{tp3_fmt}</code>")
    lines.extend(
        [
            "━━━━━━━━━━━━━━━━━━━━",
            f"📦 <b>Size:</b> <code>{html.escape(qty)}</code>  •  <b>Risk:</b> <code>{html.escape(risk_pct)}%</code>",
            f"⭐ <b>Score:</b> <code>{_score_bar(score)}</code> <b>{score}/100</b>",
        ]
    )
    if exit_plan:
        lines.append(f"🧭 <b>Exit Plan:</b> {html.escape(exit_plan)}")
    if rationale:
        lines.append(f"<blockquote>💡 {rationale}</blockquote>")
    lines.append("<i>Tap any price to copy • Max 3% total open portfolio risk • Hard SL mandatory</i>")
    return "\n".join(lines)


def format_telegram_radar_card(
    as_of_label: str,
    entries: list[dict[str, object]],
    signals_fired: int = 0,
) -> str:
    """
    Renders a clean 4-Hour Market Radar heartbeat card showing live bias, close,
    ADX, RSI(3), and nearest trigger levels for every monitored symbol.
    """
    status_line = (
        f"🚨 <b>{signals_fired} Signal(s) Dispatched This Bar</b>"
        if signals_fired > 0
        else "✅ <b>All Systems Live • Waiting for A-Grade Setup</b>"
    )
    lines = [
        f"📡 <b>AEGIS 4H MARKET RADAR</b>  •  <code>{html.escape(as_of_label)}</code>",
        status_line,
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for e in entries:
        sym = html.escape(str(e.get("symbol", "")).upper().replace("USDT", ""))
        bias = str(e.get("bias", "range")).lower()
        bias_icon = "🟢" if bias == "bullish" else ("🔴" if bias == "bearish" else "⚪")
        close_fmt = _fmt_card_price(e.get("close"))
        adx = str(e.get("adx", "—"))
        rsi3 = str(e.get("rsi3", "—"))
        trigger = html.escape(str(e.get("trigger", "—")))
        lines.append(
            f"{bias_icon} <b>{sym}</b>  <code>{close_fmt}</code>  |  ADX <code>{html.escape(adx)}</code>  RSI3 <code>{html.escape(rsi3)}</code>\n"
            f"    ↳ <i>{trigger}</i>"
        )
    lines.extend(
        [
            "━━━━━━━━━━━━━━━━━━━━",
            "<i>Next radar at next 4H candle close • Dual-Engine A-Grade Active</i>",
        ]
    )
    return "\n".join(lines)


def parse_telegram_chat_ids(raw: str | None = None) -> list[str]:
    """
    Parses one or more Telegram chat IDs from AEGIS_TELEGRAM_CHAT_ID / AEGIS_TELEGRAM_CHAT_IDS
    (comma-, semicolon-, or whitespace-separated), deduplicating while preserving order.
    Supports personal DMs, group IDs (negative), and channel IDs (-100...).
    """
    if raw is None:
        parts = [
            os.getenv("AEGIS_TELEGRAM_CHAT_ID", ""),
            os.getenv("AEGIS_TELEGRAM_CHAT_IDS", ""),
        ]
        combined = ",".join(p for p in parts if p)
    else:
        combined = raw
    tokens = [tok.strip() for tok in re.split(r"[,;\s]+", combined) if tok.strip()]
    return list(dict.fromkeys(tokens))


def build_telegram_inline_keyboard(symbol: str, timeframe: str = "4h") -> dict[str, object] | None:
    sym = symbol.upper().strip()
    if not sym:
        return None
    tv_interval = _TV_INTERVAL_MAP.get(timeframe, "240")
    base = sym[:-4] if sym.endswith("USDT") and len(sym) > 4 else sym
    quote = "USDT" if sym.endswith("USDT") else ""
    binance_pair = f"{base}_{quote}" if quote else sym

    return {
        "inline_keyboard": [
            [
                {
                    "text": f"📈 TradingView ({timeframe.upper()})",
                    "url": f"https://www.tradingview.com/chart/?symbol=BINANCE:{sym}&interval={tv_interval}",
                },
                {
                    "text": "⚡ Binance Spot",
                    "url": f"https://www.binance.com/en/trade/{binance_pair}",
                },
            ],
            [
                {
                    "text": "📊 Bybit Perp",
                    "url": f"https://www.bybit.com/trade/usdt/{sym}",
                },
                {
                    "text": "🔥 CoinGlass Chart",
                    "url": f"https://www.coinglass.com/tv/Binance_{sym}",
                },
            ],
        ]
    }


@dataclass(frozen=True)
class PersonalAlertConfig:
    min_quality_score: int = 75
    min_rr_tp1: Decimal = Decimal("1.5")
    cooldown_minutes: int = 60
    max_daily_alerts: int = 12


@dataclass
class PersonalAlertDispatch:
    signal: TradeSignal
    formatted_message: str
    dispatched_at: datetime


@dataclass
class PersonalSignalNotifier:
    """
    Filters MTF scanner signals for single-operator live trading, enforces
    per-symbol cooldowns and daily alert caps, and dispatches formatted alerts.
    """

    scanner: MultiTimeframeSignalScanner
    send_alert: AlertSenderFn
    config: PersonalAlertConfig = field(default_factory=PersonalAlertConfig)
    cooldown_claim_fn: CooldownClaimFn | None = None
    _last_alert_by_key: dict[str, datetime] = field(default_factory=dict)
    _dispatched_history: list[PersonalAlertDispatch] = field(default_factory=list)

    def format_signal_card(self, sig: TradeSignal) -> str:
        return (
            f"AEGIS SIGNAL | {sig.symbol} {sig.direction.value.upper()} ({sig.timeframe})\n"
            f"Entry: {sig.entry_price} | SL: {sig.stop_loss}\n"
            f"TP1: {sig.tp1} ({sig.rr_tp1}R) | TP2: {sig.tp2} | TP3: {sig.tp3}\n"
            f"Qty: {sig.quantity} | Risk: {sig.risk_pct}% | Score: {sig.quality_score}\n"
            f"Invalidation: {sig.invalidation_price} | Reason: {sig.rationale}"
        )

    def _day_count(self, now: datetime) -> int:
        return sum(1 for d in self._dispatched_history if d.dispatched_at.date() == now.date())

    async def notify_signal(
        self,
        sig: TradeSignal,
        now: datetime,
    ) -> PersonalAlertDispatch | None:
        if sig.quality_score < self.config.min_quality_score:
            return None
        is_high_wr_mr = "reclaim_snapback" in sig.quality_breakdown
        if not is_high_wr_mr and sig.rr_tp1 < self.config.min_rr_tp1:
            return None
        if self._day_count(now) >= self.config.max_daily_alerts:
            return None

        if "reclaim_snapback" in sig.quality_breakdown:
            strategy_tag = "reclaim"
            strategy_label = "⚡ RECLAIM SNAPBACK (85% OOS WR)"
            exit_plan = "Take 100% at TP1 (1.0× ATR) | Hard SL (2.5× ATR) | Exit if flat after 24 bars (4d)"
        elif "donchian_breakout" in sig.quality_breakdown:
            strategy_tag = "breakout"
            strategy_label = "🚀 TREND BREAKOUT (1:2–1:5+ RUNNER)"
            exit_plan = "Let winners run! Trail 3.5× ATR or exit on 10-bar opposite channel close"
        else:
            strategy_tag = "sweep"
            strategy_label = "🧲 LIQUIDITY SWEEP REVERSAL"
            exit_plan = "Scale 40% TP1 (move SL to BE), 30% TP2, 30% TP3"

        dedup_key = f"{sig.symbol}:{sig.direction.value}:{sig.timeframe}:{strategy_tag}"
        last_ts = self._last_alert_by_key.get(dedup_key)
        if last_ts is not None and (now - last_ts) < timedelta(minutes=self.config.cooldown_minutes):
            return None
        if self.cooldown_claim_fn is not None:
            claimed = await self.cooldown_claim_fn(dedup_key, self.config.cooldown_minutes * 60)
            if not claimed:
                return None

        grade = "A+" if sig.quality_breakdown.get("grade_tier", 100) >= 100 else "A"
        msg = self.format_signal_card(sig)
        payload: dict[str, object] = {
            "signal_id": sig.signal_id,
            "symbol": sig.symbol,
            "direction": sig.direction.value,
            "timeframe": sig.timeframe,
            "strategy": strategy_label,
            "grade": grade,
            "exit_plan": exit_plan,
            "entry_price": str(sig.entry_price),
            "stop_loss": str(sig.stop_loss),
            "tp1": str(sig.tp1),
            "tp2": str(sig.tp2),
            "tp3": str(sig.tp3),
            "rr_tp1": f"{sig.rr_tp1:.2f}",
            "quantity": str(sig.quantity),
            "risk_pct": f"{sig.risk_pct:.2f}",
            "quality_score": sig.quality_score,
            "invalidation_price": str(sig.invalidation_price),
            "rationale": sig.rationale,
            "text": msg,
        }
        await self.send_alert(msg, payload)
        self._last_alert_by_key[dedup_key] = now
        record = PersonalAlertDispatch(signal=sig, formatted_message=msg, dispatched_at=now)
        self._dispatched_history.append(record)
        return record

    async def evaluate_and_notify(
        self,
        symbol: str,
        timeframes: list[Timeframe],
        setup_timeframe: Timeframe,
        current_price: Decimal,
        spec: InstrumentSpec,
        risk_cfg: RiskConfig,
        now: datetime,
        provider: str = "bybit",
    ) -> PersonalAlertDispatch | None:
        scan = self.scanner.scan_symbol(
            symbol=symbol,
            timeframes=timeframes,
            setup_timeframe=setup_timeframe,
            current_price=current_price,
            spec=spec,
            risk_cfg=risk_cfg,
            now=now,
            provider=provider,
        )
        sig = scan.signal
        if sig is None:
            return None
        return await self.notify_signal(sig, now)