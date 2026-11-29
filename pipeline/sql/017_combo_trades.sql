-- A sampled trade of the combo (price actually paid, when, size, taker side), read from Kalshi's public
-- trade feed shortly before NBA/NFL games start. Leg prices of such rows are taken at trade_time.
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS trade_price NUMERIC;
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS trade_time TIMESTAMPTZ;
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS trade_count NUMERIC;
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS taker_side TEXT;
CREATE INDEX IF NOT EXISTS idx_kalshi_combos_unsettled ON multisport_kalshi_combos (close_time) WHERE result IS NULL;
