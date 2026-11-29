-- Leg-pair model's chance that a combo hits (see prop_analysis/leg_pairs.py), fitted only on games that had
-- finished before pair_fit_through. NULL pair_prob with a pair_fit_through = a leg kind the model does not cover.
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS pair_prob NUMERIC;
ALTER TABLE multisport_kalshi_combos ADD COLUMN IF NOT EXISTS pair_fit_through TIMESTAMPTZ;
