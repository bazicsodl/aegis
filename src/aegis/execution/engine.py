# src/aegis/execution/engine.py
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from aegis.execution.models import (
    ExecutionMode,
    ExecutionOrderRequest,
    ExecutionResult,
    ExecutionStatus,
    validate_order_geometry,
)


class GuardedExecutionEngine:
    """
    Executes paper trades immediately and enforces strict safety gates before any live order.
    """

    def __init__(
        self,
        mode: ExecutionMode = ExecutionMode.PAPER,
        live_authorized: bool = False,
        emergency_shutdown: bool = False,
    ) -> None:
        self._mode = mode
        self._live_authorized = live_authorized
        self._emergency_shutdown = emergency_shutdown
        self._seen_keys: dict[str, ExecutionResult] = {}
        self._audit_log: list[ExecutionResult] = []

    def trigger_emergency_shutdown(self, reason: str) -> None:
        self._emergency_shutdown = True

    def authorize_live_trading(self, authorized: bool) -> None:
        self._live_authorized = authorized

    def submit_order(self, req: ExecutionOrderRequest, now: datetime) -> ExecutionResult:
        if req.idempotency_key in self._seen_keys:
            prior = self._seen_keys[req.idempotency_key]
            dup = ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=self._mode,
                status=ExecutionStatus.DUPLICATE_IGNORED,
                filled_quantity=Decimal("0"),
                fill_price=Decimal("0"),
                message=f"Duplicate idempotency key already processed at {prior.executed_at.isoformat()}",
                executed_at=now,
            )
            self._audit_log.append(dup)
            return dup

        if self._emergency_shutdown:
            blocked = ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=self._mode,
                status=ExecutionStatus.SHUTDOWN_BLOCKED,
                filled_quantity=Decimal("0"),
                fill_price=Decimal("0"),
                message="Emergency trading shutdown active",
                executed_at=now,
            )
            self._seen_keys[req.idempotency_key] = blocked
            self._audit_log.append(blocked)
            return blocked

        geom_err = validate_order_geometry(
            direction=req.direction,
            quantity=req.quantity,
            price=req.price,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
        )
        if geom_err is not None:
            rejected = ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=self._mode,
                status=ExecutionStatus.REJECTED,
                filled_quantity=Decimal("0"),
                fill_price=Decimal("0"),
                message=geom_err,
                executed_at=now,
            )
            self._seen_keys[req.idempotency_key] = rejected
            self._audit_log.append(rejected)
            return rejected

        if self._mode == ExecutionMode.LIVE and not self._live_authorized:
            rejected = ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=ExecutionMode.LIVE,
                status=ExecutionStatus.REJECTED,
                filled_quantity=Decimal("0"),
                fill_price=Decimal("0"),
                message="Live execution requires explicit authorization",
                executed_at=now,
            )
            self._seen_keys[req.idempotency_key] = rejected
            self._audit_log.append(rejected)
            return rejected

        # Paper mode simulated fill (live exchange adapter plugs in only after explicit authorization)
        filled = ExecutionResult(
            idempotency_key=req.idempotency_key,
            signal_id=req.signal_id,
            mode=self._mode,
            status=ExecutionStatus.FILLED,
            filled_quantity=req.quantity,
            fill_price=req.price,
            message="Simulated paper fill recorded" if self._mode == ExecutionMode.PAPER else "Live order dispatched",
            executed_at=now,
        )
        self._seen_keys[req.idempotency_key] = filled
        self._audit_log.append(filled)
        return filled

    def history(self) -> list[ExecutionResult]:
        return list(self._audit_log)