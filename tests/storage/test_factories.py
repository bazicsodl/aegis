# tests/storage/test_factories.py
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aegis.storage.factories import (
    StorageConfig,
    close_postgres_pool,
    close_redis_client,
    create_postgres_pool,
    create_redis_client,
)


def test_storage_config_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AEGIS_DATABASE_URL", "postgresql://u:p@db:5432/aegis_db")
    monkeypatch.setenv("AEGIS_REDIS_URL", "redis://cache:6379/2")
    monkeypatch.setenv("AEGIS_PG_MAX_SIZE", "16")

    cfg = StorageConfig.from_env()
    assert cfg.database_url == "postgresql://u:p@db:5432/aegis_db"
    assert cfg.redis_url == "redis://cache:6379/2"
    assert cfg.pg_max_size == 16


@pytest.mark.asyncio
async def test_postgres_and_redis_factories_and_cleanup():
    fake_pool = MagicMock()
    fake_pool.close = AsyncMock()

    fake_redis = MagicMock()
    fake_redis.aclose = AsyncMock()

    with (
        patch("aegis.storage.factories.asyncpg.create_pool", new=AsyncMock(return_value=fake_pool)) as mock_pg,
        patch("aegis.storage.factories.aioredis.ConnectionPool.from_url", return_value=MagicMock()) as mock_rpool,
        patch("aegis.storage.factories.aioredis.Redis", return_value=fake_redis),
    ):
        cfg = StorageConfig()
        pool = await create_postgres_pool(cfg)
        client = create_redis_client(cfg)

        assert pool is fake_pool
        assert client is fake_redis
        mock_pg.assert_awaited_once()
        mock_rpool.assert_called_once()

        await close_redis_client(client)
        await close_postgres_pool(pool)
        fake_redis.aclose.assert_awaited_once()
        fake_pool.close.assert_awaited_once()