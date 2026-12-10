-- Paper combo tickets: several ticket rules are written every day, unpublished,
-- and graded against their fair price, the closing line and the result.
-- One row per (US/Eastern day, variant); rows are locked when written.
CREATE TABLE IF NOT EXISTS multisport_shadow_tickets (
    id                BIGSERIAL PRIMARY KEY,
    ticket_date       DATE         NOT NULL,       -- US/Eastern day of the games
    variant           VARCHAR(64)  NOT NULL,       -- e.g. 'top3_consensus', 'top2_best_book'
    n_legs            INTEGER      NOT NULL,
    legs              JSONB        NOT NULL,       -- [{event_id, sport_key, pick, side, fair_prob, odds, commence_time}]
    book              VARCHAR(64),                 -- single book the ticket is priced at; NULL = consensus prices
    price             NUMERIC(10,4) NOT NULL,      -- product of the leg odds
    fair_prob         NUMERIC(8,6) NOT NULL,       -- product of de-vigged consensus probabilities (legs independent)
    cost              NUMERIC(8,4) NOT NULL,       -- price * fair_prob - 1: expected return per unit when written
    built_at          TIMESTAMPTZ  NOT NULL,
    first_start       TIMESTAMPTZ  NOT NULL,
    -- settlement
    closing_fair_prob NUMERIC(8,6),                -- same product at each leg's closing line
    clv               NUMERIC(8,4),                -- price * closing_fair_prob - 1
    legs_won          INTEGER,
    won               BOOLEAN,
    pnl_1u            NUMERIC(10,4),
    settled_at        TIMESTAMPTZ,
    UNIQUE (ticket_date, variant)
);
CREATE INDEX IF NOT EXISTS ix_msst_unsettled ON multisport_shadow_tickets (ticket_date) WHERE settled_at IS NULL;
