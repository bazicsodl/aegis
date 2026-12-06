# tests/signals/test_scanner_and_api.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from aegis.api.app import RuntimeDependencies, create_app
from aegis.market_data.models import Candle, InstrumentSpec, Timeframe
from aegis.market_data.store import MarketDataStore
from aegis.signals.models import RiskConfig
from aegis.signals.scanner import MultiTimeframeSignalScanner


def _sweep_candles(tf: Timeframe, base_price: Decimal) -> list[Candle]:
    start = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    step = timedelta(minutes=15 if tf == Timeframe.M15 else 60)
    out: list[Candle] = []
    for i in range(12):
        t0 = start + step * i
        # Build clear swing low around index 4, higher high trend, then liquidity sweep below swing low on index 10
        if i == 4:
            low = base_price - Decimal("300")
            high = base_price + Decimal("200")
            close = base_price + Decimal("50")
        elif i == 10:
            low = base_price - Decimal("360")  # sweeps prior low
            high = base_price + Decimal("150")
            close = base_price + Decimal("80")  # reclaims above swept level
        else:
            low = base_price - Decimal("120") + Decimal(i * 15)
            high = base_price + Decimal("180") + Decimal(i * 20)
            close = base_price + Decimal("90") + Decimal(i * 18)
        out.append(
            Candle(
                provider="bybit",
                symbol="BTCUSDT",
                timeframe=tf,
                open_time=t0,
                close_time=t0 + step,
                open=close - Decimal("20"),
                high=high,
                low=low,
                close=close,
                volume=Decimal("200"),
                is_closed=True,
            )
        )
    return out


def test_mtf_scanner_evaluates_timeframes():
    store = MarketDataStore()
    store.upsert_candles("bybit", "BTCUSDT", Timeframe.M15, _sweep_candles(Timeframe.M15, Decimal("90000")))
    store.upsert_candles("bybit", "BTCUSDT", Timeframe.H1, _sweep_candles(Timeframe.H1, Decimal("90000")))

    scanner = MultiTimeframeSignalScanner(store=store)
    spec = InstrumentSpec(provider="bybit", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT")
    risk_cfg = RiskConfig(account_equity_quote=Decimal("10000"), risk_per_trade_pct=Decimal("1.0"))
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    res = scanner.scan_symbol(
        symbol="BTCUSDT",
        timeframes=[Timeframe.M15, Timeframe.H1],
        setup_timeframe=Timeframe.M15,
        current_price=Decimal("90200"),
        spec=spec,
        risk_cfg=risk_cfg,
        now=now,
    )
    assert res.evaluated_timeframes == ["15m", "1h"]
    assert res.signal is not None or res.rejection is not None


@pytest.mark.asyncio
async def test_api_signal_scan_and_active_endpoint():
    store = MarketDataStore()
    store.upsert_candles("bybit", "BTCUSDT", Timeframe.M15, _sweep_candles(Timeframe.M15, Decimal("90000")))
    app = create_app(RuntimeDependencies(store=store))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        scan_resp = await client.post(
            "/signals/scan",
            json={
                "symbol": "BTCUSDT",
                "timeframes": ["15m"],
                "setup_timeframe": "15m",
                "current_price": "90200",
                "account_equity_quote": "10000",
                "risk_per_trade_pct": "1.0",
            },
        )
        assert scan_resp.status_code == 200
        assert "generated" in scan_resp.json()

        active_resp = await client.get("/signals/active")
        assert active_resp.status_code == 200
        assert "signals" in active_resp.json()