# Snapbet multisport pipeline (NFL · NBA · NCAAB)

Batch jobs that replace the retired Replit backend for 2-way US sports:

```
The Odds API ──collect──▶ multisport_fixtures / multisport_odds_snapshots
             ──results──▶ multisport_match_results (+ fixture scores/outcome)
                 sync  ──▶ multisport_training (label + 46 leak-safe features)
                 train ──▶ multisport_models (source of truth) + models/<sport_key>/ (local cache)
               predict ──▶ "MultisportMatch" (the Prisma table the Next.js app reads)
                settle ──▶ "MultisportMatch".finalResult
```

Everything writes to the **frontend's Postgres** (`DATABASE_URL`). The six
`multisport_*` tables are created by `sql/001_multisport_tables.sql` and are not
managed by Prisma; `"MultisportMatch"` is Prisma's and is written with plain SQL.

## Run locally

```bash
cd pipeline
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

# Secrets: the process env wins; otherwise pipeline/.env, then the app's ../.env.local and ../.env
# are read (all gitignored). DATABASE_URL_UNPOOLED is preferred over DATABASE_URL, and Prisma-only
# query params (pgbouncer=, connection_limit=) are stripped, so the app's Neon URLs work as-is.
# The app's env files have no ODDS_API_KEY: put it in pipeline/.env (ODDS_API_KEY=...).
export PIPELINE_SPORTS="americanfootball_nfl,basketball_nba,icehockey_nhl"   # default; add basketball_ncaab to opt in

snapbet-pipeline migrate      # create tables (idempotent; every command also runs it)
snapbet-pipeline collect      # odds snapshot for in-season sports
snapbet-pipeline kalshi       # Kalshi game-winner prices (public API, no key, no credits)
snapbet-pipeline results      # finished scores from ESPN (free, last 3 ET days); --days N / --odds-api-scores use the paid /scores
snapbet-pipeline sync         # finished games -> training rows + features
snapbet-pipeline train        # trains only when the policy says so; --force to override, --dry-run to ask
snapbet-pipeline predict      # upcoming slate -> MultisportMatch (cold start = market only, model null)
snapbet-pipeline settle       # copy finals onto MultisportMatch rows
snapbet-pipeline run          # collect + results + sync + predict + settle (what the hourly cron does)
snapbet-pipeline status       # counts, last snapshot, model present, train-policy verdict per sport
```

Add `-v` for debug logging. Each job writes a row to `multisport_pipeline_runs`.

## Training policy (automated)

`train` retrains a sport when **either**: at least `MIN_NEW_GAMES` (20) new
finished games landed since the last train, **or** the model is older than
`MAX_MODEL_AGE_DAYS` (7), **or** the stored model predates the market-anchored
trainer. It refuses to train below `min_train_samples` (NFL 120, NBA/NCAAB 150).
Every trained model is written to the `multisport_models` table (`sql/003`), which
`predict` and `status` load from; `models/<sport_key>/` is a local cache and the
fallback when no row exists. The nightly workflow still commits that folder.

### Model: market-anchored LightGBM

Every game starts at `logit(consensus home probability)` (LightGBM `init_score`)
and the booster learns only a small, heavily regularised correction (4 leaves,
depth 2, L2 = 10) on the 34 features whose training and live distributions match
(`features.MODEL_FEATURE_NAMES`; line-movement, snapshot-count and time-to-game
features are excluded because imported games have one snapshot and finished games
have no time to kickoff). The number of correction rounds is chosen by an inner
temporal CV from `ANCHOR_ROUND_CANDIDATES`; a correction is kept only if it beats
"market only" by ≥ `ANCHOR_MIN_INNER_GAIN` (0.002) log loss per game. With
**0 rounds the model is the market**, and `predict` publishes such a sport like cold
start (`model = null`, mode `market_only_model_adds_nothing`) so a favourite is
never relabelled as a model pick.

Why: a backtest on 729 imported games (Nov 2026) found the previous unanchored
46-feature model 0.01–0.03 log loss *worse* than the market in every sport while
flagging a value bet on ~45 of 47 games. Larger corrections made log loss worse
still: at a few hundred games there is no reliable signal beyond the closing line.

### Honesty gate

Every trained model carries `metadata.edge_gate`, computed on **nested** temporal
out-of-fold predictions (the round count is chosen inside each outer training
fold, so the gate never grades its own selection) against the de-vigged market
probability on the same games. `edge_validated` becomes true only with n ≥ 100,
a log-loss gain ≥ `EDGE_GATE_MIN_LOGLOSS_GAIN` (0.005) **and** a Brier score no
worse than the market's. Accuracy vs "pick the favourite" is still reported
(`model_acc`, `favorite_acc`, `delta`) but decides nothing. The published
`model_track_record.edge_validated` is read from this; nothing can set it by hand.

### Value bets

`value.value_bet` is emitted **only when `edge_validated` is true** (otherwise
`value.gated` says why). The model must beat the de-vigged consensus by
`VALUE_MIN_EDGE` (3pp) and show positive EV at the **consensus** price; the best
single-book price is then reported as where to take it. Selecting on the best
book alone made nearly every game "value", because the best of ~10 noisy quotes
almost always beats the average. The ledger keeps every bet it was given, but
value-bet ROI and CLV in the track record count only bets placed while the gate
had passed (`edge_validated_at_bet`), i.e. bets the site actually offered.

## Cold start

With an empty database the site shows market odds and de-vigged probabilities
with `model = null`, and models appear once `min_train_samples` games have
finished. Live collection alone takes ~3 weeks for NBA/NHL and ~9 for NFL, so
seed history with `import-odds-api-history` (below), or `import-csv` when you
only have a results file.

## Past seasons: `import-odds-api-history`

Real Odds API events with **every bookmaker**, stored exactly like live
collection, plus final scores from ESPN's public scoreboard (The Odds API
`/scores` only reaches back 3 days). Needs a plan with historical access.

```bash
snapbet-pipeline import-odds-api-history --sports basketball_nba --from 2025-12-01 --to 2026-03-19 \
    --cache-dir ~/snapbet-history-cache --dry-run            # ESPN only: games found + estimated credits
snapbet-pipeline import-odds-api-history --sports basketball_nba --from 2025-12-01 --to 2026-03-19 \
    --cache-dir ~/snapbet-history-cache --max-credits 3300 --supersede-csv
snapbet-pipeline sync --sports basketball_nba && snapbet-pipeline train --sports basketball_nba --force
```

- One historical snapshot per `--offsets` hour (default `1`) before each day's **first** kickoff; events
  already started at the snapshot time are dropped, so no in-play price is ever stored. `--offsets 24,1`
  adds an earlier snapshot and gives the line-movement features real values (twice the credits).
- Cost: 10 credits × markets × regions per snapshot = **30 per game day** with the default markets.
  `--max-credits` stops before the cap; `--cache-dir` keeps every raw response so re-runs cost nothing.
- `--supersede-csv` deletes `csv-` rows imported earlier for the same games (same teams, kickoff within
  36h) from every pipeline table, so no game is counted twice.
- ESPN team labels go through `teams.canonical_team`; unknown labels (all-star teams) are listed in
  `unmapped_teams` and skipped. ESPN games with no matching Odds API event are counted as `unmatched`.

## Pick ledger, closing line and CLV

Every `predict` writes `multisport_pick_ledger`: the model pick at **first** publish and the
value bet at the **first** publish that carried one, with the best price available at that moment
(`bet_time_odds`). Later publishes only bump `publish_count`; nothing bet-time is overwritten.
`settle` then records the closing line (last consensus snapshot at or before kickoff, else the latest
available and flagged), the result, whether the pick / value bet won, 1u P&L at the bet-time price, and

```
realized_clv = bet_time_odds × closing_prob_bet − 1
```

Positive CLV = we beat the close. `snapbet-pipeline report` prints the 90-day settled record per sport
(hit rate, value-bet ROI, median CLV, CLV-positive rate). The same numbers fill
`model_track_record.{n_settled, median_clv_90d, track_record}` on every published row, and a sport whose
median CLV is negative over ≥ 50 settled value bets is published as `edge_validated: false` even if its
training gate passed (the CLV veto). The realized CLV is also mirrored into the frontend row's
`predictionData.clv` block.

## Kalshi prices (research)

`snapbet-pipeline kalshi` (also part of `run`, right after `collect`) reads Kalshi's public market
data (no account, no trading, no credits) and stores it in `multisport_kalshi_snapshots`:

| Sport | Kalshi series |
|---|---|
| NFL | game winner, spread, total, team total, 1st half, 1st quarter |
| NBA | game winner, spread, total, team total, 1st half, 1st quarter |
| NHL | game winner, spread (puck line), total, team total, 1st period |
| NCAAB (research) | game winner, spread, total |

To keep storage small it captures only **pre-game** prices for games starting within **24 hours**.
Winner-type markets are captured every run. Spread/total/team-total ladders keep only the
**3 traded lines nearest 50/50** per ladder, every 3 hours, plus every run in the last 2 hours before
the start (the closing price). Each game is linked to its `multisport_fixtures` row (pro teams by
Kalshi code; college teams by name, accepted only when it fits exactly one game); games the books
haven't listed yet are stored unlinked and backfilled later. A Kalshi failure never stops `run`.

## Research sports (collect-only)

`PIPELINE_RESEARCH_SPORTS` (default `basketball_ncaab`; `none` disables) lists sports whose odds,
scores and Kalshi prices are collected but which are **never trained, predicted or published**.
Each costs about 3 Odds API credits per hourly run. An explicit `--sports` list turns research sports off.

## Player props and box scores (research)

* `snapbet-pipeline props` (in `run`): NBA player points, rebounds, assists and threes, and NFL passing, rushing
  and receiving yards, receptions and anytime touchdown, from every US book via The Odds API event-odds endpoint.
  Each game is pulled **once**, in the run that falls 30-90 minutes before start (close to the closing line).
  When runs become rare the window grows to cover a gap as long as the last one (up to 8 h), because a missed game
  is never pulled again.
  Cost: 4 credits per NBA game (~30 a night), 5 per NFL game (~70 a week). Anytime TD "Yes"/"No" is stored as
  Over/Under 0.5. Over and Under are stored in one
  row per book x market x player x line (`multisport_player_props`).
* `snapbet-pipeline prop-flags` (line shopping, paper only): when props are pulled, any book whose price on a
  prop side beats the no-vig **median of the other books at the same line** by 3-25% is stored in
  `multisport_prop_flags` (needs 3+ other books; bigger gaps are treated as wrong lines). The hourly run grades
  NBA flags against box scores; the command lists open flags and the running record (win rate vs expected, ROI).
  This is price comparison, not prediction, and the record is too small to mean anything for weeks.
  Each flag also stores the **fade**: the best opposite-side price at another book in the same pull
  (`fade_book`, `fade_price`, sql/011). The fade wins exactly when the flag loses, and `prop-flags` reports its
  record as `fade_record`. Added 2026-11-18 because the first 65 graded flags won 28% vs 45% fair (fade +25%/bet);
  that sample covered only 30 games, so it is paper-tracked until ~200 graded flags.
* `snapbet-pipeline prop-results` (free, in `run`): every stored prop line, not just flags, summarised per
  game x market x player x line (`multisport_prop_results`, sql/012): no-vig over/under probability across the
  books that priced both sides, best price and book on each side, main-line marker, and the box-score result
  (NBA and NFL). NFL anytime-TD lines are mostly posted Yes-only; those rows have `under_prob` NULL and an
  `over_prob` that is the raw implied probability (book margin included), and calibration lists them separately.
  The command prints calibration by market and probability bucket. Per-book prop rows are
  now kept 400 days before `prune` collapses them (was 30), so a season of book-level prices is available.
* `python research/prop_patterns.py` (free, read-only): fixed questions on graded props - calibration, props in
  winning games (hindsight) vs pregame favourites (bettable), and game-to-game carry-over, with game-clustered
  intervals and an earlier/later date split. Box-score-only carry-over uses the whole season.
* `python research/line_move_check.py` (free, read-only): tests whether the Kalshi-vs-book gap, the move so far or
  the single-book lean predicts where the moneyline closes, per look-ahead bucket.
* `snapbet-pipeline boxscores [--from YYYY-MM-DD --to YYYY-MM-DD]` (in `run`, last 2 ET days by default): ESPN
  player box scores for final NBA games (free): minutes, points, rebounds, assists, 3s, shooting, starter and DNP
  reason (`multisport_player_boxscores`), linked to `multisport_fixtures` when the books listed the game.
  NFL games go to `multisport_nfl_player_stats` (sql/013): passing, rushing and receiving lines, targets, and
  scoring TDs (rush + receiving + return + defensive; passing TDs excluded) for anytime-TD props. ESPN lists only
  players who recorded a stat, so a prop on a player missing from the box score is graded void, not 0.

## Prop analysis (research, paper only)

`snapbet_pipeline/prop_analysis/` answers four questions for every collected prop: how often has this line hit,
under which conditions, what probability do we estimate today, and is the available price favourable after fees.
Admin pages: `/admin/props` (sortable list of every priced line, plus the latest evaluation) and
`/admin/props/<id>` (threshold-vs-probability chart, every quote, hit rates by condition, factors, combos).

* **Sources.** Sportsbook player props (`multisport_player_props`), sportsbook moneyline/spread/total
  (`multisport_odds_snapshots`), and Kalshi game, spread, total, team-total and **player-prop** markets.
  `kalshi-props` collects open Kalshi player props each run (NBA points/rebounds/assists/threes, NFL passing,
  rushing and receiving yards and receptions, NHL goals/points/assists; public API, no credits) and, with
  `--from D`, backfills settled ones plus Kalshi's hourly candles (`quote_source = 'candle_1h'`, the bid/ask at the
  end of each hour, kept for the 12 h before each market closes). Every Kalshi market's ticker, rules text and
  Kalshi's own settlement (including fair-price settlements) are stored in `multisport_kalshi_markets` (sql/014).
  `kalshi-combos` (each run) samples Kalshi combos traded before NBA/NFL games: every 5 minutes within 3 h of a
  start it reads the latest 2000 trades on Kalshi's public trade feed, keeps the combo trades and stores 2-8 leg
  NBA/NFL combos in `multisport_kalshi_combos` (sql/015, 017, 018): legs, the price paid and when, the result
  (filled in later), the product of the legs' own prices from our quotes at that time (NULL when a leg has no
  quote) and the age of the oldest of those quotes (`leg_quote_age_min`). It then reads each stored combo's own
  trades by ticker and keeps every one, up to 3 h after the sampled trade, in `multisport_kalshi_combo_trades`
  (append-only). Nothing is deleted. Rows without `trade_time` came from the settled-market listing, which mostly
  holds combos made during games; the evaluation ignores them.
  `leg-pairs` (daily, in `daily-analysis`) fits how strongly two legs of one game move together, per pair type, from settled
  Kalshi markets (`prop_analysis/leg_pairs.py`), stores each combo's chance under that model in `pair_prob`
  (fitted only on games finished before the combo traded) and saves a `leg_pairs` report. The report uses only
  sampled trade prices and calls a combo pre-game only when every leg maps to a fixture and the trade came before
  the first start. `market`: price paid against hit rate, with the return of buying Yes or No after Kalshi's
  taker fee (7% x price x (1 - price)), by number of legs, with ranges that resample nights. `estimates`: the
  price against the product of leg prices and the pair model on combos with every leg priced.
* **Common record.** The view `multisport_prop_records` gives one row per quote: sport, game, player or team,
  statistic, threshold, direction (Yes = over), source and book, original market id and rules, quote time,
  Yes and No prices (decimal odds, or Kalshi dollars: Yes = ask, No = 1 - bid), displayed probability, result and
  settlement status (settled / void / fair_price / pending). Player stats come from `multisport_prop_actuals`
  (box scores; not in the box score = void). NHL player props settle only through Kalshi (no NHL box scores).
* **Models** (`model.py`). One ridge regression per prop family on what was known before the game (recent and
  season averages, recent minutes or volume, home, rest, opponent allowance, NBA rotation teammates out), turned
  into a full distribution (negative binomial for counts, Poisson for anytime TD, empirical misses for yards) so
  every threshold of a player-game comes from one estimate. Team markets: ridge on both teams' scoring form, with
  normal margin/total/team-points distributions. The uncertainty range is the 5th-95th percentile across 20
  bootstrap refits; it understates real uncertainty.
* **Pricing** (`pricing.py`). EV per $1 at the executable price: books' decimal odds (margin included); Kalshi ask
  plus the taker fee `ceil(0.07 x C x P x (1-P))` per order, spread over a 100-contract order. Break-even
  probability and the worst price that still breaks even are shown next to the displayed probability.
* **Walk-forward** (`prop-analysis --backtest`, also daily in `daily-analysis`). Games on date D are predicted by
  models fit only on games before D; player props at the sportsbook pull time (or 60 min before tip), team
  markets 60 min before tip; quotes recorded at or before that time; teammates out from injury reports seen
  before it. `evaluate.py` reports, per sport and family, log loss/Brier against the market's displayed
  probability at the main line (one row per player-game), error of our mean vs the market line, calibration,
  and returns after fees for fixed strategies (one bet per prop, game-clustered intervals). A strategy counts as
  holding only if it made money in the earlier half of the dates AND the later half's 90% interval is above 0.
  It also checks Kalshi accuracy by time before tip and an NBA injury event study (team price before, 1 h after,
  and at close of a rotation player's Out/Doubtful listing; and teammates' Kalshi points markets).
* **Combos.** Joint probabilities for a player's lines use a Gaussian copula on the model's misses (estimated on
  training games), compared with multiplying the marginals; no combo prices are collected, so no combo EV.
* **Live** (`prop-analysis`, in every `run`): estimates and priced lines for games in the next 36 h, keeping a
  history of each estimate and the market's main-line price per run; lines settle after the game.

## Paper combos of player props: `prop-tickets`

`snapbet-pipeline prop-tickets` (in `run`) writes four unpublished NBA prop tickets a day and grades them in the same
table and report as the game tickets (`ticket-report`): 2 and 3 legs, chosen either by **price** (`props2_price`,
`props3_price`) or by **recent average** (`props2_last10`, `props3_last10`). All legs of a ticket are at one book and
from different games.

* *Price*: a leg qualifies when one book pays at least what the leg is worth, where worth is the average of the no-vig
  median of 3+ other books and Kalshi's mid price at that moment. No Kalshi price, no leg.
* *Recent average*: a leg qualifies when it landed in at least 70% of the player's last 10 games.

Measured on 263 NBA games, Nov 13 - Dec 23, 2026, before this was built: main-line props that had landed in 8+ of the
last 10 games were priced at 54.5%, hit 52.9% and lost 6.9% at the best price (1,747 props, 95% range -11.6% to -2.4%).
Legs with a non-negative price gap were worth 1.5% more than their cost at Kalshi's last price before the start (740
props, 95% range +1.1% to +1.8%); their actual results were +2.6%, inside the noise. About 60 rules and thresholds were
looked at, so treat this as a candidate, not an edge: judge it by `closing_line_value` and the result after 100 tickets.
Random two-leg and three-leg prop combos at one book returned -12.9% and -17.9%.

## Injury reports (research)

`snapbet-pipeline injuries` (part of `run`) stores ESPN's injury reports for NFL/NBA/NHL in
`multisport_injuries` as status history: a row per player x report x status, with
`first_seen`/`last_seen` bumped hourly. A Day-To-Day -> Out change adds a row, so "who was
listed before tip" can be reconstructed later. Free, no key.

## Closing odds and NHL regulation prices

* Closing price: between hourly pulls, `run` re-pulls a published sport on its own when one of its games
  starts within 45 minutes and that game's consensus is 20+ minutes old (`closing.sports_needing_close`,
  logged as job `collect_close`). The last snapshot before the start is then a real closing price
  instead of one taken hours early.
* `snapbet-pipeline regulation` (in `run`): NHL regulation-time 3-way moneyline (home / draw / away after
  60 minutes, Odds API `h2h_3_way`) for each game once, in the run that falls within 60 minutes of puck drop,
  per book plus a de-vigged consensus -> `multisport_regulation_odds`.

## Paper picks: `picks`

`snapbet-pipeline picks [--date YYYY-MM-DD] [--min-prob 0.70] [--max-picks 5] [--out FILE]` ranks every
published sport's favourites on one scale (latest de-vigged consensus, US/Eastern day) and keeps those at
or above `--min-prob`. It never fills slots with weaker games, so NHL appears only when a favourite clears
the same bar. The JSON matches the tracking grader (`picks`, `tickets`, plus `next_best`). Tracking only.

## AI researcher (paper only)

`snapbet-pipeline research` forecasts each game 45-180 minutes before start with Claude Opus 5.5
(`claude-opus-5-5`, medium effort, server-side refusal fallback). It gets a JSON brief from our
tables (book consensus and movement, Kalshi, injury report, schedule fatigue, last 10 results,
head-to-head, NBA rotation averages), up to 4 web searches for late news, and must answer through a
strict `submit_forecast` tool. Rows land in `multisport_ai_forecasts` with the market price at that
moment and the exact brief. `research --dry-run` prints the briefs without calling the API;
`research-score` compares log loss with the market at forecast time and the closing line.

Runs from `.github/workflows/pipeline-ai-research.yml` at :47 each hour and needs the
`ANTHROPIC_API_KEY` repository secret (without it the job is skipped). Expect roughly
$0.15-0.30 per game; `--max-games` caps a run. Nothing here bets or publishes picks.

## Retention: `prune`

**Not scheduled since Dec 2026: nothing is deleted automatically**, so every quote stays available for
modelling. The database grows by roughly 100 MB a day in season as a result. `prune` remains as a manual
command: `snapbet-pipeline prune [--keep-days 7] [--dry-run]`. For games
that started more than `--keep-days` ago it thins **per-bookmaker** odds and **Kalshi** snapshots to:
the opening capture, the closing capture (last before the start), and the first capture in each
6-hour window; in-play per-book rows are dropped. **Consensus rows are never deleted** (training,
features, line-movement and the pick ledger read only those). Pipeline run logs older than 60 days
are dropped. Player props older than 30 days are collapsed into `multisport_player_prop_consensus` (one row per
game x market x player: median line, no-vig over probability, book count, best prices) and the per-book rows
deleted. `--dry-run` reports counts without deleting.

## Cold-start accelerator: `import-csv`

Import last season's finished games (and closing lines, if you have them) so
`train` reaches its minimum on day one instead of weeks from now:

```bash
snapbet-pipeline import-csv --sports americanfootball_nfl --file nfl_2025.csv --source kaggle-nfl-2025 --dry-run
snapbet-pipeline import-csv --sports americanfootball_nfl --file nfl_2025.csv --source kaggle-nfl-2025
snapbet-pipeline sync --sports americanfootball_nfl && snapbet-pipeline train --sports americanfootball_nfl
```

- Columns (case-insensitive, common aliases accepted): `date`, `home_team`, `away_team`, `home_score`,
  `away_score`; optional `home_odds`, `away_odds` (decimal or American), `home_spread`, `total`,
  `spread_home_odds`, `spread_away_odds`, `over_odds`, `under_odds`. Template: `samples/results_template.csv`.
- Team labels are normalised to The Odds API names (`BUF` / `Buffalo` / `Bills` → `Buffalo Bills`) so
  imported history connects to live rows. Unknown labels are **refused and listed** by `--dry-run`;
  fix them with `--team-map map.json` (`{"CSV label": "Canonical Name"}`), never guessed.
- Rows **with** a moneyline become training rows (one consensus snapshot at kickoff − 1h, bookmaker
  `csv:<source>`). Rows **without** odds still import and feed ELO / form / H2H features but cannot be
  trained on. Ties are skipped (2-way label undefined).
- Provenance: synthetic `event_id`s start with `csv-`; `metadata.json` records `n_samples_from_csv`.
  Imported games carry a single snapshot (opening = closing, no drift), so a model trained mostly on
  CSV rows has seen less line-movement signal than live-collected data — the gate still applies.

## Tests

```bash
# unit tests (no DB)
pytest tests/test_consensus.py tests/test_edge.py tests/test_train_policy.py
# full suite incl. the end-to-end run against a local Postgres
TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5433/snapbet_test pytest
```

The integration test replays a **synthetic** 160-game season through every
step and asserts the `MultisportMatch` JSON shapes the app reads. Synthetic
data proves the plumbing, not model quality.

## GitHub Actions

See `.github/workflows/pipeline-*.yml`:

| workflow | schedule | command |
|---|---|---|
| `pipeline-hourly` | `17,37,57 * * * *` | `run` (collect, kalshi, props, regulation, injuries, results, boxscores, sync, predict, settle). GitHub drops many scheduled runs, so there are 3 slots; odds are pulled only if the last pull is 50+ min old (`--min-collect-gap`), except a near-close re-pull for sports with a game starting within 45 min |
| `pipeline-ai-research` | `47 * * * *` | `research` + `research-score` (needs `ANTHROPIC_API_KEY`) |
| `pipeline-daily-analysis` | `7,37 10,14 * * *` UTC | `daily-analysis` (prop backtest + report, leg-pair model); skips itself when it already ran today. Separate from the hourly run on purpose: inside it, Neon closed the connection during the long calculation and the rest of that run failed |
| `pipeline-nightly-train` | `23 9 * * *` UTC | `sync` + `train`, commits `pipeline/models/` if changed |
| `pipeline-backfill` | manual | `results --days N --ignore-season` |

Secrets required on the repo: `DATABASE_URL`, `ODDS_API_KEY` (and `ANTHROPIC_API_KEY` for the AI researcher). The repository is
public, so the workflows never echo payloads; only the JSON summary is printed.

## Odds API budget

One `collect` = 3 credits per in-season sport (3 markets, 1 region): hourly for
NFL/NBA/NHL/NCAAB ≈ 290 credits/day. Player props add ~4 credits per NBA game and ~5 per NFL game.
Near-close re-pulls add 3 credits per sport per start-time cluster (roughly 25-35 a day), and NHL
regulation odds 1 credit per game (~8 a day).

`results` reads finals from ESPN's free scoreboard and matches them to our
fixtures (accent/punctuation-insensitive names, one-team + start-time fallback
for odd college names). It only calls the paid Odds API `/scores` (2 credits per
sport) when a fixture that started 4h-3d ago is still unfinished, and then at
most every 6th hourly run (UTC hour divisible by 6).
Check the quota headers in each run's output (`_quota.requests_remaining`).
