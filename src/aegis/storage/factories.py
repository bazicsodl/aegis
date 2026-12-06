# src/aegis/storage/factories.py
from __future__ import annotations

import os
from dataclasses import dataclass

import asyncpg
import redis.asyncio as aioredis


@dataclass(frozen=True)
class StorageConfig:
    database_url: str = "postgresql://aegis:aegis@localhost:5432/aegis"
    redis_url: str = "redis://localhost:6379/0"
    pg_min_size: int = 2
    pg_max_size: int = 10
    pg_command_timeout: float = 30.0
    redis_max_connections: int = 20

    @classmethod
    def from_env(cls) -> StorageConfig:
        return cls(
            database_url=os.getenv("AEGIS_DATABASE_URL", cls.database_url),
            redis_url=os.getenv("AEGIS_REDIS_URL", cls.redis_url),
            pg_min_size=int(os.getenv("AEGIS_PG_MIN_SIZE", str(cls.pg_min_size))),
            pg_max_size=int(os.getenv("AEGIS_PG_MAX_SIZE", str(cls.pg_max_size))),
            pg_command_timeout=float(os.getenv("AEGIS_PG_COMMAND_TIMEOUT", str(cls.pg_command_timeout))),
            redis_max_connections=int(os.getenv("AEGIS_REDIS_MAX_CONNECTIONS", str(cls.redis_max_connections))),
        )


async def create_postgres_pool(config: StorageConfig | None = None) -> asyncpg.Pool:
    cfg = config or StorageConfig.from_env()
    return await asyncpg.create_pool(
        dsn=cfg.database_url,
        min_size=cfg.pg_min_size,
        max_size=cfg.pg_max_size,
        command_timeout=cfg.pg_command_timeout,
    )


async def close_postgres_pool(pool: asyncpg.Pool | None) -> None:
    if pool is not None:
        await pool.close()


def create_redis_client(config: StorageConfig | None = None) -> aioredis.Redis:
    cfg = config or StorageConfig.from_env()
    pool = aioredis.ConnectionPool.from_url(
        cfg.redis_url,
        max_connections=cfg.redis_max_connections,
        decode_responses=True,
    )
    return aioredis.Redis(connection_pool=pool)


async def close_redis_client(client: aioredis.Redis | None) -> None:
    if client is not None:
        await client.aclose()