# src/aegis/storage/redis_cache.py
from __future__ import annotations

import json
from typing import Protocol


class RedisClient(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(
        self,
        key: str,
        value: str,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool | None: ...
    async def delete(self, key: str) -> int: ...


class RedisStateCache:
    """
    Shared async Redis cache for latest market snapshots, feed heartbeats,
    and cross-worker idempotency keys.
    """

    def __init__(self, client: RedisClient, key_prefix: str = "aegis") -> None:
        self._client = client
        self._prefix = key_prefix

    def _k(self, suffix: str) -> str:
        return f"{self._prefix}:{suffix}"

    async def claim_idempotency_key(self, idempotency_key: str, ttl_seconds: int = 86400) -> bool:
        """
        Returns True if this worker claimed the key; False if already claimed.
        """
        res = await self._client.set(
            self._k(f"idemp:{idempotency_key}"),
            "1",
            ex=ttl_seconds,
            nx=True,
        )
        return bool(res)

    async def claim_alert_cooldown(self, dedup_key: str, cooldown_seconds: int) -> bool:
        """
        Restart-safe Redis alert cooldown lock. Returns True if alert is allowed
        to dispatch now; False if still within cooldown window across restarts.
        """
        res = await self._client.set(
            self._k(f"alert_cd:{dedup_key}"),
            "1",
            ex=max(1, int(cooldown_seconds)),
            nx=True,
        )
        return bool(res)

    async def set_json(self, suffix: str, payload: dict, ttl_seconds: int = 300) -> None:
        await self._client.set(
            self._k(suffix),
            json.dumps(payload, default=str),
            ex=ttl_seconds,
        )

    async def get_json(self, suffix: str) -> dict | None:
        raw = await self._client.get(self._k(suffix))
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None