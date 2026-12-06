# src/aegis/storage/postgres.py
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from aegis.execution.models import ExecutionMode, ExecutionResult, ExecutionStatus
from aegis.market_data.models import Candle, Timeframe
from aegis.signals.models import SignalStatus, TradeDirection


class AsyncConn(Protocol):
    async def execute(self, query: str, *args: object) -> str: ...
    async def fetch(self, query: str, *args: object) -> list[dict]: ...


class AsyncPool(Protocol):
    def acquire(self): ...


UPSERT_CANDLE_SQL = """
INSERT INTO market_candles (
    provider, symbol, timeframe, open_time, close_time,
    open, high, low, close, volume, quote_volume, is_closed
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
ON CONFLICT (provider, symbol, timeframe, open_time)
DO UPDATE SET
    close_time = EXCLUDED.close_time,
    open = EXCLUDED.open,
    high = EXCLUDED.high,
    low = EXCLUDED.low,
    close = EXCLUDED.close,
    volume = EXCLUDED.volume,
    quote_volume = EXCLUDED.quote_volume,
    is_closed = EXCLUDED.is_closed;
"""

SELECT_CANDLES_SQL = """
SELECT provider, symbol, timeframe, open_time, close_time,
       open, high, low, close, volume, quote_volume, is_closed
FROM (
    SELECT provider, symbol, timeframe, open_time, close_time,
           open, high, low, close, volume, quote_volume, is_closed
    FROM market_candles
    WHERE provider = $1 AND symbol = $2 AND timeframe = $3
    ORDER BY open_time DESC
    LIMIT $4
) AS recent
ORDER BY open_time ASC;
"""

INSERT_EXECUTION_AUDIT_SQL = """
INSERT INTO execution_audit_log (
    idempotency_key, signal_id, mode, status,
    filled_quantity, fill_price, message, executed_at
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
ON CONFLICT (idempotency_key) DO NOTHING;
"""

INSERT_SIGNAL_TRANSITION_SQL = """
INSERT INTO signal_lifecycle_events (
    signal_id, from_status, to_status, reason, occurred_at
)
VALUES ($1, $2, $3, $4, $5);
"""


class PostgresPersistenceStore:
    """
    Async PostgreSQL / TimescaleDB persistence layer for AEGIS market candles,
    signal lifecycle audit events, and idempotent execution records.
    """

    def __init__(self, pool: AsyncPool) -> None:
        self._pool = pool

    async def upsert_candles(self, candles: list[Candle]) -> int:
        if not candles:
            return 0
        rows = [
            (
                c.provider,
                c.symbol.upper(),
                c.timeframe.value,
                c.open_time,
                c.close_time,
                c.open,
                c.high,
                c.low,
                c.close,
                c.volume,
                c.quote_volume,
                c.is_closed,
            )
            for c in candles
        ]
        async with self._pool.acquire() as conn:
            if hasattr(conn, "executemany"):
                await conn.executemany(UPSERT_CANDLE_SQL, rows)
            else:
                for row in rows:
                    await conn.execute(UPSERT_CANDLE_SQL, *row)
        return len(candles)

    async def get_candles(
        self,
        provider: str,
        symbol: str,
        timeframe: Timeframe,
        limit: int = 1000,
    ) -> list[Candle]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                SELECT_CANDLES_SQL,
                provider,
                symbol.upper(),
                timeframe.value,
                limit,
            )
        return [
            Candle(
                provider=str(r["provider"]),
                symbol=str(r["symbol"]),
                timeframe=Timeframe(str(r["timeframe"])),
                open_time=r["open_time"],
                close_time=r["close_time"],
                open=Decimal(str(r["open"])),
                high=Decimal(str(r["high"])),
                low=Decimal(str(r["low"])),
                close=Decimal(str(r["close"])),
                volume=Decimal(str(r["volume"])),
                quote_volume=Decimal(str(r["quote_volume"])) if r.get("quote_volume") is not None else None,
                is_closed=bool(r["is_closed"]),
            )
            for r in rows
        ]

    async def record_execution_result(self, result: ExecutionResult) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                INSERT_EXECUTION_AUDIT_SQL,
                result.idempotency_key,
                result.signal_id,
                ExecutionMode(result.mode).value,
                ExecutionStatus(result.status).value,
                result.filled_quantity,
                result.fill_price,
                result.message,
                result.executed_at,
            )

    async def record_signal_transition(
        self,
        signal_id: str,
        from_status: SignalStatus | None,
        to_status: SignalStatus,
        reason: str,
        occurred_at: datetime,
        direction: TradeDirection | None = None,
    ) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                INSERT_SIGNAL_TRANSITION_SQL,
                signal_id,
                from_status.value if from_status is not None else None,
                to_status.value,
                f"{reason} [dir={direction.value}]" if direction else reason,
                occurred_at,
            )