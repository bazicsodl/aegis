# src/aegis/market_data/validator.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

from aegis.market_data.models import Candle, Timeframe


@dataclass(frozen=True)
class CandleValidationResult:
    valid_candles: list[Candle]
    duplicates_dropped: int
    missing_open_times: list[datetime]


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_utc(dt: datetime) -> datetime:
    return to_utc(dt)


def is_data_stale(
    last_seen: datetime | None,
    now: datetime,
    max_age_seconds: float,
) -> bool:
    if last_seen is None:
        return True
    age = (to_utc(now) - to_utc(last_seen)).total_seconds()
    return age > max_age_seconds


class CandleValidator:
    """Normalizes UTC timestamps, drops duplicate candles, and flags timeframe gaps."""

    def __init__(self) -> None:
        self.duplicates_dropped: int = 0
        self.gaps_detected: int = 0

    def normalize_candle(self, candle: Candle) -> Candle:
        open_utc = _normalize_utc(candle.open_time)
        close_utc = _normalize_utc(candle.close_time)
        if open_utc == candle.open_time and close_utc == candle.close_time:
            return candle
        return Candle(
            provider=candle.provider,
            symbol=candle.symbol,
            timeframe=candle.timeframe,
            open_time=open_utc,
            close_time=close_utc,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            quote_volume=candle.quote_volume,
            funding_rate=candle.funding_rate,
            open_interest=candle.open_interest,
            is_closed=candle.is_closed,
        )

    def validate_batch(self, candles: list[Candle]) -> list[Candle]:
        normalized = [self.normalize_candle(c) for c in candles]
        sorted_candles = sorted(normalized, key=lambda c: c.open_time)

        seen_open_times: set[datetime] = set()
        deduped: list[Candle] = []
        for candle in sorted_candles:
            if candle.open_time in seen_open_times:
                self.duplicates_dropped += 1
                continue
            seen_open_times.add(candle.open_time)
            deduped.append(candle)

        for prev, curr in zip(deduped, deduped[1:]):
            expected_step = curr.timeframe.seconds
            actual_delta = (curr.open_time - prev.open_time).total_seconds()
            if actual_delta > expected_step:
                self.gaps_detected += 1

        return deduped

    def validate_candles(
        self,
        candles: Iterable[Candle],
        timeframe: Timeframe | None = None,
        now: datetime | None = None,
    ) -> CandleValidationResult:
        candle_list = list(candles)
        inferred_tf = timeframe or (candle_list[0].timeframe if candle_list else Timeframe.M15)
        result = validate_and_normalize_candles(candle_list, inferred_tf)
        self.duplicates_dropped += result.duplicates_dropped
        self.gaps_detected += len(result.missing_open_times)
        return result


def validate_and_normalize_candles(
    raw_candles: Iterable[Candle],
    timeframe: Timeframe,
    expected_start: datetime | None = None,
    expected_end: datetime | None = None,
) -> CandleValidationResult:
    """
    Sorts candles chronologically, normalizes timestamps to UTC,
    drops duplicate open_time entries, and detects missing candle intervals.
    Does not fabricate missing candles.
    """
    by_open_time: dict[datetime, Candle] = {}
    duplicates_dropped = 0

    for candle in raw_candles:
        norm_open = to_utc(candle.open_time)
        norm_close = to_utc(candle.close_time)
        normalized = Candle(
            provider=candle.provider,
            symbol=candle.symbol,
            timeframe=candle.timeframe,
            open_time=norm_open,
            close_time=norm_close,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            quote_volume=candle.quote_volume,
            funding_rate=candle.funding_rate,
            open_interest=candle.open_interest,
            is_closed=candle.is_closed,
        )
        if norm_open in by_open_time:
            duplicates_dropped += 1
            if not by_open_time[norm_open].is_closed and normalized.is_closed:
                by_open_time[norm_open] = normalized
        else:
            by_open_time[norm_open] = normalized

    sorted_candles = [by_open_time[ts] for ts in sorted(by_open_time.keys())]

    missing_open_times: list[datetime] = []
    step = timedelta(seconds=timeframe.seconds)

    if sorted_candles:
        start_ts = to_utc(expected_start) if expected_start else sorted_candles[0].open_time
        end_ts = to_utc(expected_end) if expected_end else sorted_candles[-1].open_time
        present_set = set(by_open_time.keys())

        cursor = start_ts
        while cursor <= end_ts:
            if cursor not in present_set:
                missing_open_times.append(cursor)
            cursor += step

    return CandleValidationResult(
        valid_candles=sorted_candles,
        duplicates_dropped=duplicates_dropped,
        missing_open_times=missing_open_times,
    )