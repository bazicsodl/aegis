# src/aegis/market_data/store.py
from __future__ import annotations

from datetime import datetime
from typing import Iterable

from aegis.market_data.models import Candle, InstrumentSpec, MarketType, Ticker, Timeframe
from aegis.market_data.validator import to_utc, validate_and_normalize_candles


class MarketDataStore:
    """
    In-memory/cache store with deterministic upsert semantics.
    Designed to be backed by PostgreSQL/TimescaleDB + Redis in production.
    """

    def __init__(self) -> None:
        self._instruments: dict[tuple[str, str, MarketType], InstrumentSpec] = {}
        self._candles: dict[tuple[str, str, Timeframe], dict[datetime, Candle]] = {}
        self._tickers: dict[tuple[str, str], Ticker] = {}

    def upsert_instrument(self, spec: InstrumentSpec) -> None:
        key = (spec.provider, spec.symbol.upper(), spec.market_type)
        self._instruments[key] = spec

    def get_instrument(
        self,
        provider: str,
        symbol: str,
        market_type: MarketType = MarketType.PERPETUAL,
    ) -> InstrumentSpec | None:
        return self._instruments.get((provider, symbol.upper(), market_type))

    def upsert_candles(self, provider: str, symbol: str, timeframe: Timeframe, candles: Iterable[Candle]) -> int:
        sym = symbol.upper()
        key = (provider, sym, timeframe)
        bucket = self._candles.setdefault(key, {})
        validated = validate_and_normalize_candles(candles, timeframe=timeframe)

        for c in validated.valid_candles:
            existing = bucket.get(c.open_time)
            # Never overwrite a closed candle with an unclosed update
            if existing is None or not existing.is_closed or c.is_closed:
                bucket[c.open_time] = c

        return len(validated.valid_candles)

    def get_candles(
        self,
        provider: str,
        symbol: str,
        timeframe: Timeframe,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        closed_only: bool = True,
    ) -> list[Candle]:
        sym = symbol.upper()
        bucket = self._candles.get((provider, sym, timeframe), {})
        start_utc = to_utc(start_time) if start_time else None
        end_utc = to_utc(end_time) if end_time else None

        result: list[Candle] = []
        for ts in sorted(bucket.keys()):
            c = bucket[ts]
            if closed_only and not c.is_closed:
                continue
            if start_utc and c.open_time < start_utc:
                continue
            if end_utc and c.open_time > end_utc:
                continue
            result.append(c)
        return result

    def upsert_ticker(self, ticker: Ticker) -> None:
        key = (ticker.provider, ticker.symbol.upper())
        existing = self._tickers.get(key)
        if existing is None or to_utc(ticker.timestamp) >= to_utc(existing.timestamp):
            self._tickers[key] = ticker

    def get_ticker(self, provider: str, symbol: str) -> Ticker | None:
        return self._tickers.get((provider, symbol.upper()))