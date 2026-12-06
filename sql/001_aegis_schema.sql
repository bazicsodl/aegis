-- sql/001_aegis_schema.sql
CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE IF NOT EXISTS market_candles (
    provider TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    open_time TIMESTAMPTZ NOT NULL,
    close_time TIMESTAMPTZ NOT NULL,
    open NUMERIC(28, 10) NOT NULL,
    high NUMERIC(28, 10) NOT NULL,
    low NUMERIC(28, 10) NOT NULL,
    close NUMERIC(28, 10) NOT NULL,
    volume NUMERIC(28, 10) NOT NULL,
    quote_volume NUMERIC(28, 10),
    is_closed BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (provider, symbol, timeframe, open_time)
);

SELECT create_hypertable(
    'market_candles',
    by_range('open_time'),
    if_not_exists => TRUE,
    migrate_data => TRUE
);

CREATE INDEX IF NOT EXISTS idx_market_candles_lookup
    ON market_candles (provider, symbol, timeframe, open_time DESC);

CREATE TABLE IF NOT EXISTS execution_audit_log (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    signal_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    filled_quantity NUMERIC(28, 10) NOT NULL,
    fill_price NUMERIC(28, 10) NOT NULL,
    message TEXT NOT NULL,
    executed_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_execution_audit_signal
    ON execution_audit_log (signal_id, executed_at DESC);

CREATE TABLE IF NOT EXISTS signal_lifecycle_events (
    id BIGSERIAL PRIMARY KEY,
    signal_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    reason TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_signal_lifecycle_signal_time
    ON signal_lifecycle_events (signal_id, occurred_at ASC);