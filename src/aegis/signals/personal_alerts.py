# src/aegis/signals/personal_alerts.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Awaitable, Callable

from aegis.market_data.models import InstrumentSpec, Timeframe
from aegis.signals.models import RiskConfig, TradeSignal
from aegis.signals.scanner import MultiTimeframeSignalScanner

AlertSenderFn = Callable[[str, dict[str, object]], Awaitable[None]]
CooldownClaimFn = Callable[[str, int], Awaitable[bool]]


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

        dedup_key = f"{sig.symbol}:{sig.direction.value}:{sig.timeframe}"
        last_ts = self._last_alert_by_key.get(dedup_key)
        if last_ts is not None and (now - last_ts) < timedelta(minutes=self.config.cooldown_minutes):
            return None
        if self.cooldown_claim_fn is not None:
            claimed = await self.cooldown_claim_fn(dedup_key, self.config.cooldown_minutes * 60)
            if not claimed:
                return None

        msg = self.format_signal_card(sig)
        payload: dict[str, object] = {
            "signal_id": sig.signal_id,
            "symbol": sig.symbol,
            "direction": sig.direction.value,
            "timeframe": sig.timeframe,
            "entry_price": str(sig.entry_price),
            "stop_loss": str(sig.stop_loss),
            "tp1": str(sig.tp1),
            "tp2": str(sig.tp2),
            "tp3": str(sig.tp3),
            "quantity": str(sig.quantity),
            "risk_pct": str(sig.risk_pct),
            "quality_score": sig.quality_score,
            "invalidation_price": str(sig.invalidation_price),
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