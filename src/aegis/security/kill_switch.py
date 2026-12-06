# src/aegis/security/kill_switch.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class KillSwitchEvent:
    action: str  # "engage" | "release"
    scope: str   # "global" or symbol e.g. "BTCUSDT"
    reason: str
    actor: str
    occurred_at: datetime


@dataclass
class KillSwitchController:
    """
    Emergency kill-switch governing global trading and symbol-specific halts.
    """

    global_halted: bool = False
    global_reason: str | None = None
    halted_symbols: dict[str, str] = field(default_factory=dict)
    events: list[KillSwitchEvent] = field(default_factory=list)

    def engage_global(self, reason: str, actor: str = "system", now: datetime | None = None) -> None:
        ts = now or datetime.now(timezone.utc)
        self.global_halted = True
        self.global_reason = reason
        self.events.append(KillSwitchEvent("engage", "global", reason, actor, ts))

    def release_global(self, reason: str = "Manual release", actor: str = "system", now: datetime | None = None) -> None:
        ts = now or datetime.now(timezone.utc)
        self.global_halted = False
        self.global_reason = None
        self.events.append(KillSwitchEvent("release", "global", reason, actor, ts))

    def engage_symbol(self, symbol: str, reason: str, actor: str = "system", now: datetime | None = None) -> None:
        ts = now or datetime.now(timezone.utc)
        sym = symbol.upper()
        self.halted_symbols[sym] = reason
        self.events.append(KillSwitchEvent("engage", sym, reason, actor, ts))

    def release_symbol(self, symbol: str, reason: str = "Manual release", actor: str = "system", now: datetime | None = None) -> None:
        ts = now or datetime.now(timezone.utc)
        sym = symbol.upper()
        self.halted_symbols.pop(sym, None)
        self.events.append(KillSwitchEvent("release", sym, reason, actor, ts))

    def check_allowed(self, symbol: str | None = None) -> tuple[bool, str | None]:
        if self.global_halted:
            return False, f"Global kill-switch active: {self.global_reason or 'halted'}"
        if symbol is not None:
            sym = symbol.upper()
            if sym in self.halted_symbols:
                return False, f"Kill-switch active for {sym}: {self.halted_symbols[sym]}"
        return True, None

    def snapshot(self) -> dict[str, object]:
        return {
            "global_halted": self.global_halted,
            "global_reason": self.global_reason,
            "halted_symbols": dict(self.halted_symbols),
            "event_count": len(self.events),
        }