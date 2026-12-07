# scripts/run_cloud_scan.py
"""
Stateless 24/7 cloud alert scanner for AEGIS (designed for GitHub Actions cron or any serverless runner).
Fetches fresh Binance public market data (data-api.binance.vision), runs the IS+OOS-verified
MultiTimeframeSignalScanner (1d primary, 4h->1d, 1h->4h/1d), enforces cooldown & daily caps
persisted across runs via JSON state file (or optional Redis), and pushes alerts to Telegram/Discord.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import aiohttp

from aegis.api.app import _dispatch_personal_alert, _load_local_dotenv
from aegis.intelligence.engine import analyze_market_intelligence
from aegis.market_data.models import InstrumentSpec, MarketType, Timeframe
from aegis.market_data.providers.binance import BinanceMarketDataProvider
from aegis.market_data.store import MarketDataStore
from aegis.signals.engine import evaluate_mtf_context
from aegis.signals.models import RiskConfig
from aegis.signals.personal_alerts import (
    PersonalAlertConfig,
    PersonalSignalNotifier,
    _fmt_card_price,
    format_telegram_radar_card,
    parse_telegram_chat_ids,
)
from aegis.signals.scanner import MultiTimeframeSignalScanner

SPEC_OVERRIDES: dict[str, tuple[Decimal, Decimal]] = {
    "BTCUSDT": (Decimal("0.01"), Decimal("0.0001")),
    "ETHUSDT": (Decimal("0.01"), Decimal("0.001")),
    "SOLUSDT": (Decimal("0.01"), Decimal("0.01")),
    "XRPUSDT": (Decimal("0.0001"), Decimal("1")),
    "DOGEUSDT": (Decimal("0.00001"), Decimal("1")),
}


def _load_state(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {"last_alert_by_key": {}, "daily_counts": {}, "last_radar_4h_close": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "last_alert_by_key": dict(data.get("last_alert_by_key") or {}),
                "daily_counts": dict(data.get("daily_counts") or {}),
                "last_radar_4h_close": data.get("last_radar_4h_close"),
            }
    except Exception:
        pass
    return {"last_alert_by_key": {}, "daily_counts": {}, "last_radar_4h_close": None}


async def _send_telegram_html(html_text: str) -> None:
    tg_token = os.getenv("AEGIS_TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_ids = parse_telegram_chat_ids()
    if not (tg_token and tg_chat_ids):
        return
    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
    reply_markup = {
        "inline_keyboard": [
            [
                {
                    "text": "📈 BTC 4H Chart",
                    "url": "https://www.tradingview.com/chart/?symbol=BINANCE:BTCUSDT&interval=240",
                },
                {
                    "text": "📈 ETH 4H Chart",
                    "url": "https://www.tradingview.com/chart/?symbol=BINANCE:ETHUSDT&interval=240",
                },
                {
                    "text": "📈 SOL 4H Chart",
                    "url": "https://www.tradingview.com/chart/?symbol=BINANCE:SOLUSDT&interval=240",
                },
            ]
        ]
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        for chat_id in tg_chat_ids:
            body = {
                "chat_id": chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "reply_markup": reply_markup,
            }
            try:
                async with session.post(url, json=body) as resp:
                    if resp.status >= 400:
                        print(
                            f"WARN: Telegram radar failed for chat_id={chat_id} ({resp.status}): {await resp.text()}",
                            flush=True,
                        )
            except Exception as exc:
                print(f"WARN: Telegram radar error for chat_id={chat_id}: {exc}", flush=True)


def _save_state(path: Path, state: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


async def run_scan(state_file: Path, dry_run: bool = False, force_radar: bool = False) -> int:
    _load_local_dotenv()
    now = datetime.now(timezone.utc)
    today_key = now.strftime("%Y-%m-%d")

    raw_symbols = os.getenv("AEGIS_FEED_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,DOGEUSDT")
    symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()] or ["BTCUSDT"]
    equity = Decimal(os.getenv("AEGIS_ALERT_EQUITY_QUOTE", "10000"))
    risk_pct = Decimal(os.getenv("AEGIS_ALERT_RISK_PCT", "1.0"))
    min_score = int(os.getenv("AEGIS_ALERT_MIN_SCORE", "75"))
    min_rr = Decimal(os.getenv("AEGIS_ALERT_MIN_RR", "1.5"))
    cooldown_min = int(os.getenv("AEGIS_ALERT_COOLDOWN_MINUTES", "240"))
    max_daily = int(os.getenv("AEGIS_ALERT_MAX_DAILY", "12"))

    state = _load_state(state_file)
    last_map: dict[str, str] = state["last_alert_by_key"]  # type: ignore[assignment]
    daily_counts: dict[str, int] = state["daily_counts"]  # type: ignore[assignment]
    today_sent = int(daily_counts.get(today_key, 0))

    provider = BinanceMarketDataProvider()
    store = MarketDataStore()
    fetch_tfs = [Timeframe.H4, Timeframe.D1]

    for sym in symbols:
        for tf in fetch_tfs:
            candles = await provider.fetch_historical_candles(
                symbol=sym,
                timeframe=tf,
                limit=260,
                market_type=MarketType.SPOT,
                now=now,
            )
            store.upsert_candles("binance", sym, tf, candles)

    scanner = MultiTimeframeSignalScanner(store=store)
    dispatched_count = 0

    async def _send(msg: str, payload: dict[str, object]) -> None:
        if dry_run:
            print(f"[DRY-RUN ALERT]\n{msg}\n", flush=True)
            return
        await _dispatch_personal_alert(msg, payload)

    async def _claim_cooldown(dedup_key: str, cooldown_seconds: int) -> bool:
        nonlocal today_sent
        if today_sent >= max_daily:
            return False
        prev_iso = last_map.get(dedup_key)
        if prev_iso:
            try:
                prev_dt = datetime.fromisoformat(prev_iso)
                if (now - prev_dt) < timedelta(seconds=cooldown_seconds):
                    return False
            except ValueError:
                pass
        last_map[dedup_key] = now.isoformat()
        today_sent += 1
        daily_counts[today_key] = today_sent
        return True

    notifier = PersonalSignalNotifier(
        scanner=scanner,
        send_alert=_send,
        config=PersonalAlertConfig(
            min_quality_score=min_score,
            min_rr_tp1=min_rr,
            cooldown_minutes=cooldown_min,
            max_daily_alerts=max_daily,
        ),
        cooldown_claim_fn=_claim_cooldown,
    )

    radar_entries: list[dict[str, object]] = []
    latest_4h_close_iso: str | None = None

    for sym in symbols:
        tick, qty_step = SPEC_OVERRIDES.get(sym, (Decimal("0.01"), Decimal("0.001")))
        spec = InstrumentSpec(
            provider="binance",
            symbol=sym,
            base_asset=sym.replace("USDT", ""),
            quote_asset="USDT",
            market_type=MarketType.SPOT,
            tick_size=tick,
            qty_step=qty_step,
            min_qty=qty_step,
        )
        c4 = store.get_candles("binance", sym, Timeframe.H4)
        c1 = store.get_candles("binance", sym, Timeframe.D1)
        if c4 and c1:
            s4 = analyze_market_intelligence(c4)
            s1 = analyze_market_intelligence(c1)
            mtf_ctx = evaluate_mtf_context(sym, now, {"4h": s4, "1d": s1})
            bias_val = mtf_ctx.higher_tf_bias.value
            if latest_4h_close_iso is None:
                latest_4h_close_iso = c4[-1].close_time.strftime("%Y-%m-%d %H:%M UTC")
            if bias_val == "bullish":
                lvl = _fmt_card_price(s4.donchian_high_20)
                trig = f"LONG BO > {lvl} | Reclaim RSI3<15"
            elif bias_val == "bearish":
                lvl = _fmt_card_price(s4.donchian_low_20)
                trig = f"SHORT BO < {lvl} | Reclaim RSI3>85"
            else:
                trig = "Neutral HTF — awaiting trend alignment"
            radar_entries.append(
                {
                    "symbol": sym,
                    "bias": bias_val,
                    "close": str(s4.latest_close),
                    "adx": f"{s4.adx_14:.0f}" if s4.adx_14 is not None else "—",
                    "rsi3": f"{s4.rsi_3:.0f}" if s4.rsi_3 is not None else "—",
                    "trigger": trig,
                }
            )

        # A-Grade Dual-Engine: 1d Trend Breakout (A+) + 4h->1d Reclaim (A+) + 4h->1d ADX>=25 Breakout (A)
        for setup_tf, eval_tfs in (
            (Timeframe.D1, [Timeframe.D1]),
            (Timeframe.H4, [Timeframe.H4, Timeframe.D1]),
        ):
            candles = store.get_candles("binance", sym, setup_tf)
            if not candles:
                continue
            dispatch = await notifier.evaluate_and_notify(
                symbol=sym,
                timeframes=eval_tfs,
                setup_timeframe=setup_tf,
                current_price=candles[-1].close,
                spec=spec,
                risk_cfg=RiskConfig(account_equity_quote=equity, risk_per_trade_pct=risk_pct),
                now=now,
                provider="binance",
            )
            if dispatch is not None:
                dispatched_count += 1
                print(
                    f"ALERT DISPATCHED: {dispatch.signal.symbol} {dispatch.signal.direction.value.upper()} "
                    f"({dispatch.signal.timeframe}) @ {dispatch.signal.entry_price}",
                    flush=True,
                )

    # 4-Hour Market Radar / Heartbeat (sent exactly once per closed 4h candle)
    radar_enabled = os.getenv("AEGIS_RADAR_EVERY_4H", "true").strip().lower() in {"1", "true", "yes"}
    last_radar = state.get("last_radar_4h_close")
    radar_sent = False
    if (radar_enabled and radar_entries and latest_4h_close_iso) and (
        force_radar or last_radar != latest_4h_close_iso
    ):
        radar_html = format_telegram_radar_card(
            as_of_label=latest_4h_close_iso,
            entries=radar_entries,
            signals_fired=dispatched_count,
        )
        if dry_run:
            print(f"[DRY-RUN 4H RADAR]\n{radar_html}\n", flush=True)
        else:
            await _send_telegram_html(radar_html)
            state["last_radar_4h_close"] = latest_4h_close_iso
            radar_sent = True

    # Prune old daily counts (> 7 days)
    cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    state["daily_counts"] = {k: v for k, v in daily_counts.items() if k >= cutoff}
    if not dry_run:
        _save_state(state_file, state)

    print(
        f"Cloud scan completed at {now.isoformat()} | Symbols={len(symbols)} | Dispatched={dispatched_count} | RadarSent={radar_sent}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run one stateless AEGIS cloud alert scan.")
    parser.add_argument("--state-file", default=".aegis_cache/alert_state.json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force-radar", action="store_true")
    args = parser.parse_args()
    raise SystemExit(
        asyncio.run(run_scan(Path(args.state_file), dry_run=args.dry_run, force_radar=args.force_radar))
    )
