// frontend/src/app/page.tsx
"use client";

import React, { useEffect, useState } from "react";

type IntelligenceResponse = {
  symbol: string;
  timeframe: string;
  as_of: string;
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

export default function AegisTerminalPage() {
  const [symbol, setSymbol] = useState("BTCUSDT");
  const [timeframe, setTimeframe] = useState("15m");
  const [intel, setIntel] = useState<IntelligenceResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const apiBase = process.env.NEXT_PUBLIC_AEGIS_API_URL ?? "http://localhost:8000";

  async function loadIntelligence(sym: string, tf: string) {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${apiBase}/intelligence/${encodeURIComponent(sym)}/${encodeURIComponent(tf)}`);
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail ?? `Request failed (${res.status})`);
      }
      const data: IntelligenceResponse = await res.json();
      setIntel(data);
    } catch (err) {
      setIntel(null);
      setError(err instanceof Error ? err.message : "Failed to load market intelligence");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadIntelligence(symbol, timeframe);
  }, [symbol, timeframe]);

  return (
    <main className="min-h-screen bg-slate-950 text-slate-100 p-6 font-mono">
      <header className="flex flex-wrap items-center justify-between border-b border-slate-800 pb-4 mb-6 gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-wider text-emerald-400">AEGIS TERMINAL</h1>
          <p className="text-xs text-slate-400">Independent Multi-Market Trading Intelligence (Paper / Read-Only)</p>
        </div>

        <div className="flex items-center gap-3">
          <select
            aria-label="Symbol"
            value={symbol}
            onChange={(e) => setSymbol(e.target.value)}
            className="bg-slate-900 border border-slate-700 rounded px-3 py-1.5 text-sm"
          >
            <option value="BTCUSDT">BTCUSDT</option>
            <option value="ETHUSDT">ETHUSDT</option>
            <option value="SOLUSDT">SOLUSDT</option>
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
          </select>

          <button
            onClick={() => loadIntelligence(symbol, timeframe)}
            className="bg-emerald-600 hover:bg-emerald-500 text-slate-950 font-semibold px-3 py-1.5 rounded text-sm"
          >
            Refresh
          </button>
        </div>
      </header>

      {loading && <div className="text-sm text-slate-400">Loading market intelligence...</div>}

      {error && (
        <div className="border border-amber-700/60 bg-amber-950/30 text-amber-200 rounded p-4 text-sm">
          {error}
        </div>
      )}

      {intel && !loading && (
        <section className="grid grid-cols-1 md:grid-cols-4 gap-4">
          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">TREND & ZONE</div>
            <div className="text-lg font-semibold mt-1 uppercase">{intel.trend}</div>
            <div className="text-xs text-slate-400 mt-1">Zone: {intel.price_zone}</div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">RANGE BOUNDS</div>
            <div className="text-sm mt-1">High: {intel.range_high ?? "—"}</div>
            <div className="text-sm mt-1">Low: {intel.range_low ?? "—"}</div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">VOLATILITY & MOMENTUM</div>
            <div className="text-sm mt-1">ATR(14): {intel.atr_14 ?? "—"}</div>
            <div className="text-sm mt-1">RSI(14): {intel.rsi_14 ?? "—"}</div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded p-4">
            <div className="text-xs text-slate-400">LIQUIDITY & STRUCTURE</div>
            <div className="text-sm mt-1">Sweeps: {intel.recent_sweeps}</div>
            <div className="text-sm mt-1">BOS/CHOCH/MSS: {intel.structure_events}</div>
          </div>
        </section>
      )}
    </main>
  );
}