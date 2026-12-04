-- Every trade of a stored combo around its pre-game window (append-only; never updated or deleted), read from
-- Kalshi's public trade feed by ticker. multisport_kalshi_combos keeps one sampled trade per combo; this keeps
-- them all, so prices can be studied by time before the game, by size and by taker side.
CREATE TABLE IF NOT EXISTS multisport_kalshi_combo_trades (
    trade_id      TEXT PRIMARY KEY,
    ticker        TEXT NOT NULL,
    created_time  TIMESTAMPTZ NOT NULL,
    yes_price     NUMERIC NOT NULL,             -- dollars paid per Yes contract
    count         NUMERIC NOT NULL,             -- contracts
    taker_side    TEXT,                         -- yes / no
    collected_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_kalshi_combo_trades_ticker ON multisport_kalshi_combo_trades (ticker, created_time);

-- trades_through: trades up to this time are in multisport_kalshi_combo_trades (NULL = not read yet).
-- leg_quote_age_min: age in minutes, at the sampled trade, of the oldest leg quote used for the leg products.
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS trades_through TIMESTAMPTZ;
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS leg_quote_age_min NUMERIC;
CREATE INDEX IF NOT EXISTS idx_kalshi_combos_no_trades ON multisport_kalshi_combos (trade_time) WHERE trades_through IS NULL;
