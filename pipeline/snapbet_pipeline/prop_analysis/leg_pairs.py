"""Leg-pair model: how strongly two Kalshi legs of one game move together, learned from settled markets.

Multiplying a combo's leg prices assumes the legs are independent. They are not: one player's points and
assists rise together, two teammates share the ball, a blowout changes everyone's minutes. For every pair
TYPE (same player points+assists, teammates points+points, a player's points with his team's margin, ...)
`fit` estimates one correlation of the two legs' hidden normal scores (a Gaussian copula), by maximum
likelihood over settled pairs, taking each leg's pre-game Kalshi mid price as its own probability. The
model therefore changes only how legs are JOINED, never a single leg's chance.

`combo_prob` then prices any combo by simulation: one normal score per (game, player, statistic), all
thresholds of the same statistic on the same score (so "15+ points" and "20+ points" nest exactly), legs
of different games independent. `run` fits on games that had finished before each combo was created
(walk-forward), stores `pair_prob` on the combo, and reports whether the pair model predicted later pairs
and combos better than the plain product and than the combo's own price. Research only (paper).

Limits: leg kinds outside KINDS (double-doubles, steals, quarters, touchdowns, ...) are not modelled, so
those combos get no `pair_prob`; a margin leg and a total leg are treated as independent; one correlation
per pair type ignores who the players are.
"""
from __future__ import annotations

import logging
import re
import zlib
from datetime import datetime, timedelta, timezone
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values
from scipy import optimize, stats

from . import kalshi_combos as kc
from .evaluate import cluster_ci, save_report

logger = logging.getLogger(__name__)

SPORTS = {"KXNBA": "nba", "KXNFL": "nfl"}
KINDS = {  # ticker series (after the sport prefix) -> the statistic it is a threshold on
    "PTS": "pts", "REB": "reb", "AST": "ast", "3PT": "3pt",
    "PASSYDS": "pass_yds", "RSHYDS": "rush_yds", "RECYDS": "rec_yds", "REC": "rec",
    "GAME": "margin", "SPREAD": "margin", "TOTAL": "total", "TEAMTOTAL": "team_total",
}
PLAYER_KINDS = {"pts", "reb", "ast", "3pt", "pass_yds", "rush_yds", "rec_yds", "rec"}
RHO_MAX = 0.9
MIN_PAIRS = 50            # pair types seen less often than this are left independent
SHRINK_PAIRS = 200        # rho is scaled by n / (n + this): few pairs -> closer to independent
QUOTE_WINDOW = timedelta(hours=6)
SETTLE_LAG = timedelta(hours=4)      # a game counts as finished this long after it started
N_SIM = 20000
_GL_X, _GL_W = np.polynomial.legendre.leggauss(24)


class Var(NamedTuple):
    """The hidden quantity a leg is a threshold on."""
    sport: str
    game: str
    kind: str
    who: str              # player token; team side for a team total; '' for margin and total
    side: Optional[int]   # 0 / 1 = first / second team in the game key; None for a game total
    orient: int           # -1 when the leg is about the second team's margin (the score is the first team's)


def _side(game: str, token: str, exact: bool) -> Optional[int]:
    teams = game[7:]                                   # '26NOV28PHIHOU' -> 'PHIHOU'
    splits = [(teams[:i], teams[i:]) for i in (2, 3) if 2 <= len(teams) - i <= 3]
    for a, b in splits:
        if token == a or (not exact and len(teams) != 5 and token.startswith(a)):
            return 0
    if not exact and len(teams) == 5 and token.startswith(teams[:2]):
        return 0
    for a, b in splits:
        if token == b or (not exact and token.startswith(b)):
            return 1
    return None


def parse_leg(ticker: str) -> Optional[Var]:
    """'KXNBAPTS-26NOV28PHIHOU-HOUASENGUN28-15' -> the variable it is about; None when not modelled."""
    parts = ticker.split("-")
    sport = next((s for p, s in SPORTS.items() if parts[0].startswith(p)), None)
    if not sport or len(parts) < 3:
        return None
    kind = KINDS.get(parts[0][5:])
    game = parts[1]
    if kind in PLAYER_KINDS:
        side = _side(game, parts[2], exact=False)
        return Var(sport, game, kind, parts[2], side, 1) if side is not None and len(parts) == 4 else None
    if kind == "total":
        return Var(sport, game, kind, "", None, 1)
    if kind in ("margin", "team_total"):
        side = _side(game, re.sub(r"\d+$", "", parts[2]), exact=True)
        if side is None:
            return None
        return Var(sport, game, kind, "", 0, 1 if side == 0 else -1) if kind == "margin" \
            else Var(sport, game, kind, str(side), side, 1)
    return None


def pair_key(a: Var, b: Var) -> Tuple[Optional[str], int]:
    """(pair type, sign) for two different variables of one game; (None, 0) when treated as independent."""
    if a.game != b.game or a.sport != b.sport:
        return None, 0
    kinds = "+".join(sorted((a.kind, b.kind)))
    if "margin" in (a.kind, b.kind):
        other = b if a.kind == "margin" else a
        if other.side is None or other.kind == "margin":
            return None, 0
        return f"{a.sport}:own:{kinds}", 1 if other.side == 0 else -1     # margin seen from the other leg's team
    if a.side is None or b.side is None:
        return f"{a.sport}:game:{kinds}", 1
    if a.kind in PLAYER_KINDS and b.kind in PLAYER_KINDS and a.who == b.who:
        return f"{a.sport}:same_player:{kinds}", 1
    return f"{a.sport}:{'team' if a.side == b.side else 'opp'}:{kinds}", 1


def both_prob(pa, pb, rho):
    """P(A and B) for events with chances pa, pb whose normal scores correlate rho (arrays allowed)."""
    pa, pb, rho = np.broadcast_arrays(np.asarray(pa, float), np.asarray(pb, float), np.asarray(rho, float))
    h, k = stats.norm.ppf(pa), stats.norm.ppf(pb)
    r = rho[..., None] * (_GL_X + 1) / 2                                   # nodes on [0, rho]
    dens = np.exp(-(h[..., None] ** 2 - 2 * h[..., None] * k[..., None] * r + k[..., None] ** 2)
                  / (2 * (1 - r ** 2))) / np.sqrt(1 - r ** 2)
    out = pa * pb + rho / 2 * (dens * _GL_W).sum(-1) / (2 * np.pi)
    return np.clip(out, np.maximum(0, pa + pb - 1), np.minimum(pa, pb))


def _cell_ll(pa, pb, ya, yb, rho) -> np.ndarray:
    """Log likelihood of each observed pair outcome."""
    p11 = both_prob(pa, pb, rho)
    cell = np.where(ya > 0.5, np.where(yb > 0.5, p11, pa - p11), np.where(yb > 0.5, pb - p11, 1 - pa - pb + p11))
    return np.log(np.clip(cell, 1e-9, 1))


def pairs_frame(obs: pd.DataFrame) -> pd.DataFrame:
    """Every modelled pair of variables within a game: key, sign, both chances and both outcomes."""
    rows = []
    for game, g in obs.groupby("game"):
        recs = list(g.itertuples(index=False))
        for i, a in enumerate(recs):
            for b in recs[i + 1:]:
                key, sign = pair_key(a.var, b.var)
                if key:
                    rows.append((key, sign, game, a.p, b.p, a.y, b.y))
    return pd.DataFrame(rows, columns=["key", "sign", "game", "pa", "pb", "ya", "yb"])


def fit(pairs: pd.DataFrame) -> Dict[str, Dict]:
    """Pair type -> {rho (shrunk), raw, n, games}."""
    out = {}
    for key, g in pairs.groupby("key"):
        if len(g) < MIN_PAIRS:
            continue
        pa, pb, ya, yb, sg = (g[c].to_numpy(float) for c in ("pa", "pb", "ya", "yb", "sign"))
        res = optimize.minimize_scalar(lambda r: -_cell_ll(pa, pb, ya, yb, r * sg).sum(),
                                       bounds=(-RHO_MAX, RHO_MAX), method="bounded")
        raw = float(res.x)
        out[key] = {"rho": round(raw * len(g) / (len(g) + SHRINK_PAIRS), 4), "raw": round(raw, 4),
                    "n": int(len(g)), "games": int(g["game"].nunique())}
    return out


def combo_prob(legs: Sequence[str], mids: Sequence[float], rhos: Dict[str, Dict], n_sim: int = N_SIM) -> Optional[float]:
    """Chance that every leg hits, by simulation; None when a leg is not modelled or has no usable price."""
    parsed = []
    for leg, p in zip(legs, mids):
        ticker, side = leg.split("|")
        var = parse_leg(ticker)
        if var is None or p is None or not 0 < p < 1:
            return None
        parsed.append((var, side, float(p)))
    variables = sorted({v._replace(orient=1) for v, _, _ in parsed})
    idx = {v: i for i, v in enumerate(variables)}
    corr = np.eye(len(variables))
    for i, a in enumerate(variables):
        for j in range(i + 1, len(variables)):
            key, sign = pair_key(a, variables[j])
            if key in rhos:
                corr[i, j] = corr[j, i] = sign * rhos[key]["rho"]
    w, v = np.linalg.eigh(corr)
    if w.min() < 1e-6:                                    # pairwise estimates need not form a valid matrix
        corr = (v * np.clip(w, 1e-6, None)) @ v.T
        d = np.sqrt(np.diag(corr))
        corr = corr / np.outer(d, d)
    rng = np.random.default_rng(zlib.crc32("|".join(legs).encode()))
    z = rng.standard_normal((n_sim, len(variables))) @ np.linalg.cholesky(corr).T
    hit = np.ones(n_sim, bool)
    for var, side, p in parsed:
        yes = var.orient * z[:, idx[var._replace(orient=1)]] > -stats.norm.ppf(p)
        hit &= yes if side == "yes" else ~yes
    return float(hit.mean())


# ----------------------------------------------------------------------------- data

def load_obs(conn) -> pd.DataFrame:
    """One settled market per variable and game (the one priced nearest 50%), with its pre-game mid."""
    df = pd.read_sql("""
        SELECT k.ticker, f.commence_time, k.result, q.yes_bid, q.yes_ask
          FROM multisport_kalshi_markets k
          JOIN multisport_fixtures f ON f.event_id = k.event_id
          JOIN LATERAL (SELECT s.yes_bid::float AS yes_bid, s.yes_ask::float AS yes_ask
                          FROM multisport_kalshi_snapshots s
                         WHERE s.kalshi_ticker = k.ticker AND s.ts_recorded <= f.commence_time
                           AND s.ts_recorded > f.commence_time - %(w)s
                           AND s.yes_bid IS NOT NULL AND s.yes_ask IS NOT NULL
                         ORDER BY s.ts_recorded DESC LIMIT 1) q ON TRUE
         WHERE k.result IN ('yes', 'no') AND k.sport_key IN ('basketball_nba', 'americanfootball_nfl')""",
                     conn, params={"w": QUOTE_WINDOW})
    return obs_frame(df)


def obs_frame(df: pd.DataFrame) -> pd.DataFrame:
    cols = ["var", "game", "commence_time", "p", "y"]
    rows = []
    for r in df.itertuples(index=False):
        var = parse_leg(r.ticker)
        if var is None or not 0 < r.yes_bid < r.yes_ask <= 1:
            continue
        p, y = (r.yes_bid + r.yes_ask) / 2, float(r.result == "yes")
        if var.orient < 0:                                 # second team's margin leg, on the first team's score
            var, p, y = var._replace(orient=1), 1 - p, 1 - y
        if 0.05 <= p <= 0.95:
            rows.append((var, var.game, r.commence_time, p, y))
    out = pd.DataFrame(rows, columns=cols)
    if out.empty:
        return out
    out["commence_time"] = pd.to_datetime(out["commence_time"], utc=True)
    out["d"] = (out["p"] - 0.5).abs()
    return out.sort_values("d").drop_duplicates("var")[cols].sort_values(["commence_time", "game"]).reset_index(drop=True)


# ----------------------------------------------------------------------------- evaluation

def holdout(obs: pd.DataFrame, train_share: float = 0.7) -> Dict:
    """Fit on the earlier games, then score pair outcomes of the later games: model vs independent legs."""
    games = obs.drop_duplicates("game").sort_values("commence_time")["game"].tolist()
    cut = int(len(games) * train_share)
    if cut < 10 or len(games) - cut < 5:
        return {"note": "too few games", "games": len(games)}
    train, test = pairs_frame(obs[obs["game"].isin(games[:cut])]), pairs_frame(obs[obs["game"].isin(games[cut:])])
    rhos = fit(train)
    test = test[test["key"].isin(rhos)].copy()
    if test.empty:
        return {"note": "no fitted pair types in later games", "games": len(games)}
    arr = {c: test[c].to_numpy(float) for c in ("pa", "pb", "ya", "yb", "sign")}
    rho = test["key"].map(lambda k: rhos[k]["rho"]).to_numpy(float) * arr["sign"]
    test["gain"] = _cell_ll(arr["pa"], arr["pb"], arr["ya"], arr["yb"], rho) \
        - _cell_ll(arr["pa"], arr["pb"], arr["ya"], arr["yb"], 0.0)
    test["relation"] = test["key"].str.split(":").str[:2].str.join(":")

    def row(name, g):
        return {"group": name, "pairs": int(len(g)), "games": int(g["game"].nunique()),
                "logloss_gain": round(float(g["gain"].mean()), 5), "gain_ci90": cluster_ci(g["gain"], g["game"])}
    return {"train_games": cut, "test_games": len(games) - cut, "pair_types": len(rhos),
            "all": row("all", test), "by_relation": [row(k, g) for k, g in test.groupby("relation")],
            "note": "logloss_gain > 0 means the pair model predicted later pair outcomes better than independence; "
                    "the range resamples games"}


def _scores(d: pd.DataFrame, col: str) -> Dict:
    p, y = d[col].clip(1e-4, 1 - 1e-4).to_numpy(float), d["y"].to_numpy(float)
    return {"mean": round(float(p.mean()), 4), "brier": round(float(((p - y) ** 2).mean()), 5),
            "logloss": round(float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()), 5)}


TAKER_FEE = 0.07      # Kalshi's taker fee per contract: 0.07 x price x (1 - price) (series fee_type "quadratic...")
NIGHT_SHIFT = timedelta(hours=10)    # first start - 10 h, as a UTC date, puts one evening's games on one date


def side_returns(price, y) -> Dict[str, np.ndarray]:
    """Return per dollar staked from buying Yes, or No, at the traded price: before and after the taker fee.
    The fee is charged on the whole order and rounded up to a cent, so small orders pay slightly more."""
    p, y = np.asarray(price, float), np.asarray(y, float)
    fee = TAKER_FEE * p * (1 - p)
    return {"yes": (y - p) / p, "no": (p - y) / (1 - p),
            "yes_net": (y - p - fee) / (p + fee), "no_net": (p - y - fee) / (1 - p + fee)}


def _market_block(name: str, g: pd.DataFrame) -> Dict:
    """Did buyers of these combos overpay? Price paid against how often they hit, both sides, after fees."""
    out = {"group": name, "combos": int(len(g)), "nights": int(g["night"].nunique()),
           "avg_price": round(float(g["price"].mean()), 4), "hit_rate": round(float(g["y"].mean()), 4)}
    for k, v in side_returns(g["price"], g["y"]).items():
        out[f"{k}_return"] = round(float(v.mean()), 4)
        if k.endswith("_net"):
            out[f"{k}_ci90"] = cluster_ci(pd.Series(v), g["night"])
    return out


def _paper(d: pd.DataFrame, col: str, edge: float = 1.1) -> Dict:
    """Paper result, after the taker fee, of buying at the traded price the combos the estimate puts at least
    10% above it. The range resamples nights (None with fewer than 3)."""
    b = d[d[col] > d["price"] * edge]
    if b.empty:
        return {"combos": 0}
    r = side_returns(b["price"], b["y"])
    return {"combos": int(len(b)), "nights": int(b["night"].nunique()), "avg_price": round(float(b["price"].mean()), 4),
            "hit_rate": round(float(b["y"].mean()), 4), "return_per_dollar": round(float(r["yes"].mean()), 4),
            "net_return_per_dollar": round(float(r["yes_net"].mean()), 4),
            "net_ci90": cluster_ci(pd.Series(r["yes_net"]), b["night"])}


def combo_eval(conn) -> Dict:
    """Stored combos against their results, using only the price of a trade we sampled (never a later last
    price). A combo counts as "before the games" only when every leg maps to a fixture and the trade came
    before the first start; a trade after any known start is "during the games"; the rest is "start unknown".
    `market`: was the price paid too high or too low (both sides, after fees). `estimates`: the price against
    the product of leg prices and the pair model, on combos with every leg priced."""
    d = pd.read_sql("""
        SELECT c.trade_price::float AS price, c.leg_mid_product::float AS product, c.pair_prob::float AS pair,
               c.result, c.n_legs, c.n_games, c.repeat_player_legs, c.trade_time, t.first_tip, t.mapped
          FROM multisport_kalshi_combos c
          LEFT JOIN LATERAL (SELECT min(f.commence_time) AS first_tip, count(*) AS mapped
                               FROM unnest(c.legs) l
                               JOIN multisport_kalshi_markets k ON k.ticker = split_part(l, '|', 1)
                               JOIN multisport_fixtures f ON f.event_id = k.event_id) t ON TRUE
         WHERE c.trade_price > 0 AND c.trade_price < 1 AND c.trade_time IS NOT NULL
           AND c.result IN ('yes', 'no')""", conn)
    if d.empty:
        return {"combos": 0}
    d["y"] = (d["result"] == "yes").astype(float)
    traded, tip = pd.to_datetime(d["trade_time"], utc=True), pd.to_datetime(d["first_tip"], utc=True)
    d["when"] = np.where(tip.notna() & (traded >= tip), "during the games",
                         np.where((d["mapped"] == d["n_legs"]) & (traded < tip), "before the games", "start unknown"))
    d["night"] = (tip.fillna(traded) - NIGHT_SHIFT).dt.date
    d["legs"] = np.where(d["n_legs"] >= 5, "5 or more legs", d["n_legs"].astype(str) + " legs")
    d["group"] = np.where(d["repeat_player_legs"] > 0, "repeated player",
                          np.where(d["n_games"] == 1, "one game, different players", "several games"))
    before = d[d["when"] == "before the games"]
    priced = before[before["product"].notna() & before["pair"].notna()]

    def block(name, g):
        return {"group": name, "combos": int(len(g)), "hit_rate": round(float(g["y"].mean()), 4),
                "price": _scores(g, "price"), "product": _scores(g, "product"), "pair": _scores(g, "pair"),
                "median_pair_over_product": round(float((g["pair"] / g["product"]).median()), 3)}
    out = {"combos": int(len(d)), "nights": int(before["night"].nunique()),
           "by_when": [{"group": k, "combos": int(len(g)), "avg_price": round(float(g["price"].mean()), 4),
                        "hit_rate": round(float(g["y"].mean()), 4)} for k, g in d.groupby("when")],
           "note": "price is the sampled trade (never a later last price); returns are per dollar staked, _net "
                   "after a 7% x price x (1 - price) taker fee; ranges resample nights and are None with fewer than "
                   "3; paper_* buy combos the estimate puts 10% above the price; lower brier / logloss is better"}
    if len(before):
        out["market"] = {"all": _market_block("all", before),
                         "by_legs": [_market_block(k, g) for k, g in before.groupby("legs")],
                         "by_night": [{"night": str(k), "combos": int(len(g)), "avg_price": round(float(g["price"].mean()), 4),
                                       "hit_rate": round(float(g["y"].mean()), 4)} for k, g in before.groupby("night")]}
    if len(priced):
        out["estimates"] = {"all": block("all", priced), "by_group": [block(k, g) for k, g in priced.groupby("group")],
                            "paper_pair": _paper(priced, "pair"), "paper_product": _paper(priced, "product")}
    return out


# ----------------------------------------------------------------------------- run

def score_combos(conn, obs: pd.DataFrame, batch: int = 2000) -> Dict:
    """Fill pair_prob for combos that have every leg priced, fitting only on games finished before each."""
    with conn.cursor() as cur:
        cur.execute("""SELECT ticker, legs, COALESCE(trade_time, created_time) FROM multisport_kalshi_combos
                        WHERE pair_fit_through IS NULL AND leg_mid_product IS NOT NULL
                          AND COALESCE(trade_time, created_time) IS NOT NULL""")
        rows = [{"ticker": t, "legs": legs, "created_time": c} for t, legs, c in cur.fetchall()]
    out = {"combos": len(rows), "priced": 0}
    by_day: Dict[datetime, List[Dict]] = {}
    for r in rows:
        by_day.setdefault(r["created_time"].astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0),
                          []).append(r)
    for cutoff, group in sorted(by_day.items()):
        past = obs[obs["commence_time"] + SETTLE_LAG <= cutoff] if len(obs) else obs
        rhos = fit(pairs_frame(past)) if len(past) else {}
        for i in range(0, len(group), batch):
            chunk = group[i:i + batch]
            quotes = kc._leg_quotes(conn, chunk)
            vals = []
            for r in chunk:
                mids = kc.leg_mids(r, quotes)
                p = combo_prob(r["legs"], mids, rhos) if mids else None
                out["priced"] += p is not None
                vals.append((r["ticker"], p, cutoff))
            with conn.cursor() as cur:
                execute_values(cur, """UPDATE multisport_kalshi_combos c SET pair_prob = v.p, pair_fit_through = v.t
                                         FROM (VALUES %s) AS v(ticker, p, t) WHERE c.ticker = v.ticker""",
                               vals, template="(%s, %s::numeric, %s::timestamptz)")
            conn.commit()
    return out


def run(conn) -> Dict:
    obs = load_obs(conn)
    scored = score_combos(conn, obs)
    rhos = fit(pairs_frame(obs)) if len(obs) else {}
    rep = {"games": int(obs["game"].nunique()) if len(obs) else 0, "variables": int(len(obs)),
           "pair_types": [dict(v, key=k) for k, v in sorted(rhos.items(), key=lambda kv: -abs(kv[1]["rho"]))],
           "holdout": holdout(obs) if len(obs) else {"note": "no settled markets"},
           "combos": combo_eval(conn), "scored": scored}
    rep["report_id"] = save_report(conn, "leg_pairs", rep)
    return rep
