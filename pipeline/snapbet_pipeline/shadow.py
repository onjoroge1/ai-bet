"""Shadow scoring: grade candidate models every day without publishing them.

The published model falls back to the market whenever the trainer finds no
edge, so the pick ledger has nothing of the model's own to score. Shadow
candidates fill that gap: each one scores every upcoming game, the first look
is locked, and once the game is final it is graded against the market at the
same moment, the closing line and the result. Nothing here reaches the site.

Candidates (v1): the market-anchored booster at each fixed number of correction
rounds from ANCHOR_ROUND_CANDIDATES. One booster is trained at the largest
budget and read back at each smaller one. To add a candidate of another kind,
give it a name, store its model in multisport_shadow_models under a new family
and return its home probability from `_candidate_probs`.

Grades per candidate (report):
  * log loss against the market's at the same look (gain > 0 = candidate better),
    with a standard error, and the closing line's log loss for reference;
  * leans (candidate differs from the market by >= MIN_LEAN): hit rate, return
    at the market's fair price, and closing-line value, i.e. whether the close
    moved toward the candidate.
A candidate is called ahead or behind only with >= MIN_VERDICT_N settled games
and a gain more than two standard errors from zero.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import model_store
from .config import ANCHOR_PARAMS, ANCHOR_ROUND_CANDIDATES
from .features import FEATURES_VERSION, MODEL_FEATURE_NAMES, MultisportFeatureBuilder
from .ledger import _closing_snapshot
from .train import ANCHOR_FEATURE, _EPS, load_training_frame, logit, sigmoid

logger = logging.getLogger(__name__)

FAMILY = "anchored_lgbm"
CANDIDATES: Dict[str, int] = {f"anchor_r{r}": r for r in sorted(ANCHOR_ROUND_CANDIDATES) if r > 0}
MIN_TRAIN_ROWS = 90          # same floor the trainer uses before it will fit a correction
MIN_LEAN = 0.02              # candidate vs market gap that counts as a lean
MIN_VERDICT_N = 100          # settled games before a candidate can be called ahead or behind
HORIZON_DAYS = 8             # same slate predict covers


# --------------------------------------------------------------------------- training
def _fit(X: np.ndarray, y: np.ndarray, z0: np.ndarray, rounds: int):
    import lightgbm as lgb
    return lgb.train(ANCHOR_PARAMS, lgb.Dataset(X, label=y, init_score=z0), num_boost_round=rounds)


def _loglosses(y: np.ndarray, p: np.ndarray) -> np.ndarray:
    p = np.clip(p, _EPS, 1 - _EPS)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def _backtest(X: np.ndarray, y: np.ndarray, market: np.ndarray) -> Dict[str, Dict]:
    """Walk-forward log loss of every candidate on past games (each fold is fit on its past only)."""
    from sklearn.model_selection import TimeSeriesSplit
    z0, top = logit(market), max(CANDIDATES.values())
    losses = {name: [] for name in CANDIDATES}
    mkt: List[np.ndarray] = []
    for tr, va in TimeSeriesSplit(n_splits=min(5, max(3, len(y) // 60))).split(X):
        booster = _fit(X[tr], y[tr], z0[tr], top)
        mkt.append(_loglosses(y[va], market[va]))
        for name, r in CANDIDATES.items():
            p = sigmoid(z0[va] + booster.predict(X[va], raw_score=True, num_iteration=r))
            losses[name].append(_loglosses(y[va], p))
    m = np.concatenate(mkt)
    out = {}
    for name, parts in losses.items():
        gain = m - np.concatenate(parts)
        out[name] = {"n": int(len(m)), "logloss": round(float(np.concatenate(parts).mean()), 4),
                     "market_logloss": round(float(m.mean()), 4), "gain": round(float(gain.mean()), 4),
                     "gain_se": round(float(gain.std(ddof=1) / np.sqrt(len(gain))), 4)}
    return out


def load_latest(conn, sport_key: str) -> Optional[Tuple[int, str, List[str], Dict]]:
    with conn.cursor() as cur:
        cur.execute("""SELECT id, model_text, features, metadata FROM multisport_shadow_models
                        WHERE sport_key = %s AND family = %s ORDER BY trained_at DESC, id DESC LIMIT 1""",
                    (sport_key, FAMILY))
        row = cur.fetchone()
    if not row:
        return None
    mid, text, feats, meta = row
    feats = json.loads(feats) if isinstance(feats, str) else feats
    meta = json.loads(meta) if isinstance(meta, str) else meta
    return int(mid), text, list(feats), dict(meta)


def train_shadow(conn, sport_key: str, force: bool = False) -> Dict:
    """Refit the shadow booster when there is none, or the published model was retrained since."""
    current = load_latest(conn, sport_key)
    if current and not force:
        main = model_store.load_latest(conn, sport_key)
        main_at = datetime.fromisoformat(main[2]["trained_at"]) if main else None
        if main_at is None or main_at <= datetime.fromisoformat(current[3]["trained_at"]):
            return {"status": "skipped", "reason": "shadow model is as new as the published one"}
    df = load_training_frame(conn, sport_key)
    if len(df) < MIN_TRAIN_ROWS:
        return {"status": "insufficient_data", "n_samples": int(len(df)), "needed": MIN_TRAIN_ROWS}
    names = list(MODEL_FEATURE_NAMES)
    X = df[names].fillna(0.0).to_numpy(dtype=float)
    y = df["label"].to_numpy(dtype=int)
    market = np.clip(df[ANCHOR_FEATURE].to_numpy(dtype=float), _EPS, 1 - _EPS)
    backtest = _backtest(X, y, market)
    booster = _fit(X, y, logit(market), max(CANDIDATES.values()))
    meta = {"family": FAMILY, "sport_key": sport_key, "features_version": FEATURES_VERSION,
            "trained_at": datetime.now(timezone.utc).isoformat(), "n_samples": int(len(df)),
            "date_range": [str(df["match_date"].min()), str(df["match_date"].max())],
            "candidates": CANDIDATES, "backtest": backtest}
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO multisport_shadow_models (sport_key, family, trained_at, model_text, features, metadata)
                       VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb) RETURNING id""",
                    (sport_key, FAMILY, meta["trained_at"], booster.model_to_string(), json.dumps(names),
                     json.dumps(meta)))
        model_id = int(cur.fetchone()[0])
    conn.commit()
    return {"status": "ok", "model_id": model_id, "n_samples": int(len(df)), "backtest": backtest}


# --------------------------------------------------------------------------- scoring
def _candidate_probs(booster, names: Sequence[str], feats: Dict[str, float], market_home: float) -> Dict[str, float]:
    x = np.array([[float(feats.get(f, 0.0)) for f in names]], dtype=float)
    z0 = float(logit(market_home))
    return {name: float(np.clip(sigmoid(z0 + float(booster.predict(x, raw_score=True, num_iteration=r)[0])),
                                0.01, 0.99))
            for name, r in CANDIDATES.items()}


def score_upcoming(conn, sport_key: str, now: Optional[datetime] = None, horizon_days: int = HORIZON_DAYS) -> Dict:
    """Score every upcoming game with every candidate. First look is locked, last look refreshed."""
    import lightgbm as lgb
    now = now or datetime.now(timezone.utc)
    stored = load_latest(conn, sport_key)
    if not stored:
        return {"status": "no_shadow_model"}
    model_id, text, names, _meta = stored
    booster = lgb.Booster(model_str=text)
    builder = MultisportFeatureBuilder(conn)
    with conn.cursor() as cur:
        cur.execute("""SELECT event_id, home_team, away_team, commence_time FROM multisport_fixtures
                        WHERE sport_key = %s AND status <> 'finished' AND commence_time > %s AND commence_time <= %s
                        ORDER BY commence_time""", (sport_key, now, now + timedelta(days=horizon_days)))
        fixtures = cur.fetchall()
    games = rows = 0
    for event_id, home, away, commence in fixtures:
        feats = builder.build_features(sport_key, event_id, home, away, commence, cutoff_dt=now)
        market_home = float(feats.get(ANCHOR_FEATURE) or 0.0)
        if not 0.0 < market_home < 1.0:
            continue                                     # no consensus line yet: nothing to compare with
        games += 1
        with conn.cursor() as cur:
            for name, p in _candidate_probs(booster, names, feats, market_home).items():
                cur.execute(
                    """INSERT INTO multisport_shadow_picks (
                           sport_key, event_id, candidate, home_team, away_team, commence_time,
                           first_model_id, first_scored_at, market_home_first, model_home_first,
                           last_model_id, last_scored_at, market_home_last, model_home_last)
                       VALUES (%s,%s,%s,%s,%s,%s, %s,%s,%s,%s, %s,%s,%s,%s)
                       ON CONFLICT (sport_key, event_id, candidate) DO UPDATE SET
                           commence_time    = EXCLUDED.commence_time,
                           last_model_id    = EXCLUDED.last_model_id,
                           last_scored_at   = EXCLUDED.last_scored_at,
                           market_home_last = EXCLUDED.market_home_last,
                           model_home_last  = EXCLUDED.model_home_last,
                           n_scores         = multisport_shadow_picks.n_scores + 1
                       WHERE multisport_shadow_picks.settled_at IS NULL""",
                    (sport_key, event_id, name, home, away, commence,
                     model_id, now, market_home, p, model_id, now, market_home, p))
                rows += 1
    conn.commit()
    return {"status": "ok", "model_id": model_id, "games": games, "rows": rows}


# --------------------------------------------------------------------------- settlement
def settle(conn, sport_key: str) -> Dict[str, int]:
    """Attach the closing line and the result to shadow rows whose game is final."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT s.event_id, s.commence_time, f.outcome
                 FROM multisport_shadow_picks s
                 JOIN multisport_fixtures f ON f.sport_key = s.sport_key AND f.event_id = s.event_id
                WHERE s.sport_key = %s AND s.settled_at IS NULL
                  AND f.status = 'finished' AND f.outcome IN ('H','A')""", (sport_key,))
        games = cur.fetchall()
        rows = no_close = 0
        for event_id, commence, result in games:
            snap, method = _closing_snapshot(cur, sport_key, event_id, commence)
            close = float(snap[0]) if snap and snap[0] is not None else None
            if close is None:
                no_close += 1
            cur.execute(
                """UPDATE multisport_shadow_picks
                      SET closing_home_prob = %s, closing_method = %s, closing_ts = %s, result = %s, settled_at = NOW()
                    WHERE sport_key = %s AND event_id = %s AND settled_at IS NULL""",
                (close, method, snap[4] if snap else None, result, sport_key, event_id))
            rows += cur.rowcount
    conn.commit()
    return {"games": len(games), "rows": rows, "without_closing_line": no_close}


# --------------------------------------------------------------------------- report
def grade(model: Sequence[float], market: Sequence[float], closing: Sequence[Optional[float]],
          home_won: Sequence[bool]) -> Dict:
    """Grades for one candidate at one look. Pure function of the settled rows."""
    p, m = np.asarray(model, dtype=float), np.asarray(market, dtype=float)
    y = np.asarray(home_won, dtype=float)
    c = np.array([np.nan if v is None else float(v) for v in closing], dtype=float)
    n = int(len(y))
    if n == 0:
        return {"n": 0, "verdict": "no settled games yet"}
    gain = _loglosses(y, m) - _loglosses(y, p)
    mean = float(gain.mean())
    se = float(gain.std(ddof=1) / np.sqrt(n)) if n > 1 else None
    if n < MIN_VERDICT_N or se is None:
        verdict = f"too few games to judge ({n} of {MIN_VERDICT_N})"
    elif mean > 2 * se:
        verdict = "ahead of the market"
    elif mean < -2 * se:
        verdict = "behind the market"
    else:
        verdict = "no measurable difference from the market"
    has_close = ~np.isnan(c)
    out = {"n": n, "logloss": round(float(_loglosses(y, p).mean()), 4),
           "market_logloss": round(float(_loglosses(y, m).mean()), 4),
           "closing_logloss": round(float(_loglosses(y[has_close], c[has_close]).mean()), 4) if has_close.any() else None,
           "gain": round(mean, 4), "gain_se": round(se, 4) if se is not None else None, "verdict": verdict}

    lean = np.abs(p - m) >= MIN_LEAN
    side_home = p > m
    pm = np.where(side_home, m, 1 - m)[lean]                    # market probability of the leaned side
    won = np.where(side_home, y, 1 - y)[lean]
    leans = {"n": int(lean.sum())}
    if lean.any():
        leans["hit_rate"] = round(float(won.mean()), 4)
        leans["market_expected_hit_rate"] = round(float(pm.mean()), 4)
        leans["roi_at_fair_price"] = round(float((won / np.clip(pm, _EPS, 1) - 1).mean()), 4)
        k = lean & has_close
        if k.any():
            pc = np.where(side_home, c, 1 - c)[k]
            pk = np.where(side_home, m, 1 - m)[k]
            clv = pc / np.clip(pk, _EPS, 1) - 1                 # fair price taken vs the closing probability
            leans.update(n_with_close=int(k.sum()), mean_clv=round(float(clv.mean()), 4),
                         close_moved_toward_rate=round(float((pc > pk).mean()), 4))
    out["leans"] = leans
    return out


def report(conn, sport_key: str, window_days: Optional[int] = None) -> Dict:
    """Settled grades per candidate, at the first look and at the last look before the game."""
    sql = """SELECT candidate, model_home_first, market_home_first, model_home_last, market_home_last,
                    closing_home_prob, result
               FROM multisport_shadow_picks
              WHERE sport_key = %s AND settled_at IS NOT NULL AND result IN ('H','A')"""
    params: List = [sport_key]
    if window_days:
        sql += " AND commence_time >= %s"
        params.append(datetime.now(timezone.utc) - timedelta(days=window_days))
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.execute("""SELECT COUNT(DISTINCT event_id) FROM multisport_shadow_picks
                        WHERE sport_key = %s AND settled_at IS NULL""", (sport_key,))
        open_games = int(cur.fetchone()[0])
    stored = load_latest(conn, sport_key)
    backtest = (stored[3].get("backtest") or {}) if stored else {}
    by: Dict[str, List] = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    candidates = {}
    for name in sorted(set(by) | set(CANDIDATES), key=lambda s: (CANDIDATES.get(s, 10 ** 9), s)):
        rs = by.get(name, [])
        won = [r[6] == "H" for r in rs]
        close = [float(r[5]) if r[5] is not None else None for r in rs]
        candidates[name] = {
            "first_look": grade([float(r[1]) for r in rs], [float(r[2]) for r in rs], close, won),
            "last_look": grade([float(r[3]) for r in rs], [float(r[4]) for r in rs], close, won),
            "backtest": backtest.get(name)}
    return {"open_games": open_games, "shadow_model_trained_at": stored[3].get("trained_at") if stored else None,
            "candidates": candidates}
