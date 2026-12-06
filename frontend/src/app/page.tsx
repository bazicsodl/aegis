// frontend/src/app/page.tsx
"use client";

import React, { useEffect, useState } from "react";

type HealthResponse = {
  status: string;
  mode: string;
  postgres_configured: boolean;
  redis_configured: boolean;
  timestamp: string;
};

type FeedRunResponse = {
  started_at: string;
  completed_at: string;
  ingested_by_sub: Record<string, number>;
  errors: string[];
};

type PersonalAlertItem = {
  signal_id: string;
  symbol: string;
  direction: string;
  timeframe: string;
  entry_price: string;
  stop_loss: string;
  tp1: string;
  quality_score: number;
  dispatched_at: string;
  message: string;
};

type IntelligenceResponse = {
  provider?: string;
  symbol: string;
  timeframe: string;
  as_of: string;
  latest_close?: string;
  trend: string;
  price_zone: string;
  range_high: string | null;
  range_low: string | null;
  atr_14: string | null;
  rsi_14: string | null;
  relative_volume: string | null;
  recent_sweeps: number;
  structure_events: number;
};

type SignalScanResponse = {
  generated: boolean;
  signal_id?: string;
  symbol?: string;
  direction?: string;
  entry_price?: string;
  stop_loss?: string;
  tp1?: string;
  tp2?: string;
  tp3?: string;
  quantity?: string;
  quality_score?: number;
  status?: string;
  evaluated_timeframes?: string[];
  rejection_code?: string | null;
  rejection_reason?: string | null;
};

type ActiveSignalItem = {
  signal_id: string;
  symbol: string;
  direction: string;
  status: string;
  entry_price: string;
  stop_loss: string;
  quality_score: number;
};

type BacktestResponse = {
  symbol: string;
  timeframe: string;
  total_trades: number;
  win_rate_pct: string;
  profit_factor: string | null;
  expectancy_quote: string;
  avg_r_multiple: string;
  max_drawdown_pct: string;
  final_equity: string;
};

type PaperOrderResponse = {
  idempotency_key: string;
  signal_id: string;
  mode: string;
  status: string;
  filled_quantity: string;
  fill_price: string;
  message: string;
};

function pricePrecision(value: number): number {
  const abs = Math.abs(value);
  if (abs >= 1000) return 2;
  if (abs >= 10) return 3;
  if (abs >= 1) return 4;
  return 5;
}

function formatNumber(raw: string | number | null | undefined, decimals?: number): string {
  if (raw === null || raw === undefined || raw === "") return "—";
  const num = Number(raw);
  if (!Number.isFinite(num)) return "—";
  const normalized = Object.is(num, -0) || Math.abs(num) < 1e-12 ? 0 : num;
  const places = decimals ?? pricePrecision(normalized);
  return normalized.toLocaleString("en-US", {
    minimumFractionDigits: places,
    maximumFractionDigits: places,
    useGrouping: false,
  });
}

function deriveOrderLevels(
  closeRaw: string | undefined,
  atrRaw: string | null | undefined,
  direction: "long" | "short"
): { price: string; sl: string; tp: string } | null {
  const close = Number(closeRaw);
  if (!Number.isFinite(close) || close <= 0) return null;
  const parsedAtr = Number(atrRaw);
  const atr = Number.isFinite(parsedAtr) && parsedAtr > 0 ? parsedAtr : close * 0.01;
  const slDist = Math.min(atr * 1.5, close * 0.05);
  const tpDist = slDist * 2.0;
  const slVal = direction === "long" ? Math.max(close - slDist, close * 0.01) : close + slDist;
  const tpVal = direction === "long" ? close + tpDist : Math.max(close - tpDist, close * 0.01);
  const prec = pricePrecision(close);
  return {
    price: close.toFixed(prec),
    sl: slVal.toFixed(prec),
    tp: tpVal.toFixed(prec),
  };
}

export default function AegisTerminalPage() {
  const [symbol, setSymbol] = useState("BTCUSDT");
  const [timeframe, setTimeframe] = useState("15m");
  const [equity, setEquity] = useState("10000");
  const [riskPct, setRiskPct] = useState("1.0");

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [feedStatus, setFeedStatus] = useState<string | null>(null);
  const [syncingFeed, setSyncingFeed] = useState(false);
  const [alertHistory, setAlertHistory] = useState<PersonalAlertItem[]>([]);
  const [alertChannels, setAlertChannels] = useState<{
    telegram_configured: boolean;
    discord_configured: boolean;
    webhook_configured: boolean;
  } | null>(null);
  const [alertConfig, setAlertConfig] = useState<{
    min_quality_score: number;
    min_rr_tp1: string;
    cooldown_minutes: number;
    max_daily_alerts: number;
  } | null>(null);
  const [alertStatus, setAlertStatus] = useState<string | null>(null);

  const [intel, setIntel] = useState<IntelligenceResponse | null>(null);
  const [scanResult, setScanResult] = useState<SignalScanResponse | null>(null);
  const [activeSignals, setActiveSignals] = useState<ActiveSignalItem[]>([]);
  const [backtestResult, setBacktestResult] = useState<BacktestResponse | null>(null);
  const [backtestStrategy, setBacktestStrategy] = useState<"auto" | "reclaim_snapback" | "trend_breakout">("auto");

  const [orderDirection, setOrderDirection] = useState<"long" | "short">("long");
  const [orderQty, setOrderQty] = useState("0.100");
  const [orderPrice, setOrderPrice] = useState("");
  const [orderStopLoss, setOrderStopLoss] = useState("");
  const [orderTakeProfit, setOrderTakeProfit] = useState("");
  const [orderCounter, setOrderCounter] = useState(1);
  const [orderResult, setOrderResult] = useState<PaperOrderResponse | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const apiBase = process.env.NEXT_PUBLIC_AEGIS_API_URL ?? "http://localhost:8000";

  async function refreshHealth() {
    try {
      const res = await fetch(`${apiBase}/health`);
      if (res.ok) {
        setHealth(await res.json());
      }
    } catch {
      // Keep previous health state
    }
  }

  async function refreshAlerts() {
    try {
      const res = await fetch(`${apiBase}/alerts/history`);
      if (res.ok) {
        const data = await res.json();
        setAlertHistory(Array.isArray(data.alerts) ? data.alerts : []);
        if (data.channels) setAlertChannels(data.channels);
        if (data.config) setAlertConfig(data.config);
      }
    } catch {
      // Keep previous alerts
    }
  }

  async function handleSendTestAlert() {
    setError(null);
    setAlertStatus(null);
    try {
      const res = await fetch(
        `${apiBase}/alerts/test?symbol=${encodeURIComponent(symbol)}`,
        { method: "POST" }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail ?? `Test alert failed (${res.status})`);
      }
      setAlertStatus(`Test alert dispatched for ${symbol}`);
      await refreshAlerts();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Test alert failed");
    }
  }

  async function handleSyncLiveFeed() {
    setSyncingFeed(true);
    setError(null);
    try {
      const res = await fetch(`${apiBase}/market-data/feed/run-once`, { method: "POST" });
      const body: FeedRunResponse = await res.json().catch(() => ({
        started_at: "",
        completed_at: "",
        ingested_by_sub: {},
        errors: ["Invalid response from feed runner"],
      }));
      if (!res.ok) {
        throw new Error(`Feed sync failed (${res.status})`);
      }
      const total = Object.values(body.ingested_by_sub ?? {}).reduce((a, b) => a + b, 0);
      setFeedStatus(
        body.errors.length > 0
          ? `Synced ${total} candles with ${body.errors.length} error(s)`
          : `Synced ${total} live candles cleanly`
      );
      await loadIntelligence(symbol, timeframe);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to sync live market feed");
    } finally {
      setSyncingFeed(false);
    }
  }

  async function refreshActiveSignals() {
    try {
      const res = await fetch(`${apiBase}/signals/active`);
      if (res.ok) {
        const data = await res.json();
        setActiveSignals(Array.isArray(data.signals) ? data.signals : []);
      }
    } catch {
      // Keep existing list if active signals request fails
    }
  }

  async function loadIntelligence(sym: string, tf: string) {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(
        `${apiBase}/intelligence/${encodeURIComponent(sym)}/${encodeURIComponent(tf)}`
      );
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail ?? `Request failed (${res.status})`);
      }
      const data: IntelligenceResponse = await res.json();
      setIntel(data);
      const levels = deriveOrderLevels(data.latest_close, data.atr_14, orderDirection);
      if (levels) {
        setOrderPrice(levels.price);
        setOrderStopLoss(levels.sl);
        setOrderTakeProfit(levels.tp);
      }
    } catch (err) {
      setIntel(null);
      setError(err instanceof Error ? err.message : "Failed to load market intelligence");
    } finally {
      setLoading(false);
    }
  }

  async function handleRunSignalScan() {
    setError(null);
    const priceNum = intel?.latest_close
      ? Number(intel.latest_close)
      : intel?.range_high
        ? Number(intel.range_high)
        : Number(orderPrice);
    try {
      const res = await fetch(`${apiBase}/signals/scan`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol,
          timeframes: [timeframe, "1h", "4h"],
          setup_timeframe: timeframe,
          current_price: Number.isFinite(priceNum) && priceNum > 0 ? priceNum : undefined,
          account_equity_quote: equity,
          risk_per_trade_pct: riskPct,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail ?? `Signal scan failed (${res.status})`);
      }
      setScanResult(body);
      await refreshActiveSignals();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Signal scan failed");
    }
  }

  async function handleScanAndNotify() {
    setError(null);
    setAlertStatus(null);
    try {
      const res = await fetch(`${apiBase}/alerts/scan-and-notify`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol,
          timeframes: [timeframe, "1h", "4h"],
          setup_timeframe: timeframe,
          account_equity_quote: equity,
          risk_per_trade_pct: riskPct,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail ?? `Personal alert scan failed (${res.status})`);
      }
      setAlertStatus(
        body.dispatched
          ? `Alert dispatched: ${body.symbol} ${String(body.direction).toUpperCase()}`
          : "Evaluated — no qualifying high-score setup to alert"
      );
      await refreshAlerts();
      await refreshActiveSignals();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Personal alert scan failed");
    }
  }

  async function handleRunBacktest() {
    setError(null);
    try {
      const res = await fetch(`${apiBase}/backtest/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol,
          timeframe,
          initial_equity: equity,
          risk_per_trade_pct: riskPct,
          fee_bps: "5.5",
          slippage_bps: "2.0",
          strategy_mode: backtestStrategy,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail ?? `Backtest failed (${res.status})`);
      }
      setBacktestResult(body);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Backtest failed");
    }
  }

  async function handleSubmitPaperOrder(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    const idemKey = `paper-${symbol}-${orderCounter}-${Date.now()}`;
    try {
      const res = await fetch(`${apiBase}/execution/paper-order`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          idempotency_key: idemKey,
          signal_id: scanResult?.signal_id ?? `manual-sig-${orderCounter}`,
          symbol,
          direction: orderDirection,
          order_type: "market",
          quantity: orderQty,
          price: orderPrice,
          stop_loss: orderStopLoss,
          take_profit: orderTakeProfit || null,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail ?? `Paper order failed (${res.status})`);
      }
      setOrderResult(body);
      setOrderCounter((c) => c + 1);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Paper order execution failed");
    }
  }

  useEffect(() => {
    setOrderPrice("");
    setOrderStopLoss("");
    setOrderTakeProfit("");
    setOrderResult(null);
    setScanResult(null);
    setBacktestResult(null);
    setAlertStatus(null);
  }, [symbol]);

  useEffect(() => {
    if (!intel) return;
    const levels = deriveOrderLevels(intel.latest_close, intel.atr_14, orderDirection);
    if (levels) {
      setOrderPrice(levels.price);
      setOrderStopLoss(levels.sl);
      setOrderTakeProfit(levels.tp);
    }
  }, [orderDirection]);

  useEffect(() => {
    refreshHealth();
    loadIntelligence(symbol, timeframe);
    refreshActiveSignals();
    refreshAlerts();
  }, [symbol, timeframe]);

  return (
    <main className="min-h-screen bg-slate-950 text-slate-100 p-6 font-mono">
      <header className="flex flex-wrap items-center justify-between border-b border-slate-800 pb-4 mb-6 gap-4">
        <div>
          <div className="flex items-center gap-3">
            <h1 className="text-xl font-semibold tracking-wider text-emerald-400">AEGIS TERMINAL</h1>
            {health && (
              <span className="text-[11px] bg-slate-900 border border-slate-700 rounded px-2 py-0.5 text-slate-300">
                MODE: {health.mode.toUpperCase()} | PG: {health.postgres_configured ? "ON" : "OFF"} | REDIS:{" "}
                {health.redis_configured ? "ON" : "OFF"}
              </span>
            )}
          </div>
          <p className="text-xs text-slate-400">
            Single-Operator Live Signal Alerts, Market Intelligence, Backtest &amp; Manual Trade Execution
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <button
            onClick={handleSyncLiveFeed}
            disabled={syncingFeed}
            className="bg-sky-600 hover:bg-sky-500 disabled:opacity-60 text-slate-950 font-semibold px-3 py-1.5 rounded text-sm"
          >
            {syncingFeed ? "Syncing..." : "Sync Live Feed"}
          </button>
          <select
            aria-label="Symbol"
            value={symbol}
            onChange={(e) => setSymbol(e.target.value)}
            className="bg-slate-900 border border-slate-700 rounded px-3 py-1.5 text-sm"
          >
            <option value="BTCUSDT">BTCUSDT</option>
            <option value="ETHUSDT">ETHUSDT</option>
            <option value="SOLUSDT">SOLUSDT</option>
            <option value="XRPUSDT">XRPUSDT</option>
            <option value="DOGEUSDT">DOGEUSDT</option>
          </select>

          <select
            aria-label="Timeframe"
            value={timeframe}
            onChange={(e) => setTimeframe(e.target.value)}
            className="bg-slate-900 border border-slate-700 rounded px-3 py-1.5 text-sm"
          >
            <option value="5m">5m</option>
            <option value="15m">15m</option>
            <option value="1h">1h</option>
            <option value="4h">4h</option>
            <option value="1d">1d</option>
            <option value="1w">1w</option>
            <option value="1M">1M</option>
          </select>

          <input
            aria-label="Account Equity"
            type="text"
            value={equity}
            onChange={(e) => setEquity(e.target.value)}
            className="bg-slate-900 border border-slate-700 rounded px-2.5 py-1.5 text-sm w-28"
          />

          <input
            aria-label="Risk Percent"
            type="text"
            value={riskPct}
            onChange={(e) => setRiskPct(e.target.value)}
            className="bg-slate-900 border border-slate-700 rounded px-2.5 py-1.5 text-sm w-20"
          />

          <button
            onClick={() => loadIntelligence(symbol, timeframe)}
            className="bg-emerald-600 hover:bg-emerald-500 text-slate-950 font-semibold px-3 py-1.5 rounded text-sm"
          >
            Refresh
          </button>
        </div>
      </header>

      {loading && <div className="text-sm text-slate-400 mb-4">Loading market intelligence...</div>}

      {feedStatus && (
        <div className="border border-sky-800/60 bg-sky-950/30 text-sky-200 rounded px-4 py-2 text-xs mb-4">
          {feedStatus}
        </div>
      )}

      {error && (
        <div className="border border-amber-700/60 bg-amber-950/30 text-amber-200 rounded p-4 text-sm mb-6">
          {error}
        </div>
      )}

      {intel && (
        <section className="grid grid-cols-1 md:grid-cols-4 gap-4 mb-6">
          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">
              TREND &amp; ZONE {intel.provider ? `(${intel.provider.toUpperCase()})` : ""}
            </div>
            <div className="text-lg font-semibold mt-1 uppercase">{intel.trend}</div>
            <div className="text-xs text-slate-400 mt-1">
              Zone: {intel.price_zone}
              {intel.latest_close ? ` | Close: ${formatNumber(intel.latest_close)}` : ""}
            </div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">RANGE BOUNDS</div>
            <div className="text-sm mt-1">High: {formatNumber(intel.range_high)}</div>
            <div className="text-sm mt-1">Low: {formatNumber(intel.range_low)}</div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">VOLATILITY &amp; MOMENTUM</div>
            <div className="text-sm mt-1">ATR(14): {formatNumber(intel.atr_14)}</div>
            <div className="text-sm mt-1">RSI(14): {formatNumber(intel.rsi_14, 2)}</div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">LIQUIDITY &amp; STRUCTURE</div>
            <div className="text-sm mt-1">Sweeps: {intel.recent_sweeps}</div>
            <div className="text-sm mt-1">BOS/CHOCH/MSS: {intel.structure_events}</div>
          </div>
        </section>
      )}

      <section className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="bg-slate-900 border border-slate-800 rounded p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-emerald-400">SIGNAL SCANNER &amp; ALERTS</h2>
            <div className="flex gap-1.5">
              <button
                onClick={handleRunSignalScan}
                className="bg-slate-800 hover:bg-slate-700 border border-slate-600 px-2 py-1 rounded text-xs"
              >
                Scan MTF
              </button>
              <button
                onClick={handleScanAndNotify}
                className="bg-emerald-700 hover:bg-emerald-600 text-slate-950 font-semibold px-2 py-1 rounded text-xs"
              >
                Scan &amp; Alert
              </button>
              <button
                onClick={handleSendTestAlert}
                className="bg-slate-800 hover:bg-slate-700 border border-emerald-700/60 text-emerald-300 px-2 py-1 rounded text-xs"
              >
                Test Alert
              </button>
            </div>
          </div>

          {alertChannels && (
            <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-400">
              <span>TG: {alertChannels.telegram_configured ? "ON" : "OFF"}</span>
              <span>|</span>
              <span>DISCORD: {alertChannels.discord_configured ? "ON" : "OFF"}</span>
              <span>|</span>
              <span>WEBHOOK: {alertChannels.webhook_configured ? "ON" : "OFF"}</span>
              {alertConfig && (
                <>
                  <span>|</span>
                  <span>
                    Score≥{alertConfig.min_quality_score} RR≥{alertConfig.min_rr_tp1} CD:{alertConfig.cooldown_minutes}m Cap:{alertConfig.max_daily_alerts}/d
                  </span>
                </>
              )}
            </div>
          )}

          {alertStatus && (
            <div className="text-xs bg-emerald-950/30 border border-emerald-800/60 text-emerald-200 rounded p-2">
              {alertStatus}
            </div>
          )}

          {scanResult && (
            <div className="text-xs bg-slate-950 border border-slate-800 rounded p-3 space-y-1">
              <div>Generated: {String(scanResult.generated)}</div>
              {scanResult.generated ? (
                <>
                  <div>Direction: {scanResult.direction?.toUpperCase()}</div>
                  <div>Entry: {scanResult.entry_price} | SL: {scanResult.stop_loss}</div>
                  <div>TP1: {scanResult.tp1} | Qty: {scanResult.quantity}</div>
                  <div>Score: {scanResult.quality_score}</div>
                </>
              ) : (
                <div>
                  Reason: {scanResult.rejection_code ?? "No setup"} — {scanResult.rejection_reason ?? ""}
                </div>
              )}
            </div>
          )}

          <div className="text-xs text-slate-400 pt-2">
            Active Tracked Signals: {activeSignals.length} | Personal Alerts: {alertHistory.length}
          </div>
          <div className="space-y-1 max-h-40 overflow-y-auto text-xs">
            {activeSignals.map((s) => (
              <div key={s.signal_id} className="bg-slate-950 border border-slate-800 rounded p-2">
                {s.symbol} {s.direction.toUpperCase()} [{s.status}] @ {s.entry_price}
              </div>
            ))}
            {alertHistory.map((a) => (
              <div key={`${a.signal_id}-${a.dispatched_at}`} className="bg-emerald-950/20 border border-emerald-900/50 rounded p-2 whitespace-pre-line">
                {a.message}
              </div>
            ))}
          </div>
        </div>

        <div className="bg-slate-900 border border-slate-800 rounded p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-emerald-400">CANDLE REPLAY BACKTEST</h2>
            <div className="flex items-center gap-1.5">
              <select
                aria-label="Backtest Strategy"
                value={backtestStrategy}
                onChange={(e) => setBacktestStrategy(e.target.value as "auto" | "reclaim_snapback" | "trend_breakout")}
                className="bg-slate-950 border border-slate-700 rounded px-2 py-1 text-[11px]"
              >
                <option value="auto">Auto (4h 80%+ WR / 1d Trend)</option>
                <option value="reclaim_snapback">Reclaim Snapback (80%+ WR)</option>
                <option value="trend_breakout">Trend Breakout (Runner)</option>
              </select>
              <button
                onClick={handleRunBacktest}
                className="bg-slate-800 hover:bg-slate-700 border border-slate-600 px-3 py-1 rounded text-xs"
              >
                Run Backtest
              </button>
            </div>
          </div>

          {backtestResult ? (
            <div className="text-xs bg-slate-950 border border-slate-800 rounded p-3 space-y-1">
              <div>Total Trades: {backtestResult.total_trades}</div>
              <div>Win Rate: {formatNumber(backtestResult.win_rate_pct, 2)}%</div>
              <div>Profit Factor: {formatNumber(backtestResult.profit_factor, 2)}</div>
              <div>Expectancy: ${formatNumber(backtestResult.expectancy_quote, 2)}</div>
              <div>Avg R-Multiple: {formatNumber(backtestResult.avg_r_multiple, 2)}R</div>
              <div>Max Drawdown: {formatNumber(backtestResult.max_drawdown_pct, 2)}%</div>
              <div>Final Equity: ${formatNumber(backtestResult.final_equity, 2)}</div>
            </div>
          ) : (
            <p className="text-xs text-slate-400">
              Run deterministic candle replay on ingested candles for {symbol} ({timeframe}).
            </p>
          )}
        </div>

        <form onSubmit={handleSubmitPaperOrder} className="bg-slate-900 border border-slate-800 rounded p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-emerald-400">PAPER EXECUTION</h2>
            <button
              type="submit"
              className="bg-emerald-600 hover:bg-emerald-500 text-slate-950 font-semibold px-3 py-1 rounded text-xs"
            >
              Submit Paper Order
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2 text-xs">
            <label className="space-y-1">
              <span className="text-slate-400">Side</span>
              <select
                value={orderDirection}
                onChange={(e) => setOrderDirection(e.target.value as "long" | "short")}
                className="w-full bg-slate-950 border border-slate-700 rounded px-2 py-1"
              >
                <option value="long">LONG</option>
                <option value="short">SHORT</option>
              </select>
            </label>

            <label className="space-y-1">
              <span className="text-slate-400">Quantity</span>
              <input
                type="text"
                value={orderQty}
                onChange={(e) => setOrderQty(e.target.value)}
                className="w-full bg-slate-950 border border-slate-700 rounded px-2 py-1"
              />
            </label>

            <label className="space-y-1">
              <span className="text-slate-400">Price</span>
              <input
                type="text"
                value={orderPrice}
                onChange={(e) => setOrderPrice(e.target.value)}
                className="w-full bg-slate-950 border border-slate-700 rounded px-2 py-1"
              />
            </label>

            <label className="space-y-1">
              <span className="text-slate-400">Stop Loss</span>
              <input
                type="text"
                value={orderStopLoss}
                onChange={(e) => setOrderStopLoss(e.target.value)}
                className="w-full bg-slate-950 border border-slate-700 rounded px-2 py-1"
              />
            </label>

            <label className="space-y-1 col-span-2">
              <span className="text-slate-400">Take Profit (Optional)</span>
              <input
                type="text"
                value={orderTakeProfit}
                onChange={(e) => setOrderTakeProfit(e.target.value)}
                className="w-full bg-slate-950 border border-slate-700 rounded px-2 py-1"
              />
            </label>
          </div>

          {orderResult && (
            <div className="text-xs bg-slate-950 border border-slate-800 rounded p-3 space-y-1">
              <div>Status: {orderResult.status} ({orderResult.mode})</div>
              <div>Filled: {orderResult.filled_quantity} @ {orderResult.fill_price}</div>
              <div>{orderResult.message}</div>
            </div>
          )}
        </form>
      </section>
    </main>
  );
}