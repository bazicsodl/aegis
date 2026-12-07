# tests/signals/test_personal_alerts_and_guardrails.py
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

from aiohttp import web
from httpx import ASGITransport, AsyncClient
import pytest

from aegis.api.app import RuntimeDependencies, create_app
from aegis.execution.models import ExecutionOrderRequest, ExecutionStatus
from aegis.execution.testnet_adapter import TestnetAdapterConfig, TestnetOrderExecutionAdapter
from aegis.market_data.models import Candle, Timeframe
from aegis.market_data.store import MarketDataStore
from aegis.security.kill_switch import KillSwitchController
from aegis.signals.models import OrderType, SignalStatus, TradeDirection, TradeSignal
from aegis.signals.personal_alerts import PersonalAlertConfig, PersonalSignalNotifier
from aegis.signals.scanner import MultiTimeframeSignalScanner


def _make_signal(
    signal_id: str,
    symbol: str = "BTCUSDT",
    quality_score: int = 85,
    rr_tp1: Decimal = Decimal("2.0"),
    now: datetime | None = None,
) -> TradeSignal:
    ts = now or datetime(2026, 12, 6, 5, 0, tzinfo=timezone.utc)
    return TradeSignal(
        signal_id=signal_id,
        symbol=symbol,
        direction=TradeDirection.LONG,
        timeframe="15m",
        order_type=OrderType.LIMIT,
        entry_price=Decimal("44000"),
        stop_loss=Decimal("43500"),
        tp1=Decimal("45000"),
        tp2=Decimal("45500"),
        tp3=Decimal("46000"),
        rr_tp1=rr_tp1,
        rr_tp2=Decimal("3.0"),
        rr_tp3=Decimal("4.0"),
        quantity=Decimal("0.1"),
        risk_pct=Decimal("1.0"),
        quality_score=quality_score,
        quality_breakdown={"mtf": quality_score},
        rationale="Sweep reversal test",
        invalidation_price=Decimal("43500"),
        created_at=ts,
        expires_at=ts + timedelta(hours=1),
        status=SignalStatus.CONFIRMED,
    )


@pytest.mark.asyncio
async def test_personal_notifier_guardrails_score_rr_cooldown_and_daily_cap():
    sent: list[tuple[str, dict[str, object]]] = []

    async def fake_send(msg: str, payload: dict[str, object]) -> None:
        sent.append((msg, payload))

    notifier = PersonalSignalNotifier(
        scanner=MultiTimeframeSignalScanner(MarketDataStore()),
        send_alert=fake_send,
        config=PersonalAlertConfig(
            min_quality_score=75,
            min_rr_tp1=Decimal("1.5"),
            cooldown_minutes=60,
            max_daily_alerts=2,
        ),
    )
    t0 = datetime(2026, 12, 6, 5, 0, tzinfo=timezone.utc)

    # Below quality threshold -> suppressed
    assert await notifier.notify_signal(_make_signal("s-low-q", quality_score=60, now=t0), now=t0) is None
    # Below RR threshold -> suppressed
    assert await notifier.notify_signal(_make_signal("s-low-rr", rr_tp1=Decimal("1.2"), now=t0), now=t0) is None
    assert len(sent) == 0

    # Valid signal -> dispatched
    d1 = await notifier.notify_signal(_make_signal("s-ok-1", symbol="BTCUSDT", now=t0), now=t0)
    assert d1 is not None
    assert len(sent) == 1

    # Same symbol within cooldown -> suppressed
    assert await notifier.notify_signal(
        _make_signal("s-cool", symbol="BTCUSDT", now=t0 + timedelta(minutes=30)),
        now=t0 + timedelta(minutes=30),
    ) is None
    assert len(sent) == 1

    # Different symbol -> dispatched (reaches daily cap of 2)
    d2 = await notifier.notify_signal(
        _make_signal("s-ok-2", symbol="SOLUSDT", now=t0 + timedelta(minutes=31)),
        now=t0 + timedelta(minutes=31),
    )
    assert d2 is not None
    assert len(sent) == 2

    # Third alert same day -> blocked by daily cap
    assert await notifier.notify_signal(
        _make_signal("s-cap", symbol="ETHUSDT", now=t0 + timedelta(minutes=90)),
        now=t0 + timedelta(minutes=90),
    ) is None
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_e2e_webhook_and_discord_alert_delivery(monkeypatch: pytest.MonkeyPatch):
    received_discord: list[dict] = []
    received_webhook: list[dict] = []

    async def handle_discord(request: web.Request) -> web.Response:
        received_discord.append(await request.json())
        return web.json_response({"ok": True})

    async def handle_webhook(request: web.Request) -> web.Response:
        received_webhook.append(await request.json())
        return web.json_response({"ok": True})

    web_app = web.Application()
    web_app.router.add_post("/discord", handle_discord)
    web_app.router.add_post("/hook", handle_webhook)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        monkeypatch.setenv("AEGIS_DISCORD_WEBHOOK_URL", f"http://127.0.0.1:{port}/discord")
        monkeypatch.setenv("AEGIS_ALERT_WEBHOOK_URL", f"http://127.0.0.1:{port}/hook")
        monkeypatch.delenv("AEGIS_TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("AEGIS_TELEGRAM_CHAT_ID", raising=False)

        api_app = create_app(RuntimeDependencies())
        async with AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test") as client:
            resp = await client.post("/alerts/test?symbol=SOLUSDT")
            assert resp.status_code == 200
            body = resp.json()
            assert body["dispatched"] is True
            assert body["channels"]["discord_configured"] is True
            assert body["channels"]["webhook_configured"] is True

            hist = await client.get("/alerts/history")
            assert hist.status_code == 200
            assert hist.json()["count"] == 1
            assert hist.json()["alerts"][0]["symbol"] == "SOLUSDT"

        assert len(received_discord) == 1
        assert "AEGIS SIGNAL | SOLUSDT" in received_discord[0]["content"]
        assert len(received_webhook) == 1
        assert received_webhook[0]["symbol"] == "SOLUSDT"
        assert received_webhook[0]["is_test"] is True
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_kill_switch_symbol_scope_and_stale_data_halt():
    now = datetime.now(timezone.utc)
    store = MarketDataStore()
    stale_open = now - timedelta(hours=3)
    fresh_open = now - timedelta(minutes=15)

    store.upsert_candles(
        "binance",
        "BTCUSDT",
        Timeframe.M15,
        [
            Candle(
                provider="binance",
                symbol="BTCUSDT",
                timeframe=Timeframe.M15,
                open_time=fresh_open,
                close_time=now - timedelta(seconds=10),
                open=Decimal("44000"),
                high=Decimal("44200"),
                low=Decimal("43900"),
                close=Decimal("44100"),
                volume=Decimal("100"),
                is_closed=True,
            )
        ],
    )
    store.upsert_candles(
        "binance",
        "SOLUSDT",
        Timeframe.M15,
        [
            Candle(
                provider="binance",
                symbol="SOLUSDT",
                timeframe=Timeframe.M15,
                open_time=stale_open,
                close_time=stale_open + timedelta(minutes=15),
                open=Decimal("59"),
                high=Decimal("60"),
                low=Decimal("58"),
                close=Decimal("59.5"),
                volume=Decimal("1000"),
                is_closed=True,
            )
        ],
    )

    deps = RuntimeDependencies(store=store, kill_switch=KillSwitchController())
    app = create_app(deps)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Health check flags SOLUSDT stale and BTCUSDT fresh
        h_sol = await client.get("/market-data/health?symbol=SOLUSDT&max_age_seconds=1800")
        assert h_sol.status_code == 200
        assert h_sol.json()["any_stale"] is True

        h_btc = await client.get("/market-data/health?symbol=BTCUSDT&max_age_seconds=1800")
        assert h_btc.status_code == 200
        assert h_btc.json()["any_stale"] is False

        # Stale data blocks SOLUSDT execution with HTTP 423 when max_candle_age_seconds is set
        stale_ord = await client.post(
            "/execution/paper-order",
            json={
                "idempotency_key": "stale-sol-1",
                "signal_id": "sig-sol",
                "symbol": "SOLUSDT",
                "direction": "long",
                "order_type": "market",
                "quantity": "1.0",
                "price": "59.5",
                "stop_loss": "58.0",
                "take_profit": "62.5",
                "max_candle_age_seconds": 1800,
            },
        )
        assert stale_ord.status_code == 423
        assert "stale" in stale_ord.json()["detail"].lower()

        # Per-symbol kill switch halts BTCUSDT but allows fresh order after release
        await client.post(
            "/security/kill-switch/engage",
            json={"symbol": "BTCUSDT", "reason": "Manual symbol halt", "actor": "operator"},
        )
        btc_halted = await client.post(
            "/execution/paper-order",
            json={
                "idempotency_key": "ks-btc-1",
                "signal_id": "sig-btc",
                "symbol": "BTCUSDT",
                "direction": "long",
                "order_type": "market",
                "quantity": "0.1",
                "price": "44100",
                "stop_loss": "43500",
                "take_profit": "45300",
                "max_candle_age_seconds": 1800,
            },
        )
        assert btc_halted.status_code == 423

        await client.post(
            "/security/kill-switch/release",
            json={"symbol": "BTCUSDT", "reason": "Resumed", "actor": "operator"},
        )
        btc_ok = await client.post(
            "/execution/paper-order",
            json={
                "idempotency_key": "ks-btc-2",
                "signal_id": "sig-btc",
                "symbol": "BTCUSDT",
                "direction": "long",
                "order_type": "market",
                "quantity": "0.1",
                "price": "44100",
                "stop_loss": "43500",
                "take_profit": "45300",
                "max_candle_age_seconds": 1800,
            },
        )
        assert btc_ok.status_code == 200
        assert btc_ok.json()["status"] == "filled"


@pytest.mark.asyncio
async def test_testnet_adapter_rejects_invalid_sl_tp_geometry():
    now = datetime(2026, 12, 6, 5, 0, tzinfo=timezone.utc)
    mock_post = AsyncMock(return_value={"ok": True})
    adapter = TestnetOrderExecutionAdapter(
        config=TestnetAdapterConfig(venue="binance", testnet_enabled=True, dry_run=False),
        http_post_fn=mock_post,
    )
    bad_req = ExecutionOrderRequest(
        idempotency_key="tn-bad-sl-1",
        signal_id="sig-bad",
        symbol="SOLUSDT",
        direction=TradeDirection.LONG,
        order_type=OrderType.MARKET,
        quantity=Decimal("1.0"),
        price=Decimal("59.0"),
        stop_loss=Decimal("43500.0"),
        take_profit=Decimal("44800.0"),
        submitted_at=now,
    )
    res = await adapter.submit_testnet_order(bad_req, now=now)
    assert res.status == ExecutionStatus.REJECTED
    assert "stop_loss" in res.message
    mock_post.assert_not_awaited()


@pytest.mark.asyncio
async def test_redis_restart_safe_alert_cooldown():
    from aegis.storage.redis_cache import RedisStateCache

    class _FakeRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}

        async def get(self, key: str) -> str | None:
            return self.kv.get(key)

        async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
            if nx and key in self.kv:
                return False
            self.kv[key] = value
            return True

        async def delete(self, key: str) -> int:
            return 1 if self.kv.pop(key, None) is not None else 0

    shared_redis = RedisStateCache(_FakeRedis())
    sent: list[str] = []

    async def fake_send(msg: str, payload: dict[str, object]) -> None:
        sent.append(msg)

    t0 = datetime(2026, 12, 6, 5, 0, tzinfo=timezone.utc)
    # First instance dispatches alert and sets Redis cooldown lock
    n1 = PersonalSignalNotifier(
        scanner=MultiTimeframeSignalScanner(MarketDataStore()),
        send_alert=fake_send,
        cooldown_claim_fn=shared_redis.claim_alert_cooldown,
    )
    assert await n1.notify_signal(_make_signal("s-1", now=t0), now=t0) is not None
    assert len(sent) == 1

    # Simulated container restart: fresh PersonalSignalNotifier instance, same Redis
    n2 = PersonalSignalNotifier(
        scanner=MultiTimeframeSignalScanner(MarketDataStore()),
        send_alert=fake_send,
        cooldown_claim_fn=shared_redis.claim_alert_cooldown,
    )
    assert await n2.notify_signal(_make_signal("s-2", now=t0 + timedelta(minutes=5)), now=t0 + timedelta(minutes=5)) is None
    assert len(sent) == 1


def test_telegram_html_card_and_inline_chart_buttons():
    from aegis.signals.personal_alerts import build_telegram_inline_keyboard, format_telegram_html_card

    card = format_telegram_html_card(
        {
            "symbol": "SOLUSDT",
            "direction": "long",
            "timeframe": "4h",
            "strategy": "⚡ RECLAIM SNAPBACK (HIGH-WR)",
            "entry_price": "59.19",
            "stop_loss": "55.60",
            "tp1": "60.63",
            "tp2": "61.35",
            "tp3": "62.07",
            "rr_tp1": "0.40",
            "quantity": "2.78",
            "risk_pct": "1.00",
            "quality_score": 86,
            "rationale": "Prior bar < BB20 with RSI(3) < 15 & confirmed reclaim.",
        }
    )
    assert "<b>AEGIS SIGNAL</b>" in card
    assert "🟢 LONG" in card
    assert "<code>59.190</code>" in card
    assert "&lt; BB20" in card  # Properly HTML-escaped!
    assert "<blockquote>" in card

    kb = build_telegram_inline_keyboard("SOLUSDT", "4h")
    assert kb is not None
    rows = kb["inline_keyboard"]
    assert len(rows) == 2
    assert "https://www.tradingview.com/chart/?symbol=BINANCE:SOLUSDT&interval=240" == rows[0][0]["url"]
    assert "https://www.binance.com/en/trade/SOL_USDT" == rows[0][1]["url"]
    assert "https://www.bybit.com/trade/usdt/SOLUSDT" == rows[1][0]["url"]


def test_telegram_4h_radar_card_formatting():
    from aegis.signals.personal_alerts import format_telegram_radar_card

    html_card = format_telegram_radar_card(
        as_of_label="2026-12-06 08:00 UTC",
        entries=[
            {"symbol": "BTCUSDT", "bias": "bearish", "close": "44012.56", "adx": "56", "rsi3": "58", "trigger": "SHORT BO < 40,832.87"},
            {"symbol": "SOLUSDT", "bias": "bullish", "close": "59.29", "adx": "49", "rsi3": "72", "trigger": "LONG BO > 72.890"},
        ],
        signals_fired=0,
    )
    assert "<b>AEGIS 4H MARKET RADAR</b>" in html_card
    assert "🔴 <b>BTC</b>" in html_card
    assert "🟢 <b>SOL</b>" in html_card
    assert "&lt; 40,832.87" in html_card
    assert "&gt; 72.890" in html_card


def test_parse_multiple_telegram_chat_ids(monkeypatch: pytest.MonkeyPatch):
    from aegis.signals.personal_alerts import parse_telegram_chat_ids

    monkeypatch.setenv("AEGIS_TELEGRAM_CHAT_ID", "111111, -1002222222, 111111")
    monkeypatch.setenv("AEGIS_TELEGRAM_CHAT_IDS", "333333; -1002222222")
    assert parse_telegram_chat_ids() == ["111111", "-1002222222", "333333"]
