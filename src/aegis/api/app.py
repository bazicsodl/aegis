# src/aegis/api/app.py
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import aiohttp
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from aegis.backtest.engine import run_candle_replay_backtest
from aegis.backtest.models import BacktestConfig
from aegis.execution.engine import GuardedExecutionEngine
from aegis.execution.models import ExecutionMode, ExecutionOrderRequest, validate_order_geometry
from aegis.intelligence.engine import analyze_market_intelligence
from aegis.market_data.models import Candle, InstrumentSpec, MarketType, Timeframe
from aegis.market_data.providers.binance import BinanceMarketDataProvider
from aegis.market_data.providers.bybit import BybitMarketDataProvider
from aegis.market_data.runner import FeedCycleReport, FeedSubscription, LiveMarketFeedRunner
from aegis.market_data.store import MarketDataStore
from aegis.market_data.validator import is_data_stale
from aegis.security.kill_switch import KillSwitchController
from aegis.signals.engine import SignalLifecycleTracker
from aegis.signals.models import OrderType, RiskConfig, SignalStatus, TradeDirection, TradeSignal
from aegis.signals.personal_alerts import (
    PersonalAlertConfig,
    PersonalSignalNotifier,
    build_telegram_inline_keyboard,
    format_telegram_html_card,
    parse_telegram_chat_ids,
)
from aegis.signals.scanner import MultiTimeframeSignalScanner
from aegis.storage.factories import (
    StorageConfig,
    close_postgres_pool,
    close_redis_client,
    create_postgres_pool,
    create_redis_client,
)
from aegis.storage.postgres import PostgresPersistenceStore
from aegis.storage.redis_cache import RedisStateCache

logger = logging.getLogger(__name__)


def _load_local_dotenv() -> None:
    """
    Loads key=value pairs from the project root .env file without overriding
    already-set environment variables. Skipped automatically under pytest.
    """
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    env_path = Path(__file__).resolve().parents[3] / ".env"
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError as exc:
        logger.warning("Failed to read .env file at %s: %s", env_path, exc)


_load_local_dotenv()


def _parse_feed_timeframes() -> list[Timeframe]:
    raw = os.getenv("AEGIS_FEED_TIMEFRAMES", "15m,1h,4h,1d")
    parsed: list[Timeframe] = []
    for item in raw.split(","):
        tok = item.strip()
        if not tok:
            continue
        try:
            parsed.append(Timeframe(tok))
        except ValueError:
            logger.warning("Ignoring unknown timeframe in AEGIS_FEED_TIMEFRAMES: %s", tok)
    return parsed or [Timeframe.M15, Timeframe.H1, Timeframe.H4]


def _fmt_decimal(value: Decimal | None, places: int = 2) -> str | None:
    if value is None:
        return None
    if value == Decimal("0"):
        return f"{Decimal('0'):.{places}f}"
    return f"{value:.{places}f}"


def _fmt_price(value: Decimal | None) -> str | None:
    if value is None:
        return None
    abs_v = abs(value)
    if abs_v >= Decimal("1000"):
        places = 2
    elif abs_v >= Decimal("10"):
        places = 3
    elif abs_v >= Decimal("1"):
        places = 4
    else:
        places = 5
    return _fmt_decimal(value, places=places)


def _default_provider_name() -> str:
    return os.getenv("AEGIS_FEED_PROVIDER", "binance").strip().lower() or "binance"


def _provider_candidates(explicit: str | None = None) -> list[str]:
    if explicit:
        return [explicit.strip().lower()]
    primary = _default_provider_name()
    return list(dict.fromkeys([primary, "bybit", "binance"]))


def _default_feed_runner(
    store: MarketDataStore,
    postgres_store: PostgresPersistenceStore | None = None,
    redis_cache: RedisStateCache | None = None,
) -> LiveMarketFeedRunner:
    provider_name = _default_provider_name()
    market_type = MarketType.SPOT if provider_name == "binance" else MarketType.PERPETUAL
    raw_symbols = os.getenv("AEGIS_FEED_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT")
    symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()] or ["BTCUSDT"]
    timeframes = _parse_feed_timeframes()
    limit = max(50, min(int(os.getenv("AEGIS_FEED_LIMIT", "500")), 1000))
    poll_seconds = max(5.0, float(os.getenv("AEGIS_FEED_POLL_SECONDS", "60")))

    subscriptions = [
        FeedSubscription(
            provider_name=provider_name,
            symbol=sym,
            timeframe=tf,
            market_type=market_type,
            limit=limit,
        )
        for sym in symbols
        for tf in timeframes
    ]
    return LiveMarketFeedRunner(
        providers={
            "binance": BinanceMarketDataProvider(),
            "bybit": BybitMarketDataProvider(),
        },
        subscriptions=subscriptions,
        store=store,
        postgres_store=postgres_store,
        redis_cache=redis_cache,
        poll_interval_seconds=poll_seconds,
    )


async def _dispatch_personal_alert(message: str, payload: dict[str, object]) -> None:
    """
    Sends personal signal alerts to configured operator push channels (Telegram,
    Discord webhook, and/or generic JSON webhook) when env vars are set.
    """
    tg_token = os.getenv("AEGIS_TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_ids = parse_telegram_chat_ids()
    discord_url = os.getenv("AEGIS_DISCORD_WEBHOOK_URL", "").strip()
    webhook_url = os.getenv("AEGIS_ALERT_WEBHOOK_URL", "").strip()

    if (tg_token and tg_chat_ids) or discord_url or webhook_url:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            if tg_token and tg_chat_ids:
                url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                html_card = format_telegram_html_card(payload, fallback_text=message)
                sym_str = str(payload.get("symbol") or "").strip()
                tf_str = str(payload.get("timeframe") or "4h").strip()
                kb = build_telegram_inline_keyboard(sym_str, tf_str) if sym_str else None
                for chat_id in tg_chat_ids:
                    tg_body: dict[str, object] = {
                        "chat_id": chat_id,
                        "text": html_card,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    }
                    if kb is not None:
                        tg_body["reply_markup"] = kb
                    try:
                        async with session.post(url, json=tg_body) as resp:
                            if resp.status >= 400:
                                logger.warning(
                                    "Telegram alert failed for chat_id=%s (%s): %s",
                                    chat_id,
                                    resp.status,
                                    await resp.text(),
                                )
                    except Exception as exc:
                        logger.warning("Telegram alert error for chat_id=%s: %s", chat_id, exc)
            if discord_url:
                discord_body = {"content": f"```\n{message}\n```"}
                async with session.post(discord_url, json=discord_body) as resp:
                    if resp.status >= 400:
                        logger.warning("Discord alert failed (%s): %s", resp.status, await resp.text())
            if webhook_url:
                async with session.post(webhook_url, json=payload) as resp:
                    if resp.status >= 400:
                        logger.warning("Webhook alert failed (%s): %s", resp.status, await resp.text())
    logger.info("Personal signal alert dispatched:\n%s", message)


def _alert_channel_status() -> dict[str, bool]:
    return {
        "telegram_configured": bool(
            os.getenv("AEGIS_TELEGRAM_BOT_TOKEN", "").strip()
            and parse_telegram_chat_ids()
        ),
        "discord_configured": bool(os.getenv("AEGIS_DISCORD_WEBHOOK_URL", "").strip()),
        "webhook_configured": bool(os.getenv("AEGIS_ALERT_WEBHOOK_URL", "").strip()),
    }


@dataclass
class RuntimeDependencies:
    store: MarketDataStore = field(default_factory=MarketDataStore)
    execution_engine: GuardedExecutionEngine = field(
        default_factory=lambda: GuardedExecutionEngine(mode=ExecutionMode.PAPER)
    )
    postgres_store: PostgresPersistenceStore | None = None
    redis_cache: RedisStateCache | None = None
    lifecycle_tracker: SignalLifecycleTracker = field(default_factory=SignalLifecycleTracker)
    signal_scanner: MultiTimeframeSignalScanner | None = None
    kill_switch: KillSwitchController | None = None
    feed_runner: LiveMarketFeedRunner | None = None
    personal_notifier: PersonalSignalNotifier | None = None

    def get_scanner(self) -> MultiTimeframeSignalScanner:
        if self.signal_scanner is None:
            self.signal_scanner = MultiTimeframeSignalScanner(
                store=self.store,
                lifecycle_tracker=self.lifecycle_tracker,
            )
        return self.signal_scanner

    def get_feed_runner(self) -> LiveMarketFeedRunner:
        if self.feed_runner is None:
            auto_scan = os.getenv("AEGIS_AUTO_SCAN_ALERTS", "").strip().lower() in {"1", "true", "yes"}

            async def _on_cycle(report: FeedCycleReport) -> None:
                if not auto_scan:
                    return
                if _is_kill_switch_halted(self.kill_switch):
                    return
                provider = _default_provider_name()
                raw_symbols = os.getenv("AEGIS_FEED_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT")
                symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()] or ["BTCUSDT"]
                equity = Decimal(os.getenv("AEGIS_ALERT_EQUITY_QUOTE", "10000"))
                risk_pct = Decimal(os.getenv("AEGIS_ALERT_RISK_PCT", "1.0"))
                notifier = self.get_personal_notifier()
                now = report.completed_at

                for sym in symbols:
                    if _is_kill_switch_halted(self.kill_switch, symbol=sym):
                        continue
                    spec = self.store.get_instrument(provider, sym) or InstrumentSpec(
                        provider=provider,
                        symbol=sym,
                        base_asset=sym.replace("USDT", ""),
                        quote_asset="USDT",
                    )
                    for setup_tf, eval_tfs in (
                        (Timeframe.D1, [Timeframe.D1]),
                        (Timeframe.H4, [Timeframe.H4, Timeframe.D1]),
                    ):
                        setup_candles = self.store.get_candles(provider=provider, symbol=sym, timeframe=setup_tf)
                        if not setup_candles:
                            continue
                        dispatch = await notifier.evaluate_and_notify(
                            symbol=sym,
                            timeframes=eval_tfs,
                            setup_timeframe=setup_tf,
                            current_price=setup_candles[-1].close,
                            spec=spec,
                            risk_cfg=RiskConfig(account_equity_quote=equity, risk_per_trade_pct=risk_pct),
                            now=now,
                            provider=provider,
                        )
                        if dispatch is not None and self.redis_cache is not None:
                            await self.redis_cache.set_json(
                                f"latest_alert:{sym}",
                                {
                                    "signal_id": dispatch.signal.signal_id,
                                    "symbol": dispatch.signal.symbol,
                                    "direction": dispatch.signal.direction.value,
                                    "timeframe": dispatch.signal.timeframe,
                                    "dispatched_at": dispatch.dispatched_at.isoformat(),
                                    "message": dispatch.formatted_message,
                                },
                                ttl_seconds=86400,
                            )

            self.feed_runner = _default_feed_runner(
                self.store,
                postgres_store=self.postgres_store,
                redis_cache=self.redis_cache,
            )
            self.feed_runner._on_cycle_complete = _on_cycle
        return self.feed_runner

    def get_personal_notifier(self) -> PersonalSignalNotifier:
        if self.personal_notifier is None:
            async def _claim_cd(dedup_key: str, ttl_seconds: int) -> bool:
                if self.redis_cache is None:
                    return True
                return await self.redis_cache.claim_alert_cooldown(dedup_key, ttl_seconds)

            self.personal_notifier = PersonalSignalNotifier(
                scanner=self.get_scanner(),
                send_alert=_dispatch_personal_alert,
                config=PersonalAlertConfig(
                    min_quality_score=int(os.getenv("AEGIS_ALERT_MIN_SCORE", "75")),
                    min_rr_tp1=Decimal(os.getenv("AEGIS_ALERT_MIN_RR", "1.5")),
                    cooldown_minutes=int(os.getenv("AEGIS_ALERT_COOLDOWN_MINUTES", "60")),
                    max_daily_alerts=int(os.getenv("AEGIS_ALERT_MAX_DAILY", "12")),
                ),
                cooldown_claim_fn=_claim_cd,
            )
        return self.personal_notifier


def _get_allowed_origins() -> list[str]:
    env_origins = os.getenv("AEGIS_CORS_ORIGINS", "")
    parsed = [origin.strip() for origin in env_origins.split(",") if origin.strip()]
    defaults = ["http://localhost:3000", "http://127.0.0.1:3000"]
    return list(dict.fromkeys([*defaults, *parsed]))


def _is_kill_switch_halted(kill_switch: KillSwitchController | None, symbol: str | None = None) -> bool:
    if kill_switch is None:
        return False
    if hasattr(kill_switch, "check_allowed"):
        allowed, _ = kill_switch.check_allowed(symbol=symbol)
        return not allowed
    if hasattr(kill_switch, "is_halted"):
        try:
            return bool(kill_switch.is_halted(symbol=symbol))
        except TypeError:
            if bool(kill_switch.is_halted()):
                return True
    if symbol and hasattr(kill_switch, "is_symbol_halted") and bool(kill_switch.is_symbol_halted(symbol)):
        return True
    state = getattr(kill_switch, "state", None)
    if state is not None:
        if bool(getattr(state, "global_halted", False)):
            return True
        halted_symbols = getattr(state, "halted_symbols", None)
        if symbol and halted_symbols and symbol.upper() in {str(s).upper() for s in halted_symbols}:
            return True
    return bool(getattr(kill_switch, "global_halted", False))


def _kill_switch_snapshot(kill_switch: KillSwitchController) -> dict[str, object]:
    global_halted = bool(getattr(kill_switch, "global_halted", False))
    reason = getattr(kill_switch, "global_reason", None)
    raw_symbols = getattr(kill_switch, "halted_symbols", {}) or {}
    if isinstance(raw_symbols, dict):
        halted_symbols = sorted(str(s).upper() for s in raw_symbols.keys())
    else:
        halted_symbols = sorted(str(s).upper() for s in raw_symbols)

    events = getattr(kill_switch, "events", None) or []
    actor = events[-1].actor if events else None

    return {
        "global_halted": global_halted,
        "halted_symbols": halted_symbols,
        "reason": reason,
        "actor": actor,
    }


async def _resolve_candles_for_symbol(
    runtime: RuntimeDependencies,
    symbol: str,
    timeframe: Timeframe,
    explicit_provider: str | None = None,
) -> tuple[str, list[Candle]]:
    sym = symbol.upper()
    candidates = _provider_candidates(explicit_provider)

    for prov in candidates:
        candles = runtime.store.get_candles(provider=prov, symbol=sym, timeframe=timeframe)
        if candles:
            return prov, candles

    if runtime.postgres_store is not None:
        for prov in candidates:
            candles = await runtime.postgres_store.get_candles(
                provider=prov,
                symbol=sym,
                timeframe=timeframe,
            )
            if candles:
                runtime.store.upsert_candles(prov, sym, timeframe, candles)
                return prov, candles

    return candidates[0], []


async def _hydrate_timeframes(
    runtime: RuntimeDependencies,
    symbol: str,
    timeframes: list[Timeframe],
    explicit_provider: str | None = None,
) -> str:
    sym = symbol.upper()
    candidates = _provider_candidates(explicit_provider)
    chosen = candidates[0]

    for prov in candidates:
        found_any = False
        for tf in timeframes:
            candles = runtime.store.get_candles(provider=prov, symbol=sym, timeframe=tf)
            if not candles and runtime.postgres_store is not None:
                candles = await runtime.postgres_store.get_candles(
                    provider=prov,
                    symbol=sym,
                    timeframe=tf,
                )
                if candles:
                    runtime.store.upsert_candles(prov, sym, tf, candles)
            if candles:
                found_any = True
        if found_any:
            chosen = prov
            break

    return chosen


def create_app(
    deps: RuntimeDependencies | None = None,
    manage_storage_lifespan: bool = False,
    storage_config: StorageConfig | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime: RuntimeDependencies = app.state.deps
        pg_pool = None
        redis_client = None
        feed_started = False
        if manage_storage_lifespan:
            cfg = storage_config or StorageConfig.from_env()
            if runtime.postgres_store is None:
                pg_pool = await create_postgres_pool(cfg)
                runtime.postgres_store = PostgresPersistenceStore(pg_pool)
            if runtime.redis_cache is None:
                redis_client = create_redis_client(cfg)
                runtime.redis_cache = RedisStateCache(redis_client)
        if os.getenv("AEGIS_AUTO_START_FEED", "").strip().lower() in {"1", "true", "yes"}:
            runtime.get_feed_runner().start()
            feed_started = True
        if (
            os.getenv("AEGIS_TELEGRAM_STARTUP_PING", "true").strip().lower() in {"1", "true", "yes"}
            and _alert_channel_status()["telegram_configured"]
        ):
            syms = os.getenv("AEGIS_FEED_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,DOGEUSDT")
            ping = (
                f"AEGIS LIVE | A-Grade Dual-Engine Active\n"
                f"Symbols: {syms}\n"
                f"Engines: 1d Trend Breakout (A+) + 4h->1d Reclaim (A+) + 4h ADX>=25 Breakout (A)\n"
                f"Storage: PG={'ON' if runtime.postgres_store else 'OFF'} | "
                f"REDIS={'ON' if runtime.redis_cache else 'OFF'}"
            )
            try:
                await _dispatch_personal_alert(ping, {"event": "startup", "text": ping})
            except Exception as exc:
                logger.warning("Telegram startup ping failed: %s", exc)
        try:
            yield
        finally:
            if feed_started and runtime.feed_runner is not None:
                await runtime.feed_runner.stop()
            if redis_client is not None:
                await close_redis_client(redis_client)
            if pg_pool is not None:
                await close_postgres_pool(pg_pool)

    application = FastAPI(
        title="AEGIS Trading Intelligence API",
        version="0.3.0",
        lifespan=lifespan,
    )
    application.state.deps = deps or RuntimeDependencies()

    application.add_middleware(
        CORSMiddleware,
        allow_origins=_get_allowed_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.get("/health")
    async def health(request: Request) -> dict[str, object]:
        runtime: RuntimeDependencies = request.app.state.deps
        return {
            "status": "ok",
            "mode": runtime.execution_engine._mode.value,
            "postgres_configured": runtime.postgres_store is not None,
            "redis_configured": runtime.redis_cache is not None,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @application.get("/market-data/health")
    async def market_data_health(
        request: Request,
        symbol: str | None = None,
        timeframe: Timeframe = Timeframe.M15,
        max_age_seconds: float = 1800.0,
        provider: str | None = None,
    ) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        now = datetime.now(timezone.utc)
        raw_symbols = os.getenv("AEGIS_FEED_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT")
        symbols = (
            [symbol.upper()]
            if symbol
            else [s.strip().upper() for s in raw_symbols.split(",") if s.strip()] or ["BTCUSDT"]
        )
        statuses: list[dict[str, object]] = []
        any_stale = False
        for sym in symbols:
            prov, candles = await _resolve_candles_for_symbol(runtime, sym, timeframe, provider)
            last_seen = candles[-1].close_time if candles else None
            stale = is_data_stale(last_seen, now, max_age_seconds)
            if stale:
                any_stale = True
            age = round((now - last_seen).total_seconds(), 1) if last_seen else None
            statuses.append(
                {
                    "provider": prov,
                    "symbol": sym,
                    "timeframe": timeframe.value,
                    "candle_count": len(candles),
                    "last_candle_close": last_seen.isoformat() if last_seen else None,
                    "age_seconds": age,
                    "is_stale": stale,
                }
            )
        return {
            "as_of": now.isoformat(),
            "max_age_seconds": max_age_seconds,
            "any_stale": any_stale,
            "feeds": statuses,
        }

    @application.post("/market-data/feed/run-once")
    async def run_feed_once(request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        runner = runtime.get_feed_runner()
        report = await runner.run_once()
        return {
            "started_at": report.started_at.isoformat(),
            "completed_at": report.completed_at.isoformat(),
            "ingested_by_sub": report.ingested_by_sub,
            "errors": report.errors,
        }

    @application.post("/market-data/candles")
    async def ingest_candles(payload: list[CandleIn], request: Request) -> dict[str, int]:
        if not payload:
            raise HTTPException(status_code=400, detail="Candle payload cannot be empty.")

        runtime: RuntimeDependencies = request.app.state.deps
        candles = [
            Candle(
                provider=c.provider,
                symbol=c.symbol.upper(),
                timeframe=c.timeframe,
                open_time=c.open_time,
                close_time=c.close_time,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
                quote_volume=c.quote_volume,
                is_closed=c.is_closed,
            )
            for c in payload
        ]
        first = candles[0]
        count = runtime.store.upsert_candles(first.provider, first.symbol, first.timeframe, candles)

        if runtime.postgres_store is not None:
            await runtime.postgres_store.upsert_candles(candles)

        if runtime.redis_cache is not None:
            latest = candles[-1]
            await runtime.redis_cache.set_json(
                f"latest_candle:{latest.provider}:{latest.symbol}:{latest.timeframe.value}",
                {
                    "open_time": latest.open_time.isoformat(),
                    "close_time": latest.close_time.isoformat(),
                    "close": str(latest.close),
                    "volume": str(latest.volume),
                },
                ttl_seconds=600,
            )

        return {"ingested": count}

    @application.get("/intelligence/{symbol}/{timeframe}")
    async def get_intelligence(
        symbol: str,
        timeframe: Timeframe,
        request: Request,
        provider: str | None = None,
    ) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        sym = symbol.upper()
        resolved_provider, candles = await _resolve_candles_for_symbol(
            runtime=runtime,
            symbol=sym,
            timeframe=timeframe,
            explicit_provider=provider,
        )

        if not candles:
            raise HTTPException(status_code=404, detail="No candles available for analysis.")

        snap = analyze_market_intelligence(candles, swing_lookback=3)
        payload = {
            "provider": resolved_provider,
            "symbol": snap.symbol,
            "timeframe": snap.timeframe,
            "as_of": snap.as_of.isoformat(),
            "latest_close": _fmt_price(candles[-1].close),
            "trend": snap.trend.value,
            "price_zone": snap.price_zone,
            "range_high": _fmt_price(snap.range_high),
            "range_low": _fmt_price(snap.range_low),
            "atr_14": _fmt_price(snap.atr_14),
            "rsi_14": _fmt_decimal(snap.rsi_14, places=2),
            "adx_14": _fmt_decimal(snap.adx_14, places=2),
            "ema_20": _fmt_price(snap.ema_20),
            "ema_50": _fmt_price(snap.ema_50),
            "donchian_high_20": _fmt_price(snap.donchian_high_20),
            "donchian_low_20": _fmt_price(snap.donchian_low_20),
            "relative_volume": _fmt_decimal(snap.relative_volume, places=2),
            "recent_sweeps": len(snap.recent_sweeps),
            "structure_events": len(snap.structure_events),
        }

        if runtime.redis_cache is not None:
            await runtime.redis_cache.set_json(
                f"intelligence:{resolved_provider}:{sym}:{timeframe.value}",
                payload,
                ttl_seconds=120,
            )

        return payload

    @application.post("/backtest/run")
    async def run_backtest(
        req: BacktestRequest,
        request: Request,
        provider: str | None = None,
    ) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        sym = req.symbol.upper()
        resolved_provider, candles = await _resolve_candles_for_symbol(
            runtime=runtime,
            symbol=sym,
            timeframe=req.timeframe,
            explicit_provider=provider,
        )

        if len(candles) < 35:
            raise HTTPException(status_code=400, detail="At least 35 closed candles are required.")

        spec = runtime.store.get_instrument(resolved_provider, sym) or InstrumentSpec(
            provider=resolved_provider,
            symbol=sym,
            base_asset=sym.replace("USDT", ""),
            quote_asset="USDT",
        )
        htf_map_tfs: dict[Timeframe, list[Timeframe]] = {
            Timeframe.M15: [Timeframe.H1, Timeframe.H4],
            Timeframe.H1: [Timeframe.H4, Timeframe.D1],
            Timeframe.H4: [Timeframe.D1],
        }
        htf_candles: dict[str, list[Candle]] = {}
        for htf in htf_map_tfs.get(req.timeframe, []):
            _, h_bars = await _resolve_candles_for_symbol(
                runtime=runtime,
                symbol=sym,
                timeframe=htf,
                explicit_provider=resolved_provider,
            )
            if h_bars:
                htf_candles[htf.value] = h_bars

        resolved_mode = req.strategy_mode
        if resolved_mode == "auto":
            resolved_mode = "reclaim_snapback" if req.timeframe in {Timeframe.H4, Timeframe.H1} else "trend_breakout"

        report = run_candle_replay_backtest(
            candles=candles,
            spec=spec,
            risk_cfg=RiskConfig(
                account_equity_quote=req.initial_equity,
                risk_per_trade_pct=req.risk_per_trade_pct,
            ),
            bt_cfg=BacktestConfig(
                initial_equity=req.initial_equity,
                fee_bps=req.fee_bps,
                slippage_bps=req.slippage_bps,
                strategy_mode=resolved_mode,
            ),
            warmup_bars=205 if (resolved_mode == "reclaim_snapback" and len(candles) >= 210) else 55,
            htf_candles_by_tf=htf_candles or None,
        )
        return {
            "symbol": report.symbol,
            "timeframe": report.timeframe,
            "total_trades": report.total_trades,
            "win_rate_pct": _fmt_decimal(report.win_rate_pct, places=2),
            "profit_factor": _fmt_decimal(report.profit_factor, places=2),
            "expectancy_quote": _fmt_decimal(report.expectancy_quote, places=2),
            "avg_r_multiple": _fmt_decimal(report.avg_r_multiple, places=2),
            "max_drawdown_pct": _fmt_decimal(report.max_drawdown_pct, places=2),
            "final_equity": _fmt_decimal(report.final_equity, places=2),
        }

    @application.post("/security/kill-switch/engage")
    async def engage_kill_switch(req: KillSwitchActionRequest, request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        if runtime.kill_switch is None:
            runtime.kill_switch = KillSwitchController()
        ks = runtime.kill_switch
        sym = req.symbol.upper() if req.symbol else None
        if sym:
            ks.engage_symbol(symbol=sym, reason=req.reason, actor=req.actor)
        else:
            ks.engage_global(reason=req.reason, actor=req.actor)
        return _kill_switch_snapshot(ks)

    @application.post("/security/kill-switch/release")
    async def release_kill_switch(req: KillSwitchActionRequest, request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        if runtime.kill_switch is None:
            runtime.kill_switch = KillSwitchController()
        ks = runtime.kill_switch
        sym = req.symbol.upper() if req.symbol else None
        if sym:
            ks.release_symbol(symbol=sym, reason=req.reason, actor=req.actor)
        else:
            ks.release_global(reason=req.reason, actor=req.actor)
        return _kill_switch_snapshot(ks)

    @application.post("/execution/paper-order")
    async def submit_paper_order(req: PaperOrderRequest, request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        sym = req.symbol.upper()
        if _is_kill_switch_halted(runtime.kill_switch, symbol=sym):
            raise HTTPException(status_code=423, detail="Execution halted by kill switch.")

        geom_err = validate_order_geometry(
            direction=req.direction,
            quantity=req.quantity,
            price=req.price,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
        )
        if geom_err is not None:
            raise HTTPException(status_code=400, detail=geom_err)

        now = datetime.now(timezone.utc)

        if req.max_candle_age_seconds is not None:
            _, latest_candles = await _resolve_candles_for_symbol(runtime, sym, Timeframe.M15, None)
            last_seen = latest_candles[-1].close_time if latest_candles else None
            if is_data_stale(last_seen, now, req.max_candle_age_seconds):
                raise HTTPException(
                    status_code=423,
                    detail=f"Execution halted: market data for {sym} is stale or unavailable.",
                )

        if runtime.redis_cache is not None:
            claimed = await runtime.redis_cache.claim_idempotency_key(req.idempotency_key)
            if not claimed:
                raise HTTPException(status_code=409, detail="Duplicate order idempotency key in cache.")

        res = runtime.execution_engine.submit_order(
            ExecutionOrderRequest(
                idempotency_key=req.idempotency_key,
                signal_id=req.signal_id,
                symbol=sym,
                direction=req.direction,
                order_type=req.order_type,
                quantity=req.quantity,
                price=req.price,
                stop_loss=req.stop_loss,
                take_profit=req.take_profit,
                submitted_at=now,
            ),
            now=now,
        )

        if runtime.postgres_store is not None:
            await runtime.postgres_store.record_execution_result(res)

        return {
            "idempotency_key": res.idempotency_key,
            "signal_id": res.signal_id,
            "mode": res.mode.value,
            "status": res.status.value,
            "filled_quantity": str(res.filled_quantity),
            "fill_price": str(res.fill_price),
            "message": res.message,
        }

    @application.post("/signals/scan")
    async def scan_signals(req: SignalScanRequest, request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        sym = req.symbol.upper()
        now = datetime.now(timezone.utc)
        resolved_provider = await _hydrate_timeframes(
            runtime=runtime,
            symbol=sym,
            timeframes=req.timeframes,
            explicit_provider=req.provider,
        )
        current_price = req.current_price
        if current_price is None:
            setup_candles = runtime.store.get_candles(
                provider=resolved_provider,
                symbol=sym,
                timeframe=req.setup_timeframe,
            )
            if not setup_candles:
                raise HTTPException(
                    status_code=400,
                    detail="current_price is required when no setup timeframe candles are loaded.",
                )
            current_price = setup_candles[-1].close

        spec = runtime.store.get_instrument(resolved_provider, sym) or InstrumentSpec(
            provider=resolved_provider,
            symbol=sym,
            base_asset=sym.replace("USDT", ""),
            quote_asset="USDT",
        )
        scanner = runtime.get_scanner()
        scan_res = scanner.scan_symbol(
            symbol=sym,
            timeframes=req.timeframes,
            setup_timeframe=req.setup_timeframe,
            current_price=current_price,
            spec=spec,
            risk_cfg=RiskConfig(
                account_equity_quote=req.account_equity_quote,
                risk_per_trade_pct=req.risk_per_trade_pct,
            ),
            now=now,
            provider=resolved_provider,
        )
        if scan_res.signal is not None:
            sig = scan_res.signal
            if runtime.postgres_store is not None:
                await runtime.postgres_store.record_signal_transition(
                    signal_id=sig.signal_id,
                    from_status=None,
                    to_status=sig.status,
                    reason="MTF scan emitted signal",
                    occurred_at=now,
                    direction=sig.direction,
                )
            if runtime.redis_cache is not None:
                await runtime.redis_cache.set_json(
                    f"latest_signal:{resolved_provider}:{sym}",
                    {
                        "signal_id": sig.signal_id,
                        "direction": sig.direction.value,
                        "entry_price": str(sig.entry_price),
                        "stop_loss": str(sig.stop_loss),
                        "tp1": str(sig.tp1),
                        "quality_score": sig.quality_score,
                    },
                    ttl_seconds=900,
                )
            notifier = runtime.get_personal_notifier()
            alert_dispatch = await notifier.notify_signal(sig, now=now)
            return {
                "generated": True,
                "provider": resolved_provider,
                "signal_id": sig.signal_id,
                "symbol": sig.symbol,
                "direction": sig.direction.value,
                "entry_price": str(sig.entry_price),
                "stop_loss": str(sig.stop_loss),
                "tp1": str(sig.tp1),
                "tp2": str(sig.tp2),
                "tp3": str(sig.tp3),
                "quantity": str(sig.quantity),
                "quality_score": sig.quality_score,
                "status": sig.status.value,
                "alert_dispatched": alert_dispatch is not None,
            }

        rejection = scan_res.rejection
        if rejection is None:
            rejection_code = None
            rejection_reason = None
        elif hasattr(rejection, "code"):
            rejection_code = rejection.code
            rejection_reason = getattr(rejection, "reason", str(rejection))
        else:
            rejection_code = getattr(rejection, "value", str(rejection))
            rejection_reason = rejection_code.replace("_", " ").lower()

        return {
            "generated": False,
            "provider": resolved_provider,
            "evaluated_timeframes": scan_res.evaluated_timeframes,
            "rejection_code": rejection_code,
            "rejection_reason": rejection_reason,
        }

    @application.post("/alerts/scan-and-notify")
    async def scan_and_notify_personal_alert(req: SignalScanRequest, request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        sym = req.symbol.upper()
        now = datetime.now(timezone.utc)
        resolved_provider = await _hydrate_timeframes(
            runtime=runtime,
            symbol=sym,
            timeframes=req.timeframes,
            explicit_provider=req.provider,
        )
        current_price = req.current_price
        if current_price is None:
            setup_candles = runtime.store.get_candles(
                provider=resolved_provider,
                symbol=sym,
                timeframe=req.setup_timeframe,
            )
            if not setup_candles:
                raise HTTPException(
                    status_code=400,
                    detail="No candles loaded for symbol/timeframe; run feed first or pass current_price.",
                )
            current_price = setup_candles[-1].close

        spec = runtime.store.get_instrument(resolved_provider, sym) or InstrumentSpec(
            provider=resolved_provider,
            symbol=sym,
            base_asset=sym.replace("USDT", ""),
            quote_asset="USDT",
        )
        notifier = runtime.get_personal_notifier()
        dispatch = await notifier.evaluate_and_notify(
            symbol=sym,
            timeframes=req.timeframes,
            setup_timeframe=req.setup_timeframe,
            current_price=current_price,
            spec=spec,
            risk_cfg=RiskConfig(
                account_equity_quote=req.account_equity_quote,
                risk_per_trade_pct=req.risk_per_trade_pct,
            ),
            now=now,
            provider=resolved_provider,
        )
        if dispatch is None:
            return {
                "dispatched": False,
                "provider": resolved_provider,
                "symbol": sym,
                "message": None,
            }
        if runtime.redis_cache is not None:
            await runtime.redis_cache.set_json(
                f"latest_alert:{sym}",
                {
                    "signal_id": dispatch.signal.signal_id,
                    "symbol": dispatch.signal.symbol,
                    "direction": dispatch.signal.direction.value,
                    "dispatched_at": dispatch.dispatched_at.isoformat(),
                    "message": dispatch.formatted_message,
                },
                ttl_seconds=86400,
            )
        return {
            "dispatched": True,
            "provider": resolved_provider,
            "signal_id": dispatch.signal.signal_id,
            "symbol": dispatch.signal.symbol,
            "direction": dispatch.signal.direction.value,
            "dispatched_at": dispatch.dispatched_at.isoformat(),
            "message": dispatch.formatted_message,
        }

    @application.get("/alerts/telegram/status")
    async def telegram_bot_status() -> dict:
        token = os.getenv("AEGIS_TELEGRAM_BOT_TOKEN", "").strip()
        chat_ids = parse_telegram_chat_ids()
        if not token:
            return {
                "configured": False,
                "chat_id_set": bool(chat_ids),
                "chat_id_count": len(chat_ids),
                "bot_username": None,
                "ok": False,
            }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                async with session.get(f"https://api.telegram.org/bot{token}/getMe") as resp:
                    data = await resp.json()
            if data.get("ok"):
                return {
                    "configured": True,
                    "chat_id_set": bool(chat_ids),
                    "chat_id_count": len(chat_ids),
                    "bot_username": data["result"].get("username"),
                    "ok": True,
                }
            return {
                "configured": True,
                "chat_id_set": bool(chat_ids),
                "chat_id_count": len(chat_ids),
                "bot_username": None,
                "ok": False,
                "error": data.get("description", "Invalid token"),
            }
        except Exception as exc:
            return {
                "configured": True,
                "chat_id_set": bool(chat_ids),
                "chat_id_count": len(chat_ids),
                "bot_username": None,
                "ok": False,
                "error": str(exc),
            }

    @application.post("/alerts/test")
    async def send_test_personal_alert(request: Request, symbol: str = "BTCUSDT") -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        now = datetime.now(timezone.utc)
        sym = symbol.upper()
        _, candles = await _resolve_candles_for_symbol(runtime, sym, Timeframe.M15, None)
        ref_price = candles[-1].close if candles else Decimal("44000")
        sl = (ref_price * Decimal("0.985")).quantize(Decimal("0.01"))
        tp1 = (ref_price * Decimal("1.025")).quantize(Decimal("0.01"))
        tp2 = (ref_price * Decimal("1.045")).quantize(Decimal("0.01"))
        tp3 = (ref_price * Decimal("1.065")).quantize(Decimal("0.01"))

        test_sig = TradeSignal(
            signal_id=f"test-alert-{sym}-{int(now.timestamp())}",
            symbol=sym,
            direction=TradeDirection.LONG,
            timeframe="15m",
            order_type=OrderType.LIMIT,
            entry_price=ref_price,
            stop_loss=sl,
            tp1=tp1,
            tp2=tp2,
            tp3=tp3,
            rr_tp1=Decimal("1.67"),
            rr_tp2=Decimal("3.00"),
            rr_tp3=Decimal("4.33"),
            quantity=Decimal("0.100"),
            risk_pct=Decimal("1.0"),
            quality_score=88,
            quality_breakdown={"test": 88},
            rationale="Operator end-to-end alert channel verification",
            invalidation_price=sl,
            created_at=now,
            expires_at=now + timedelta(hours=1),
            status=SignalStatus.CONFIRMED,
        )
        notifier = runtime.get_personal_notifier()
        msg = notifier.format_signal_card(test_sig)
        payload: dict[str, object] = {
            "signal_id": test_sig.signal_id,
            "symbol": test_sig.symbol,
            "direction": test_sig.direction.value,
            "timeframe": "4h",
            "strategy": "⚡ RECLAIM SNAPBACK (HIGH-WR)",
            "entry_price": str(test_sig.entry_price),
            "stop_loss": str(test_sig.stop_loss),
            "tp1": str(test_sig.tp1),
            "tp2": str(test_sig.tp2),
            "tp3": str(test_sig.tp3),
            "rr_tp1": f"{test_sig.rr_tp1:.2f}",
            "quantity": str(test_sig.quantity),
            "risk_pct": f"{test_sig.risk_pct:.2f}",
            "quality_score": test_sig.quality_score,
            "rationale": test_sig.rationale,
            "text": msg,
            "is_test": True,
        }
        await notifier.send_alert(msg, payload)
        from aegis.signals.personal_alerts import PersonalAlertDispatch

        record = PersonalAlertDispatch(signal=test_sig, formatted_message=msg, dispatched_at=now)
        notifier._dispatched_history.append(record)
        return {
            "dispatched": True,
            "signal_id": test_sig.signal_id,
            "channels": _alert_channel_status(),
            "dispatched_at": now.isoformat(),
            "message": msg,
        }

    @application.get("/alerts/history")
    async def list_personal_alerts(request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        notifier = runtime.get_personal_notifier()
        items = [
            {
                "signal_id": d.signal.signal_id,
                "symbol": d.signal.symbol,
                "direction": d.signal.direction.value,
                "timeframe": d.signal.timeframe,
                "entry_price": _fmt_price(d.signal.entry_price),
                "stop_loss": _fmt_price(d.signal.stop_loss),
                "tp1": _fmt_price(d.signal.tp1),
                "quality_score": d.signal.quality_score,
                "dispatched_at": d.dispatched_at.isoformat(),
                "message": d.formatted_message,
            }
            for d in reversed(notifier._dispatched_history[-50:])
        ]
        return {
            "count": len(items),
            "channels": _alert_channel_status(),
            "config": {
                "min_quality_score": notifier.config.min_quality_score,
                "min_rr_tp1": str(notifier.config.min_rr_tp1),
                "cooldown_minutes": notifier.config.cooldown_minutes,
                "max_daily_alerts": notifier.config.max_daily_alerts,
            },
            "alerts": items,
        }

    @application.get("/signals/active")
    async def list_active_signals(request: Request) -> dict:
        runtime: RuntimeDependencies = request.app.state.deps
        tracker = runtime.lifecycle_tracker
        if hasattr(tracker, "list_signals"):
            all_signals = list(tracker.list_signals())
        else:
            all_signals = list(getattr(tracker, "_signals", {}).values())

        active = [
            {
                "signal_id": s.signal_id,
                "symbol": s.symbol,
                "direction": s.direction.value,
                "status": s.status.value,
                "entry_price": _fmt_price(s.entry_price),
                "stop_loss": _fmt_price(s.stop_loss),
                "quality_score": s.quality_score,
            }
            for s in all_signals
            if s.status in {
                SignalStatus.CONFIRMED,
                SignalStatus.PENDING,
                SignalStatus.ACTIVE,
                SignalStatus.TP1_HIT,
                SignalStatus.TP2_HIT,
            }
        ]
        return {"count": len(active), "signals": active}

    return application


class CandleIn(BaseModel):
    provider: str = "bybit"
    symbol: str
    timeframe: Timeframe
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None = None
    is_closed: bool = True


class BacktestRequest(BaseModel):
    symbol: str = "BTCUSDT"
    timeframe: Timeframe = Timeframe.M15
    initial_equity: Decimal = Decimal("10000")
    risk_per_trade_pct: Decimal = Field(default=Decimal("1.0"), gt=Decimal("0"), le=Decimal("5.0"))
    fee_bps: Decimal = Decimal("5.5")
    slippage_bps: Decimal = Decimal("2.0")
    strategy_mode: str = "auto"


class PaperOrderRequest(BaseModel):
    idempotency_key: str
    signal_id: str
    symbol: str
    direction: TradeDirection
    order_type: OrderType = OrderType.MARKET
    quantity: Decimal
    price: Decimal
    stop_loss: Decimal
    take_profit: Decimal | None = None
    max_candle_age_seconds: float | None = None


class SignalScanRequest(BaseModel):
    symbol: str = "BTCUSDT"
    provider: str | None = None
    timeframes: list[Timeframe] = Field(
        default_factory=lambda: [Timeframe.M15, Timeframe.H1, Timeframe.H4]
    )
    setup_timeframe: Timeframe = Timeframe.M15
    current_price: Decimal | None = None
    account_equity_quote: Decimal = Decimal("10000")
    risk_per_trade_pct: Decimal = Field(default=Decimal("1.0"), gt=Decimal("0"), le=Decimal("5.0"))


class KillSwitchActionRequest(BaseModel):
    reason: str = "Operator halt"
    symbol: str | None = None
    actor: str = "operator"


_enable_storage = (
    os.getenv("AEGIS_ENABLE_STORAGE", "").strip().lower() in {"1", "true", "yes"}
    or bool(os.getenv("AEGIS_DATABASE_URL"))
    or bool(os.getenv("AEGIS_REDIS_URL"))
)
app = create_app(manage_storage_lifespan=_enable_storage)