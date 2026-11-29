-- Kalshi combos (multivariate markets) that traded: legs, last traded price, result, and the legs' own
-- prices when the combo was created. Research only (paper): is a combo priced above or below its legs?
CREATE TABLE IF NOT EXISTS multisport_kalshi_combos (
    ticker             TEXT PRIMARY KEY,
    collection_ticker  TEXT,
    n_legs             INT NOT NULL,
    legs               TEXT[] NOT NULL,          -- 'MARKET_TICKER|yes' or '|no', in Kalshi's order
    sports             TEXT[] NOT NULL,          -- e.g. {nba}, {nba,nfl}
    n_games            INT NOT NULL,             -- distinct games across the legs
    repeat_player_legs INT NOT NULL,             -- player legs beyond the first for the same player and game
    created_time       TIMESTAMPTZ,
    close_time         TIMESTAMPTZ,
    settled_at         TIMESTAMPTZ,
    last_price         NUMERIC,                  -- last traded Yes price (dollars)
    volume             NUMERIC,
    result             TEXT,                     -- yes / no / scalar (a leg settled at a fair price)
    settlement_value   NUMERIC,
    legs_quoted        INT NOT NULL DEFAULT 0,   -- legs with one of our Kalshi quotes shortly before created_time
    leg_mid_product    NUMERIC,                  -- product of leg mid prices (NULL unless every leg was quoted)
    leg_ask_product    NUMERIC,                  -- product of the prices to buy each leg separately
    collected_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_kalshi_combos_close ON multisport_kalshi_combos (close_time);
