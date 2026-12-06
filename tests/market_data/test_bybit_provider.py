# tests/market_data/test_bybit_provider.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from aegis.market_data.models import MarketType, Timeframe
from aegis.market_data.providers.bybit import BybitMarketDataProvider


@pytest.mark.asyncio
async def test_bybit_fetch_historical_candles_normalizes_and_sorts():
    provider = BybitMarketDataProvider()
    t0 = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=15)

    # Bybit returns descending timestamps by default
    mock_result = {
        "list": [
            [str(int(t1.timestamp() * 1000)), "88000", "88400", "87900", "88300", "210.5", "18500000"],
            [str(int(t0.timestamp() * 1000)), "87500", "88100", "87400", "88000", "150.0", "13150000"],
        ]
    }

    with patch.object(provider, "_get_json", new=AsyncMock(return_value=mock_result)):
        candles = await provider.fetch_historical_candles(
            symbol="BTCUSDT",
            timeframe=Timeframe.M15,
            start_time=t0,
            end_time=t1,
            market_type=MarketType.PERPETUAL,
        )

    assert len(candles) == 2
    assert candles[0].open_time == t0
    assert candles[0].close == Decimal("88000")
    assert candles[1].open_time == t1
    assert candles[1].close == Decimal("88300")


def test_bybit_health_status_marks_missing_feed_stale():
    provider = BybitMarketDataProvider(max_stale_seconds=15.0)
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    status = provider.health_status("BTCUSDT", now)
    assert status.is_stale is True
    assert status.is_connected is False