# src/aegis/distribution/service.py
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Awaitable, Callable

import aiohttp

from aegis.distribution.models import (
    DeliveryChannel,
    SubscriberProfile,
    SubscriberSignalDelivery,
)
from aegis.market_data.models import InstrumentSpec
from aegis.signals.models import TradeSignal

HttpPostFn = Callable[[str, dict], Awaitable[tuple[int, str]]]


async def _default_http_post(url: str, payload: dict) -> tuple[int, str]:
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            text = await resp.text()
            return resp.status, text


def compute_subscriber_quantity(
    signal: TradeSignal,
    subscriber: SubscriberProfile,
    spec: InstrumentSpec,
) -> tuple[Decimal, Decimal]:
    """
    Computes isolated position quantity and quote risk for a single subscriber.
    """
    stop_dist = abs(signal.entry_price - signal.stop_loss)
    if stop_dist <= Decimal("0") or subscriber.account_equity_quote <= Decimal("0"):
        return Decimal("0"), Decimal("0")

    risk_budget = subscriber.account_equity_quote * (subscriber.risk_per_trade_pct / Decimal("100"))
    raw_qty = risk_budget / stop_dist
    qty = (raw_qty / spec.qty_step).to_integral_value(rounding=ROUND_DOWN) * spec.qty_step
    if qty < spec.min_qty or (qty * signal.entry_price) < spec.min_notional:
        return Decimal("0"), Decimal("0")

    return qty, qty * stop_dist


def format_signal_message(
    signal: TradeSignal,
    subscriber: SubscriberProfile,
    personal_qty: Decimal,
    personal_risk_quote: Decimal,
) -> str:
    return (
        f"AEGIS SIGNAL [{signal.signal_id[:8]}] | {signal.symbol} {signal.direction.value.upper()} ({signal.timeframe})\n"
        f"Order: {signal.order_type.value.upper()} @ {signal.entry_price} | SL: {signal.stop_loss}\n"
        f"Targets: TP1 {signal.tp1} ({signal.rr_tp1}R) | TP2 {signal.tp2} ({signal.rr_tp2}R) | TP3 {signal.tp3} ({signal.rr_tp3}R)\n"
        f"Quality: {signal.quality_score}/100 | Status: {signal.status.value.upper()}\n"
        f"Your Sizing ({subscriber.risk_per_trade_pct}%): {personal_qty} ({personal_risk_quote:.2f} quote risk)\n"
        f"Why: {signal.rationale}\n"
        f"Invalidation: {signal.invalidation_price}"
    )


class SignalDistributionService:
    def __init__(
        self,
        telegram_bot_token: str | None = None,
        http_post: HttpPostFn = _default_http_post,
    ) -> None:
        self._telegram_bot_token = telegram_bot_token
        self._http_post = http_post
        self._deliveries: list[SubscriberSignalDelivery] = []

    async def distribute_signal(
        self,
        signal: TradeSignal,
        subscribers: list[SubscriberProfile],
        spec: InstrumentSpec,
    ) -> list[SubscriberSignalDelivery]:
        results: list[SubscriberSignalDelivery] = []

        for sub in subscribers:
            qty, risk_quote = compute_subscriber_quantity(signal, sub, spec)
            msg = format_signal_message(signal, sub, qty, risk_quote)

            for ch in sub.channels:
                ok = False
                detail = ""
                try:
                    if ch == DeliveryChannel.TELEGRAM:
                        if not self._telegram_bot_token or not sub.telegram_chat_id:
                            detail = "Telegram token or chat_id not configured"
                        else:
                            url = f"https://api.telegram.org/bot{self._telegram_bot_token}/sendMessage"
                            code, _ = await self._http_post(url, {"chat_id": sub.telegram_chat_id, "text": msg})
                            ok = 200 <= code < 300
                            detail = f"HTTP {code}"
                    elif ch == DeliveryChannel.DISCORD:
                        if not sub.discord_webhook_url:
                            detail = "Discord webhook_url not configured"
                        else:
                            code, _ = await self._http_post(sub.discord_webhook_url, {"content": msg})
                            ok = 200 <= code < 300
                            detail = f"HTTP {code}"
                    elif ch == DeliveryChannel.WEBHOOK:
                        if not sub.webhook_url:
                            detail = "Webhook URL not configured"
                        else:
                            payload = {
                                "signal_id": signal.signal_id,
                                "symbol": signal.symbol,
                                "direction": signal.direction.value,
                                "entry_price": str(signal.entry_price),
                                "stop_loss": str(signal.stop_loss),
                                "tp1": str(signal.tp1),
                                "tp2": str(signal.tp2),
                                "tp3": str(signal.tp3),
                                "personal_quantity": str(qty),
                                "personal_risk_quote": str(risk_quote),
                            }
                            code, _ = await self._http_post(sub.webhook_url, payload)
                            ok = 200 <= code < 300
                            detail = f"HTTP {code}"
                except Exception as exc:
                    ok = False
                    detail = str(exc)

                record = SubscriberSignalDelivery(
                    subscriber_id=sub.subscriber_id,
                    signal_id=signal.signal_id,
                    channel=ch,
                    personal_quantity=qty,
                    personal_risk_quote=risk_quote,
                    formatted_message=msg,
                    delivered=ok,
                    detail=detail,
                )
                self._deliveries.append(record)
                results.append(record)

        return results

    def delivery_log(self) -> list[SubscriberSignalDelivery]:
        return list(self._deliveries)