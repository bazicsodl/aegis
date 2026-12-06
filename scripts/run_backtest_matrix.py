# scripts/run_backtest_matrix.py
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import aiohttp

from aegis.backtest.engine import run_candle_replay_backtest
from aegis.backtest.models import BacktestConfig
from aegis.backtest.research import run_monte_carlo_trade_resample
from aegis.market_data.models import Candle, InstrumentSpec, MarketType, Timeframe
from aegis.market_data.providers.binance import parse_binance_kline_row
from aegis.signals.models import RiskConfig

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
BASE_URL = "https://data-api.binance.vision/api/v3/klines"

SPEC_OVERRIDES: dict[str, tuple[Decimal, Decimal]] = {
    "BTCUSDT": (Decimal("0.01"), Decimal("0.0001")),
    "ETHUSDT": (Decimal("0.01"), Decimal("0.001")),
    "SOLUSDT": (Decimal("0.01"), Decimal("0.01")),
    "XRPUSDT": (Decimal("0.0001"), Decimal("1")),
    "DOGEUSDT": (Decimal("0.00001"), Decimal("1")),
}


def _fmt(val: Decimal | None, places: int = 2) -> str:
    if val is None:
        return "N/A"
    if val == Decimal("0"):
        return f"{Decimal('0'):.{places}f}"
    return f"{val:.{places}f}"


async def fetch_paginated_candles(
    session: aiohttp.ClientSession,
    symbol: str,
    timeframe: Timeframe,
    total_bars: int,
) -> list[Candle]:
    now = datetime.now(timezone.utc)
    collected: dict[datetime, Candle] = {}
    end_ms: int | None = None

    while len(collected) < total_bars:
        batch = min(1000, total_bars - len(collected))
        params = {"symbol": symbol, "interval": timeframe.value, "limit": str(batch)}
        if end_ms is not None:
            params["endTime"] = str(end_ms)
        async with session.get(BASE_URL, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            rows = await resp.json()
        if not rows:
            break
        chunk = [
            parse_binance_kline_row(row, symbol=symbol, timeframe=timeframe, market_type=MarketType.SPOT, now=now)
            for row in rows
        ]
        closed = [c for c in chunk if c.is_closed]
        if not closed:
            break
        for c in closed:
            collected[c.open_time] = c
        end_ms = int(closed[0].open_time.timestamp() * 1000) - 1
        if len(rows) < batch:
            break

    ordered = [collected[t] for t in sorted(collected.keys())]
    return ordered[-total_bars:]


async def run_is_oos_report(tf: Timeframe, total_bars: int, htf: Timeframe | None = None) -> None:
    print(f"\n=== PRODUCTION AEGIS ENGINE | {tf.value} ({total_bars} bars) | 60% IS / 40% OOS + 500x Monte Carlo ===", flush=True)
    header = (
        f"{'SYMBOL':<9} {'IS_TR':>5} {'IS_PF':>6} {'IS_RET%':>8} {'IS_DD%':>7} | "
        f"{'OOS_TR':>6} {'OOS_WR%':>7} {'OOS_PF':>6} {'OOS_R':>6} {'OOS_RET%':>8} {'OOS_DD%':>7} | {'MC_P05($)':>10}"
    )
    print(header, flush=True)
    print("-" * len(header), flush=True)

    risk_cfg = RiskConfig(account_equity_quote=Decimal("10000"), risk_per_trade_pct=Decimal("1.0"))
    bt_cfg = BacktestConfig(
        initial_equity=Decimal("10000"),
        fee_bps=Decimal("5.5"),
        slippage_bps=Decimal("2.0"),
        spread_bps=Decimal("1.0"),
        strategy_mode="trend_breakout",
        trailing_atr_mult=Decimal("3.5"),
        channel_exit_bars=10,
        use_fixed_tp_exits=False,
    )

    is_pos = 0
    oos_pos = 0
    all_oos_pnls: list[Decimal] = []

    async with aiohttp.ClientSession() as session:
        for sym in SYMBOLS:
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
            candles = await fetch_paginated_candles(session, sym, tf, total_bars)
            htf_map = None
            if htf is not None:
                htf_bars = await fetch_paginated_candles(session, sym, htf, min(1500, total_bars))
                htf_map = {htf.value: htf_bars}

            split = int(len(candles) * 0.60)
            rep_is = run_candle_replay_backtest(
                candles=candles[:split],
                spec=spec,
                risk_cfg=risk_cfg,
                bt_cfg=bt_cfg,
                warmup_bars=55,
                htf_candles_by_tf=htf_map,
            )
            rep_oos = run_candle_replay_backtest(
                candles=candles[split - 55 :],
                spec=spec,
                risk_cfg=risk_cfg,
                bt_cfg=bt_cfg,
                warmup_bars=55,
                htf_candles_by_tf=htf_map,
            )
            oos_pnls = [t.realized_pnl_quote for t in rep_oos.trades]
            all_oos_pnls.extend(oos_pnls)
            mc = run_monte_carlo_trade_resample(oos_pnls, initial_equity=Decimal("10000"), simulations=500, seed=42)

            is_ret = (rep_is.net_profit / Decimal("100"))
            oos_ret = (rep_oos.net_profit / Decimal("100"))
            if rep_is.net_profit > 0:
                is_pos += 1
            if rep_oos.net_profit > 0:
                oos_pos += 1

            print(
                f"{sym:<9} {rep_is.total_trades:>5} {_fmt(rep_is.profit_factor):>6} {is_ret:>+8.2f} {_fmt(rep_is.max_drawdown_pct):>7} | "
                f"{rep_oos.total_trades:>6} {_fmt(rep_oos.win_rate_pct):>7} {_fmt(rep_oos.profit_factor):>6} "
                f"{rep_oos.avg_r_multiple:>+6.2f} {oos_ret:>+8.2f} {_fmt(rep_oos.max_drawdown_pct):>7} | {_fmt(mc.p05_final_equity):>10}",
                flush=True,
            )

    mc_all = run_monte_carlo_trade_resample(all_oos_pnls, initial_equity=Decimal("10000"), simulations=500, seed=42)
    print("-" * len(header), flush=True)
    print(
        f"Portfolio Summary ({tf.value}): IS positive={is_pos}/5 | OOS positive={oos_pos}/5 | "
        f"Combined OOS trades={len(all_oos_pnls)} | MC Median=${_fmt(mc_all.median_final_equity)} | "
        f"MC P05=${_fmt(mc_all.p05_final_equity)} | MC P95 MaxDD={_fmt(mc_all.p95_max_drawdown_pct)}%",
        flush=True,
    )


async def main(bars_1d: int, bars_4h: int) -> None:
    await run_is_oos_report(Timeframe.D1, bars_1d, htf=None)
    await run_is_oos_report(Timeframe.H4, bars_4h, htf=Timeframe.D1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify production AEGIS strategy IS/OOS + Monte Carlo.")
    parser.add_argument("--bars-1d", type=int, default=1500)
    parser.add_argument("--bars-4h", type=int, default=2000)
    args = parser.parse_args()
    asyncio.run(main(bars_1d=args.bars_1d, bars_4h=args.bars_4h))
