-- Portfolio tracker schema. All amounts in USD.

CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    custodian     TEXT,
    tax_treatment TEXT NOT NULL CHECK(tax_treatment IN ('taxable','tax_deferred','tax_free')),
    sort_order    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS instruments (
    id          INTEGER PRIMARY KEY,
    symbol      TEXT NOT NULL UNIQUE,
    name        TEXT,
    asset_class TEXT NOT NULL CHECK(asset_class IN
                  ('equity','treasury','bond','cash','crypto','real_estate','other')),
    -- Legacy default used when an account/instrument sleeve has not been tagged yet.
    horizon     TEXT NOT NULL CHECK(horizon IN ('short','mid','long')),
    auto_price  INTEGER NOT NULL DEFAULT 1,  -- 1 = fetch via yfinance, 0 = enter manually
    sort_order  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS account_instrument_horizons (
    account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    instrument_id INTEGER NOT NULL REFERENCES instruments(id) ON DELETE CASCADE,
    horizon       TEXT NOT NULL CHECK(horizon IN ('short','mid','long')),
    PRIMARY KEY (account_id, instrument_id)
);

-- Events. `amount` is always a positive magnitude; the `type` gives direction.
-- Only 'deposit' and 'withdraw' are external cash flows (used for TWR/IRR).
CREATE TABLE IF NOT EXISTS transactions (
    id            INTEGER PRIMARY KEY,
    date          TEXT NOT NULL,                 -- ISO YYYY-MM-DD
    account_id    INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER REFERENCES instruments(id),
    type          TEXT NOT NULL CHECK(type IN
                    ('buy','sell','deposit','withdraw','dividend','interest','fee')),
    quantity      REAL,
    price         REAL,
    amount        REAL NOT NULL,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_tx_date    ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_id);

-- Optional multi-asset-class composition for an instrument (e.g. target-date funds).
-- When rows exist for an instrument, allocation analytics distribute that instrument's
-- market value across the listed classes by weight; weights are expected to sum to ~100.
CREATE TABLE IF NOT EXISTS instrument_composition (
    instrument_id INTEGER NOT NULL REFERENCES instruments(id) ON DELETE CASCADE,
    asset_class   TEXT NOT NULL CHECK(asset_class IN
                    ('equity','treasury','bond','cash','crypto','real_estate','other')),
    weight_pct    REAL NOT NULL CHECK(weight_pct > 0 AND weight_pct <= 100),
    PRIMARY KEY (instrument_id, asset_class)
);

-- Point-in-time market value per (account, instrument).
CREATE TABLE IF NOT EXISTS snapshots (
    id            INTEGER PRIMARY KEY,
    date          TEXT NOT NULL,
    account_id    INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id INTEGER NOT NULL REFERENCES instruments(id),
    quantity      REAL NOT NULL,
    market_value  REAL NOT NULL,
    UNIQUE(date, account_id, instrument_id)
);
CREATE INDEX IF NOT EXISTS idx_snap_date ON snapshots(date);
