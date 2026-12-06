-- sql/001_market_data_schema.sql
CREATE TABLE IF NOT EXISTS instruments (
    provider        TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    base_asset      TEXT NOT NULL,
    quote_asset     TEXT NOT NULL,
    asset_class     TEXT NOT NULL DEFAULT 'crypto',
    market_type     TEXT NOT NULL DEFAULT 'perpetual',
    tick_size       NUMERIC(24, 12) NOT NULL,
    qty_step        NUMERIC(24, 12) NOT NULL,
    min_qty         NUMERIC(24, 12) NOT NULL,
    min_notional    NUMERIC(24, 12) NOT NULL,
    maker_fee_bps   NUMERIC(10, 4) NOT NULL DEFAULT 2.0,
    taker_fee_bps   NUMERIC(10, 4) NOT NULL DEFAULT 5.5,
    max_leverage    NUMERIC(10, 2) NOT NULL DEFAULT 1.0,
    is_24_7         BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (provider, symbol, market_type)
);

CREATE TABLE IF NOT EXISTS candles (
    provider        TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    timeframe       TEXT NOT NULL,
    open_time       TIMESTAMPTZ NOT NULL,
    close_time      TIMESTAMPTZ NOT NULL,
    open            NUMERIC(24, 12) NOT NULL,
    high            NUMERIC(24, 12) NOT NULL,
    low             NUMERIC(24, 12) NOT NULL,
    close           NUMERIC(24, 12) NOT NULL,
    volume          NUMERIC(28, 12) NOT NULL,
    quote_volume    NUMERIC(28, 12),
    funding_rate    NUMERIC(18, 10),
    open_interest   NUMERIC(28, 12),
    is_closed       BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (provider, symbol, timeframe, open_time)
);

CREATE INDEX IF NOT EXISTS idx_candles_lookup
    ON candles (provider, symbol, timeframe, open_time DESC);