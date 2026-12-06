# tests/market_data/test_binance_provider.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from aegis.market_data.models import MarketType, Timeframe
from aegis.market_data.providers.binance import BinanceMarketDataProvider


@pytest.mark.asyncio
async def test_binance_fetch_candles_and_health():
    t0 = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=15)
    t2 = t1 + timedelta(minutes=15)

    # Deliberately out of chronological order to verify sorting
    rows = [
        [
            int(t1.timestamp() * 1000),
            "91200.0",
            "91500.0",
            "91100.0",
            "91400.0",
            "120.5",
            int(t2.timestamp() * 1000),
            "11000000.0",
        ],
        [
            int(t0.timestamp() * 1000),
            "91000.0",
            "91300.0",
            "90900.0",
            "91200.0",
            "95.0",
            int(t1.timestamp() * 1000),
            "8650000.0",
        ],
    ]

    mock_get = AsyncMock(return_value=rows)
    provider = BinanceMarketDataProvider(http_get_json=mock_get, stale_after_seconds=60)

    candles = await provider.fetch_historical_candles(
        symbol="btcusdt",
        timeframe=Timeframe.M15,
        limit=2,
        market_type=MarketType.PERPETUAL,
        now=t2 + timedelta(seconds=10),
    )

    assert len(candles) == 2
    assert candles[0].open_time == t0
    assert candles[1].open_time == t1
    assert candles[1].close == Decimal("91400.0")
    assert candles[1].is_closed is True

    healthy = provider.get_health_status(
        symbol="BTCUSDT",
        timeframe=Timeframe.M15,
        market_type=MarketType.PERPETUAL,
        now=t2 + timedelta(seconds=30),
    )
    assert healthy.is_healthy is True
    assert healthy.is_stale is False

    stale = provider.get_health_status(
        symbol="BTCUSDT",
        timeframe=Timeframe.M15,
        market_type=MarketType.PERPETUAL,
        now=t2 + timedelta(hours=2),
    )
    assert stale.is_healthy is False
    assert stale.is_stale is True


@pytest.mark.asyncio
async def test_binance_spot_defaults_to_public_data_vision_endpoint():
    mock_get = AsyncMock(return_value=[])
    provider = BinanceMarketDataProvider(http_get_json=mock_get)
    await provider.fetch_historical_candles(
        symbol="BTCUSDT",
        timeframe=Timeframe.M15,
        limit=5,
        market_type=MarketType.SPOT,
    )
    called_url = mock_get.await_args.args[0]
    assert called_url == "https://data-api.binance.vision/api/v3/klines"