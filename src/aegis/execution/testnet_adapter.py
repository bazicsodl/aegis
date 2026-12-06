# src/aegis/execution/testnet_adapter.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Awaitable, Callable

from aegis.execution.models import (
    ExecutionMode,
    ExecutionOrderRequest,
    ExecutionResult,
    ExecutionStatus,
    validate_order_geometry,
)
from aegis.security.kill_switch import KillSwitchController

HttpPostOrderFn = Callable[[str, dict[str, object]], Awaitable[dict[str, object]]]


async def _noop_http_post(url: str, payload: dict[str, object]) -> dict[str, object]:
    return {"simulated": True, "url": url, "payload": payload}


@dataclass(frozen=True)
class TestnetAdapterConfig:
    __test__ = False
    venue: str  # "bybit" | "binance"
    testnet_enabled: bool = True
    dry_run: bool = True
    base_url: str | None = None

    def resolved_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        if self.venue == "bybit":
            return "https://api-testnet.bybit.com"
        if self.venue == "binance":
            return "https://testnet.binancefuture.com"
        raise ValueError(f"Unsupported testnet venue '{self.venue}'.")


class TestnetOrderExecutionAdapter:
    __test__ = False
    """
    Testnet-only execution adapter guarded by:
    1. Explicit testnet_enabled=True check (rejects non-testnet targets).
    2. KillSwitchController check (blocks when global or symbol halt is active).
    3. Dry-run safety lock (default dry_run=True prevents network order dispatch).
    """

    def __init__(
        self,
        config: TestnetAdapterConfig,
        kill_switch: KillSwitchController | None = None,
        http_post_fn: HttpPostOrderFn = _noop_http_post,
    ) -> None:
        self._config = config
        self._kill_switch = kill_switch or KillSwitchController()
        self._http_post_fn = http_post_fn
        self._seen_keys: set[str] = set()

    @property
    def dry_run(self) -> bool:
        return self._config.dry_run

    def build_order_payload(self, req: ExecutionOrderRequest) -> dict[str, object]:
        if self._config.venue == "bybit":
            return {
                "category": "linear",
                "symbol": req.symbol.upper(),
                "side": "Buy" if req.direction.value == "long" else "Sell",
                "orderType": "Market" if req.order_type.value == "market" else "Limit",
                "qty": str(req.quantity),
                "price": str(req.price),
                "stopLoss": str(req.stop_loss),
                "orderLinkId": req.idempotency_key,
            }
        if self._config.venue == "binance":
            return {
                "symbol": req.symbol.upper(),
                "side": "BUY" if req.direction.value == "long" else "SELL",
                "type": "MARKET" if req.order_type.value == "market" else "LIMIT",
                "quantity": str(req.quantity),
                "price": str(req.price),
                "newClientOrderId": req.idempotency_key,
            }
        raise ValueError(f"Unsupported testnet venue '{self._config.venue}'.")

    async def submit_testnet_order(
        self,
        req: ExecutionOrderRequest,
        now: datetime | None = None,
    ) -> ExecutionResult:
        ts = now or datetime.now(timezone.utc)

        if req.idempotency_key in self._seen_keys:
            return ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=ExecutionMode.LIVE,
                status=ExecutionStatus.DUPLICATE,
                filled_quantity=Decimal("0"),
                fill_price=req.price,
                message="Duplicate order rejected by testnet idempotency guard.",
                executed_at=ts,
            )

        allowed, halt_reason = self._kill_switch.check_allowed(req.symbol)
        if not allowed:
            return ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=ExecutionMode.LIVE,
                status=ExecutionStatus.REJECTED,
                filled_quantity=Decimal("0"),
                fill_price=req.price,
                message=halt_reason or "Blocked by kill-switch.",
                executed_at=ts,
            )

        if not self._config.testnet_enabled:
            return ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=ExecutionMode.LIVE,
                status=ExecutionStatus.REJECTED,
                filled_quantity=Decimal("0"),
                fill_price=req.price,
                message="Testnet lock rejected order: testnet_enabled is False.",
                executed_at=ts,
            )

        geom_err = validate_order_geometry(
            direction=req.direction,
            quantity=req.quantity,
            price=req.price,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
        )
        if geom_err is not None:
            return ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=ExecutionMode.LIVE,
                status=ExecutionStatus.REJECTED,
                filled_quantity=Decimal("0"),
                fill_price=req.price,
                message=geom_err,
                executed_at=ts,
            )

        self._seen_keys.add(req.idempotency_key)
        payload = self.build_order_payload(req)

        if self._config.dry_run:
            return ExecutionResult(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                mode=ExecutionMode.LIVE,
                status=ExecutionStatus.DRY_RUN_LOCKED,
                filled_quantity=Decimal("0"),
                fill_price=req.price,
                message=f"Dry-run safety lock active for {self._config.venue} testnet; payload prepared.",
                executed_at=ts,
            )

        endpoint = (
            f"{self._config.resolved_base_url()}/v5/order/create"
            if self._config.venue == "bybit"
            else f"{self._config.resolved_base_url()}/fapi/v1/order"
        )
        await self._http_post_fn(endpoint, payload)
        return ExecutionResult(
            idempotency_key=req.idempotency_key,
            signal_id=req.signal_id,
            mode=ExecutionMode.LIVE,
            status=ExecutionStatus.FILLED,
            filled_quantity=req.quantity,
            fill_price=req.price,
            message=f"Submitted to {self._config.venue} testnet.",
            executed_at=ts,
        )