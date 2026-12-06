# src/aegis/distribution/models.py
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum


class DeliveryChannel(str, Enum):
    TELEGRAM = "telegram"
    DISCORD = "discord"
    WEBHOOK = "webhook"


@dataclass(frozen=True)
class SubscriberProfile:
    subscriber_id: str
    tier: str
    account_equity_quote: Decimal
    risk_per_trade_pct: Decimal
    channels: list[DeliveryChannel] = field(default_factory=list)
    telegram_chat_id: str | None = None
    discord_webhook_url: str | None = None
    webhook_url: str | None = None
    auto_execute_enabled: bool = False


@dataclass(frozen=True)
class SubscriberSignalDelivery:
    subscriber_id: str
    signal_id: str
    channel: DeliveryChannel
    personal_quantity: Decimal
    personal_risk_quote: Decimal
    formatted_message: str
    delivered: bool
    detail: str