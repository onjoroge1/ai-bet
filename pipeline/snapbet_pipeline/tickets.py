"""Paper combo tickets: write several ticket rules every day and grade them (tracking only, no bets).

A combo of fairly priced legs cannot beat its legs; it multiplies the bookmaker's
margin. What can differ between ticket rules is how much margin they give up, so
every ticket is graded on price as well as on the result:

  cost  = price * fair_prob - 1          expected return per unit the moment it is written
  clv   = price * closing_fair_prob - 1  the same measured at each leg's closing line
  pnl   = price - 1 if every leg won, else -1

fair_prob is the product of the legs' de-vigged consensus probabilities, i.e. the
legs are treated as independent (they are always different games).

Variants: the day's strongest market favourites (the picks rule, >= MIN_PROB),
taken 2, 3 or 5 at a time, priced either at the consensus odds or at the single
bookmaker whose combined price for those legs is highest. A ticket is written
once per US/Eastern day and variant, from 10:00 ET on, from games that have not
started, and never changed afterwards.

Same-game combos are not graded here: a book sets those prices itself and we do
not collect them, so there is no price to grade against. Tickets made of player props
live in the same table and report; see prop_tickets.py.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from . import picks as picks_mod, prop_tickets
from .ledger import _closing_snapshot

logger = logging.getLogger(__name__)

LEG_COUNTS = (2, 3, 5)
PRICINGS = ("consensus", "best_book")
BUILD_FROM_HOUR_ET = 10       # tickets are written from 10:00 ET on
BOOK_MAX_AGE_HOURS = 6        # ignore books that stopped quoting
MIN_VERDICT_N = 100


def variants() -> List[Tuple[str, int, str]]:
    return [(f"top{n}_{p}", n, p) for n in LEG_COUNTS for p in PRICINGS]


def best_single_book(legs: Sequence[Dict], books: Dict[str, Dict[str, Dict]]) -> Optional[Tuple[str, List[float]]]:
    """The one bookmaker quoting every leg whose combined price is highest.
    `books` is {event_id: {bookmaker: {"H": odds, "A": odds}}}."""
    best = None
    common = set.intersection(*(set(books.get(l["event_id"], {})) for l in legs)) if legs else set()
    for bk in sorted(common):
        odds = [books[l["event_id"]][bk].get(l["side"]) for l in legs]
        if any(not o or o <= 1.0 for o in odds):
            continue
        price = float(np.prod(odds))
        if best is None or price > best[0]:
            best = (price, bk, odds)
    return (best[1], best[2]) if best else None


def _latest_books(conn, event_ids: List[str], now: datetime) -> Dict[str, Dict[str, Dict]]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT ON (event_id, bookmaker) event_id, bookmaker, home_odds::float, away_odds::float
                 FROM multisport_odds_snapshots
                WHERE event_id = ANY(%s) AND NOT is_consensus AND ts_recorded <= %s AND ts_recorded >= %s
                ORDER BY event_id, bookmaker, ts_recorded DESC""",
            (event_ids, now, now - timedelta(hours=BOOK_MAX_AGE_HOURS)))
        out: Dict[str, Dict[str, Dict]] = {}
        for eid, bk, ho, ao in cur.fetchall():
            out.setdefault(eid, {})[bk] = {"H": ho, "A": ao}
    return out


def build(conn, sport_keys: Iterable[str], now: Optional[datetime] = None, day: Optional[date] = None,
          min_prob: float = picks_mod.MIN_PROB) -> Dict:
    """Write today's tickets that do not exist yet. Existing tickets are never changed."""
    now = now or datetime.now(timezone.utc)
    day = day or now.astimezone(picks_mod.ET).date()
    if now < datetime.combine(day, time(BUILD_FROM_HOUR_ET, 0), picks_mod.ET):
        return {"date": day.isoformat(), "status": "too_early", "written": 0}
    favs = [f for f in picks_mod.latest_favourites(conn, sport_keys, day)
            if f["prob"] >= min_prob and datetime.fromisoformat(f["commence_time"]) > now and f["odds"]]
    for f in favs:
        f["side"] = "H" if f["home"] else "A"
    books = _latest_books(conn, [f["event_id"] for f in favs], now) if favs else {}
    written = []
    with conn.cursor() as cur:
        for name, n, pricing in variants():
            if len(favs) < n:
                continue
            legs = favs[:n]
            if pricing == "consensus":
                book, odds = None, [float(l["odds"]) for l in legs]
            else:
                found = best_single_book(legs, books)
                if not found:
                    continue
                book, odds = found
            price = float(np.prod(odds))
            fair = float(np.prod([l["prob"] for l in legs]))
            payload = [{"event_id": l["event_id"], "sport_key": l["sport_key"], "pick": l["pick"],
                        "opponent": l["opponent"], "side": l["side"], "fair_prob": l["prob"], "odds": o,
                        "commence_time": l["commence_time"]} for l, o in zip(legs, odds)]
            cur.execute(
                """INSERT INTO multisport_shadow_tickets
                       (ticket_date, variant, n_legs, legs, book, price, fair_prob, cost, built_at, first_start)
                   VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ticket_date, variant) DO NOTHING""",
                (day, name, n, json.dumps(payload), book, round(price, 4), round(fair, 6),
                 round(price * fair - 1, 4), now, min(l["commence_time"] for l in legs)))
            if cur.rowcount:
                written.append(name)
    conn.commit()
    return {"date": day.isoformat(), "status": "ok", "qualifying_picks": len(favs), "written": len(written),
            "variants": written}


def settle(conn) -> Dict[str, int]:
    """Grade tickets whose every leg is final."""
    with conn.cursor() as cur:
        cur.execute("""SELECT id, legs, price::float FROM multisport_shadow_tickets
                        WHERE settled_at IS NULL AND variant = ANY(%s)""", ([v[0] for v in variants()],))
        open_tickets = cur.fetchall()
        settled = 0
        for tid, legs, price in open_tickets:
            legs = json.loads(legs) if isinstance(legs, str) else legs
            won_legs, closing, complete = 0, 1.0, True
            for l in legs:
                cur.execute("""SELECT outcome, commence_time FROM multisport_fixtures
                                WHERE sport_key = %s AND event_id = %s AND status = 'finished' AND outcome IN ('H','A')""",
                            (l["sport_key"], l["event_id"]))
                row = cur.fetchone()
                if not row:
                    complete = False
                    break
                won_legs += int(row[0] == l["side"])
                snap, _ = _closing_snapshot(cur, l["sport_key"], l["event_id"], row[1])
                p = (snap[0] if l["side"] == "H" else snap[1]) if snap else None
                closing = closing * float(p) if (closing is not None and p is not None) else None
            if not complete:
                continue
            won = won_legs == len(legs)
            cur.execute(
                """UPDATE multisport_shadow_tickets
                      SET closing_fair_prob = %s, clv = %s, legs_won = %s, won = %s, pnl_1u = %s, settled_at = NOW()
                    WHERE id = %s""",
                (round(closing, 6) if closing is not None else None,
                 round(price * closing - 1, 4) if closing is not None else None,
                 won_legs, won, round(price - 1, 4) if won else -1.0, tid))
            settled += 1
    conn.commit()
    return {"open": len(open_tickets), "settled": settled}


def grade(rows: Sequence[Tuple[float, float, Optional[float], bool, float]]) -> Dict:
    """Grades for one variant from settled (fair_prob, cost, clv, won, pnl_1u) rows. Pure."""
    n = len(rows)
    if n == 0:
        return {"n": 0, "verdict": "no settled tickets yet"}
    fair = np.array([r[0] for r in rows], dtype=float)
    cost = np.array([r[1] for r in rows], dtype=float)
    clv = np.array([r[2] for r in rows if r[2] is not None], dtype=float)
    won = np.array([r[3] for r in rows], dtype=float)
    pnl = np.array([r[4] for r in rows], dtype=float)
    se = float(pnl.std(ddof=1) / np.sqrt(n)) if n > 1 else None
    roi = float(pnl.mean())
    if n < MIN_VERDICT_N or se is None:
        verdict = f"too few tickets to judge ({n} of {MIN_VERDICT_N})"
    elif roi - 2 * se > 0:
        verdict = "profitable beyond luck"
    elif roi + 2 * se < 0:
        verdict = "losing beyond luck"
    else:
        verdict = "result within luck; judge by expected return"
    return {"n": n, "won": int(won.sum()), "hit_rate": round(float(won.mean()), 4),
            "expected_hit_rate": round(float(fair.mean()), 4),
            "expected_return": round(float(cost.mean()), 4),          # known when written
            "closing_line_value": round(float(clv.mean()), 4) if len(clv) else None,
            "realized_return": round(roi, 4), "realized_return_se": round(se, 4) if se is not None else None,
            "verdict": verdict}


def report(conn, window_days: Optional[int] = None) -> Dict:
    sql = """SELECT variant, fair_prob::float, cost::float, clv::float, won, pnl_1u::float
               FROM multisport_shadow_tickets
              WHERE settled_at IS NOT NULL AND won IS NOT NULL"""        # won NULL = every leg was void
    params: List = []
    if window_days:
        sql += " AND ticket_date >= %s"
        params.append((datetime.now(timezone.utc) - timedelta(days=window_days)).date())
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.execute("""SELECT variant, COUNT(*), AVG(cost)::float FROM multisport_shadow_tickets
                        WHERE settled_at IS NULL GROUP BY 1""")
        open_by = {v: {"n": int(n), "expected_return": round(c, 4)} for v, n, c in cur.fetchall()}
    by: Dict[str, List] = {}
    for r in rows:
        by.setdefault(r[0], []).append(r[1:])
    return {name: {**grade(by.get(name, [])), "open": open_by.get(name, {"n": 0})} for name, _, _ in variants() + prop_tickets.variants()}
