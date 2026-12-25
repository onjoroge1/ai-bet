"""Paper combos built from player props (research, tracking only, no bets).

Two ways to choose the legs are written side by side every day and graded the same way:

  props<n>_price    legs one bookmaker pays MORE for than they are worth. Worth = the average of two
                    independent opinions at the same moment: the no-vig median of the other books at that
                    line, and the middle of Kalshi's bid and ask for the same line.
  props<n>_last10   legs that landed in at least 70% of the player's last 10 games, strongest first.
                    This is the "use the averages" idea, kept as the comparison.

Why price: on 263 NBA games (Nov 13 - Dec 23, 2026) main-line props that had landed in 8+ of the last 10
games lost 6.9% at the best price, because the price already knew. Legs with a non-negative price gap were
still worth 1.5% more than they cost at Kalshi's price ~18 minutes before the game (740 props, 95% range
1.1% to 1.8%); their results so far (+2.6%) are far too noisy to prove a profit. Hence paper only.

Every leg is from a different game, so the legs are independent and one book multiplies its own prices
(same-game combos are priced by the book and we do not collect those prices). A ticket is written once per
US/Eastern day and variant, by the first run that has enough legs from games that have not started, and
its price never changes afterwards. A leg whose player does not play, or that lands exactly on the line, is
void: it drops out and the ticket pays the product of the remaining prices.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from .picks import ET
from .prop_shop import MAX_EDGE, MIN_OTHER_BOOKS, STAT, _name, _novig_over, box_lookup

SPORT = "basketball_nba"                 # the only sport the rule was measured on
LEG_COUNTS = (2, 3)
MIN_ODDS, MAX_ODDS = 1.3, 4.0
MAX_PULL_AGE = timedelta(minutes=60)     # prices older than this are not offered any more
KALSHI_MAX_AGE = timedelta(minutes=65)   # Kalshi props are read once per run
KALSHI_MAX_SPREAD = 0.04
LAST_N, MIN_HIT_RATE = 10, 0.70

LegKey = Tuple[str, str, str, float]     # event, market, normalised player, line


def variants() -> List[Tuple[str, int, str]]:
    return [(f"props{n}_{rule}", n, rule) for rule in ("price", "last10") for n in LEG_COUNTS]


def candidate_legs(rows: Iterable[Dict], kalshi_over: Dict[LegKey, float],
                   hit_over: Callable[[Dict], Optional[float]] = lambda leg: None) -> List[Dict]:
    """Every book x prop side that at least MIN_OTHER_BOOKS other books price at the same line.

    `rows` are stored quotes (one pull per game); `kalshi_over` is P(over) from Kalshi's mid price;
    `hit_over(leg)` is how often the over landed in the player's last games (None = too little history)."""
    groups: Dict[LegKey, List[Dict]] = defaultdict(list)
    for r in rows:
        if r.get("line") is not None and _novig_over(r) is not None:
            groups[(r["event_id"], r["market"], _name(r["player_name"]), float(r["line"]))].append(r)
    legs = []
    for key, rs in groups.items():
        kal, hit = kalshi_over.get(key), None
        if len(rs) > MIN_OTHER_BOOKS:
            hit = hit_over(rs[0])
        for r in rs:
            others = [_novig_over(x) for x in rs if x["bookmaker"] != r["bookmaker"]]
            if len(others) < MIN_OTHER_BOOKS:
                continue
            books = median(others)
            for side in ("over", "under"):
                odds = float(r[f"{side}_price"])
                if not MIN_ODDS <= odds <= MAX_ODDS:
                    continue
                flip = (lambda p: p) if side == "over" else (lambda p: 1 - p)
                fair = flip((books + kal) / 2) if kal is not None else None
                legs.append({
                    "event_id": r["event_id"], "sport_key": r.get("sport_key", SPORT), "book": r["bookmaker"],
                    "market": r["market"], "player": r["player_name"], "line": float(r["line"]), "side": side,
                    "odds": odds, "books_prob": round(flip(books), 4), "n_books": len(others),
                    "kalshi_prob": round(flip(kal), 4) if kal is not None else None,
                    "fair_prob": round(fair if fair is not None else flip(books), 4),
                    "ev": round(fair * odds - 1, 4) if fair is not None else None,
                    "hit_rate": round(flip(hit), 2) if hit is not None else None,
                    "commence_time": r["commence_time"]})
    return legs


def _score(leg: Dict, rule: str) -> Optional[float]:
    if rule == "price":
        return leg["ev"] if leg["ev"] is not None and 0 <= leg["ev"] <= MAX_EDGE else None
    return leg["hit_rate"] if leg["hit_rate"] is not None and leg["hit_rate"] >= MIN_HIT_RATE else None


def choose(legs: Sequence[Dict], n: int, rule: str) -> Optional[List[Dict]]:
    """The best n legs at ONE book, at most one per game; None when no book has enough of them."""
    by_book: Dict[str, Dict[str, Tuple]] = defaultdict(dict)
    for leg in legs:
        s = _score(leg, rule)
        if s is None:
            continue
        rank = (s, leg["fair_prob"] * leg["odds"], leg["player"], leg["side"])     # fixed order on ties
        cur = by_book[leg["book"]].get(leg["event_id"])
        if cur is None or rank > cur[0]:
            by_book[leg["book"]][leg["event_id"]] = (rank, leg)
    best = None
    for book in sorted(by_book):
        top = sorted(by_book[book].values(), key=lambda x: x[0], reverse=True)[:n]
        if len(top) < n:
            continue
        total = float(np.prod([1 + r[0] for r, _ in top]))
        if best is None or total > best[0]:
            best = (total, [leg for _, leg in top])
    return best[1] if best else None


# ----------------------------------------------------------------------------- database

QUOTES = """
    SELECT p.sport_key, p.event_id, p.commence_time, p.bookmaker, p.market, p.player_name, p.line::float AS line,
           p.over_price::float AS over_price, p.under_price::float AS under_price
      FROM multisport_player_props p
     WHERE p.sport_key = %(sport)s AND p.commence_time > %(now)s
       AND p.ts_recorded > %(oldest)s AND p.ts_recorded <= %(now)s
       AND p.market = ANY(%(markets)s) AND p.over_price > 1 AND p.under_price > 1
"""

# The last Kalshi quote of each player market at or before `at` (NULL = each game's own start).
KALSHI = """
    SELECT k.event_id, k.market_type, k.player_name, k.strike::float, q.yes_bid::float, q.yes_ask::float
      FROM multisport_kalshi_markets k
      JOIN multisport_fixtures f ON f.event_id = k.event_id
      JOIN LATERAL (SELECT s.yes_bid, s.yes_ask FROM multisport_kalshi_snapshots s
                     WHERE s.kalshi_ticker = k.ticker
                       AND s.ts_recorded <= COALESCE(%(at)s::timestamptz, f.commence_time)
                       AND s.ts_recorded > COALESCE(%(at)s::timestamptz, f.commence_time) - %(age)s
                       AND s.yes_bid IS NOT NULL AND s.yes_ask IS NOT NULL
                     ORDER BY s.ts_recorded DESC LIMIT 1) q ON TRUE
     WHERE k.event_id = ANY(%(events)s) AND k.market_type = ANY(%(markets)s)
"""

HISTORY = """
    SELECT player_name, points, rebounds, assists, threes_made
      FROM multisport_player_boxscores
     WHERE sport_key = %s AND game_time < %s AND game_time > %s AND NOT did_not_play AND minutes > 0
     ORDER BY game_time DESC
"""


def kalshi_probs(rows: Iterable[Tuple], max_spread: float = KALSHI_MAX_SPREAD) -> Dict[LegKey, float]:
    """(event, market, player, strike, yes bid, yes ask) -> P(over) for markets with a usable two-sided quote."""
    out = {}
    for eid, market, player, strike, bid, ask in rows:
        if strike is None or not 0 < bid < ask < 1 or ask - bid > max_spread + 1e-9:
            continue
        out[(eid, market, _name(player), float(strike))] = (bid + ask) / 2
    return out


def _kalshi(cur, events: List[str], at: Optional[datetime]) -> Dict[LegKey, float]:
    cur.execute(KALSHI, {"events": events, "markets": list(STAT), "at": at, "age": KALSHI_MAX_AGE})
    return kalshi_probs(cur.fetchall())


def _history(cur, now: datetime) -> Dict[str, List[Dict]]:
    """Normalised player name -> stat lines of his last games, newest first."""
    cur.execute(HISTORY, (SPORT, now, now - timedelta(days=300)))
    out: Dict[str, List[Dict]] = defaultdict(list)
    for name, *vals in cur.fetchall():
        games = out[_name(name)]
        if len(games) < LAST_N:
            games.append(dict(zip(("points", "rebounds", "assists", "threes_made"), vals)))
    return out


def hit_rate(games: Sequence[Dict], stat: str, line: float) -> Optional[float]:
    vals = [g[stat] for g in games if g.get(stat) is not None]
    return sum(v > line for v in vals) / len(vals) if len(vals) >= LAST_N else None


def build(conn, now: Optional[datetime] = None) -> Dict:
    """Write today's prop tickets that do not exist yet, from games that have not started."""
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(ET).date()
    written: List[str] = []
    with conn.cursor() as cur:
        cur.execute("SELECT variant FROM multisport_shadow_tickets WHERE ticket_date = %s", (day,))
        have = {r[0] for r in cur.fetchall()}
        todo = [v for v in variants() if v[0] not in have]
        if not todo:
            return {"date": day.isoformat(), "status": "already_written", "written": 0}
        cur.execute(QUOTES, {"sport": SPORT, "now": now, "oldest": now - MAX_PULL_AGE, "markets": list(STAT)})
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        events = sorted({r["event_id"] for r in rows})
        if len(events) < min(LEG_COUNTS):
            return {"date": day.isoformat(), "status": "too_few_games", "games": len(events), "written": 0}
        kalshi, games = _kalshi(cur, events, now), _history(cur, now)
        legs = candidate_legs(rows, kalshi, lambda r: hit_rate(
            games.get(_name(r["player_name"]), ()), STAT[r["market"]], float(r["line"])))
        for name, n, rule in todo:
            picked = choose(legs, n, rule)
            if not picked:
                continue
            price = float(np.prod([l["odds"] for l in picked]))
            fair = float(np.prod([l["fair_prob"] for l in picked]))
            cur.execute(
                """INSERT INTO multisport_shadow_tickets
                       (ticket_date, variant, n_legs, legs, book, price, fair_prob, cost, built_at, first_start)
                   VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ticket_date, variant) DO NOTHING""",
                (day, name, n, json.dumps(picked, default=lambda d: d.isoformat()), picked[0]["book"],
                 round(price, 4), round(fair, 6), round(price * fair - 1, 4), now,
                 min(l["commence_time"] for l in picked)))
            if cur.rowcount:
                written.append(name)
    conn.commit()
    return {"date": day.isoformat(), "status": "ok", "games": len(events), "legs": len(legs),
            "kalshi_lines": len(kalshi), "written": len(written), "variants": written}


def grade_legs(legs: Sequence[Dict], boxes: Dict[str, Dict[str, Optional[Dict]]]) -> Optional[Dict]:
    """Results of one ticket from box scores ({event: {player: stats or None}}); None until every game is in."""
    if any(not boxes.get(l["event_id"]) for l in legs):
        return None
    results = []
    for l in legs:
        stats = boxes[l["event_id"]].get(_name(l["player"]))
        actual = stats.get(STAT[l["market"]]) if stats else None
        if actual is None or float(actual) == l["line"]:
            results.append("void")
        else:
            results.append("won" if (float(actual) > l["line"]) == (l["side"] == "over") else "lost")
    live = [l for l, r in zip(legs, results) if r != "void"]
    won = None if not live else "lost" not in results
    pnl = 0.0 if won is None else (float(np.prod([l["odds"] for l in live])) - 1 if won else -1.0)
    return {"results": results, "legs_won": results.count("won"), "won": won, "pnl": round(pnl, 4)}


def closing_prob(legs: Sequence[Dict], close_over: Dict[LegKey, float]) -> Optional[float]:
    """Product of the legs' chances at Kalshi's last price before each start; None if a leg has none."""
    out = 1.0
    for l in legs:
        p = close_over.get((l["event_id"], l["market"], _name(l["player"]), l["line"]))
        if p is None:
            return None
        out *= p if l["side"] == "over" else 1 - p
    return out


def settle(conn, now: Optional[datetime] = None) -> Dict[str, int]:
    """Grade prop tickets once every leg's game is over and its box score is stored."""
    now = now or datetime.now(timezone.utc)
    settled = 0
    with conn.cursor() as cur:
        cur.execute("""SELECT id, legs, price::float FROM multisport_shadow_tickets
                        WHERE settled_at IS NULL AND variant = ANY(%s)""", ([v[0] for v in variants()],))
        open_tickets = cur.fetchall()
        for tid, legs, price in open_tickets:
            legs = json.loads(legs) if isinstance(legs, str) else legs
            events = sorted({l["event_id"] for l in legs})
            cur.execute("SELECT COUNT(*) FROM multisport_fixtures WHERE event_id = ANY(%s) AND status = 'finished'",
                        (events,))
            if cur.fetchone()[0] < len(events):
                continue
            g = grade_legs(legs, {e: box_lookup(cur, e) for e in events})
            if g is None:
                continue
            closing = closing_prob(legs, _kalshi(cur, events, None))
            cur.execute(
                """UPDATE multisport_shadow_tickets
                      SET closing_fair_prob = %s, clv = %s, legs_won = %s, won = %s, pnl_1u = %s, settled_at = %s,
                          legs = %s::jsonb
                    WHERE id = %s""",
                (round(closing, 6) if closing is not None else None,
                 round(price * closing - 1, 4) if closing is not None else None, g["legs_won"], g["won"], g["pnl"],
                 now, json.dumps([{**l, "result": r} for l, r in zip(legs, g["results"])]), tid))
            settled += 1
    conn.commit()
    return {"open": len(open_tickets), "settled": settled}
