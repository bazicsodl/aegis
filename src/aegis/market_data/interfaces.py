# src/aegis/market_data/interfaces.py
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import AsyncIterator

from aegis.market_data.models import (
    Candle,
    DataHealthStatus,
    InstrumentSpec,
    MarketType,
    Ticker,
    Timeframe,
)


class MarketDataProvider(ABC):
    """Exchange-agnostic interface for live and historical market data."""

    name: str

    @abstractmethod
    async def get_instrument_spec(
        self,
        symbol: str,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> InstrumentSpec:
        ...

    @abstractmethod
    async def fetch_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start_time: datetime,
        end_time: datetime,
        market_type: MarketType = MarketType.PERPETUAL,
        limit: int = 1000,
    ) -> list[Candle]:
        ...

    @abstractmethod
    async def fetch_ticker(
        self,
        symbol: str,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> Ticker:
        ...

    @abstractmethod
    async def stream_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> AsyncIterator[Candle]:
        ...

    @abstractmethod
    def health_status(self, symbol: str, now: datetime) -> DataHealthStatus:
        ...