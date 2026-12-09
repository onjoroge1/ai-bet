-- Shadow scoring: candidate models are scored on every upcoming game and graded
-- against the closing line and the result, without ever being published.
-- The published model falls back to the market whenever training finds no edge,
-- which leaves nothing to score; these tables keep a daily forward test running.

-- One row per shadow training run (kept, never overwritten).
CREATE TABLE IF NOT EXISTS multisport_shadow_models (
    id          BIGSERIAL PRIMARY KEY,
    sport_key   TEXT        NOT NULL,
    family      TEXT        NOT NULL,          -- 'anchored_lgbm'
    trained_at  TIMESTAMPTZ NOT NULL,
    model_text  TEXT        NOT NULL,
    features    JSONB       NOT NULL,
    metadata    JSONB       NOT NULL,          -- candidates, n_samples, walk-forward backtest
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_mssm_sport_trained ON multisport_shadow_models (sport_key, trained_at DESC);

-- One row per (game, candidate). The first look is locked; the last look is
-- refreshed until the game starts.
CREATE TABLE IF NOT EXISTS multisport_shadow_picks (
    id                BIGSERIAL PRIMARY KEY,
    sport_key         VARCHAR(64)  NOT NULL,
    event_id          VARCHAR(100) NOT NULL,
    candidate         VARCHAR(64)  NOT NULL,
    home_team         VARCHAR(120) NOT NULL,
    away_team         VARCHAR(120) NOT NULL,
    commence_time     TIMESTAMPTZ  NOT NULL,
    first_model_id    BIGINT,                  -- multisport_shadow_models.id behind the first look
    first_scored_at   TIMESTAMPTZ  NOT NULL,
    market_home_first NUMERIC(6,4) NOT NULL,   -- de-vigged consensus at the first look
    model_home_first  NUMERIC(6,4) NOT NULL,
    last_model_id     BIGINT,
    last_scored_at    TIMESTAMPTZ  NOT NULL,
    market_home_last  NUMERIC(6,4) NOT NULL,
    model_home_last   NUMERIC(6,4) NOT NULL,
    n_scores          INTEGER      NOT NULL DEFAULT 1,
    -- settlement
    closing_home_prob NUMERIC(6,4),
    closing_method    VARCHAR(32),             -- 'last_pre_commence' | 'latest_available'
    closing_ts        TIMESTAMPTZ,
    result            CHAR(1),                 -- 'H' | 'A'
    settled_at        TIMESTAMPTZ,
    UNIQUE (sport_key, event_id, candidate)
);
CREATE INDEX IF NOT EXISTS ix_mssp_unsettled ON multisport_shadow_picks (sport_key, commence_time) WHERE settled_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_mssp_settled ON multisport_shadow_picks (sport_key, candidate, settled_at DESC);
