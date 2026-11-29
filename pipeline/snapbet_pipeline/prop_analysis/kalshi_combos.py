"""Kalshi combos (multivariate markets) that traded, for NBA and NFL (public API, no key, no credits).

Kalshi lists every combo someone traded as its own market: its legs (`mve_selected_legs`), the last traded
price and, once every leg has settled, the result. `collect` reads the settled listing newest first, keeps
combos whose legs are all NBA/NFL markets and that actually traded (2-8 legs, a fixed quarter of them,
kept 45 days: one NBA night has ~25,000), and stores each with the product of its
legs' own prices from our Kalshi quotes shortly before the combo was created. That lets us ask whether
combos are priced above or below their legs, and how often they hit, without trading.

Limits: the price is the LAST trade (a combo can trade more than once); leg prices exist only for markets
we quote (so `leg_mid_product` is NULL when a leg is missing); the listing is ordered by CREATION time,
newest first, so most combos a run reaches were created during games (their leg quotes are up to an hour
old and their last trade may already know part of the result) and few were created before tip-off; a run reads at most 150 pages, so on
busy nights it covers the most recent part of the listing only.
"""
from __future__ import annotations

import logging
import re
import time
import zlib
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

import requests
from psycopg2.extras import execute_values

from ..kalshi import _num, _ts
from .kalshi_props import _get

logger = logging.getLogger(__name__)

COMBO_SERIES = ("KXMVECROSSCATEGORY",)
SPORT_PREFIX = {"KXNBA": "nba", "KXNFL": "nfl"}
PLAYER_TOKEN = re.compile(r"^[A-Z]{4,}\d+$")       # 'HOUASENGUN28' (team + player + number); not 'POR' or '219'
QUOTE_MAX_AGE = timedelta(hours=3)                 # a leg quote older than this before creation is not used
OVERLAP = timedelta(hours=2)                       # read this far past the newest stored combo (loose ordering)
FIRST_RUN_LOOKBACK = timedelta(hours=30)
MAX_PAGES = 150                                    # per run; ~1000 combos a page
MAX_LEGS = 8                                       # longer combos are lottery tickets with huge leg lists
SAMPLE_ONE_IN = 4                                  # one NBA night has ~25,000 such combos; a fixed quarter is kept
KEEP_DAYS = 45


def sampled(ticker: str) -> bool:
    """A fixed pseudo-random quarter of tickers (the same answer on every run)."""
    return zlib.crc32(ticker.encode()) % SAMPLE_ONE_IN == 0

UPSERT = """
INSERT INTO multisport_kalshi_combos (ticker, collection_ticker, n_legs, legs, sports, n_games, repeat_player_legs,
    created_time, close_time, settled_at, last_price, volume, result, settlement_value, legs_quoted,
    leg_mid_product, leg_ask_product)
VALUES %s
ON CONFLICT (ticker) DO UPDATE SET last_price = EXCLUDED.last_price, volume = EXCLUDED.volume,
    result = EXCLUDED.result, settlement_value = EXCLUDED.settlement_value, settled_at = EXCLUDED.settled_at,
    collected_at = now()
"""


def leg_sport(market_ticker: str) -> Optional[str]:
    for prefix, sport in SPORT_PREFIX.items():
        if market_ticker.startswith(prefix):
            return sport
    return None


def combo_row(market: Dict) -> Optional[Dict]:
    """A traded combo whose legs are all NBA/NFL markets -> a row (without leg prices); otherwise None."""
    legs = market.get("mve_selected_legs") or []
    if not 2 <= len(legs) <= MAX_LEGS or (_num(market.get("volume_fp")) or 0) <= 0:
        return None
    sports, games, players, out = set(), set(), [], []
    for leg in legs:
        tk, side = leg.get("market_ticker") or "", (leg.get("side") or "").lower()
        sport = leg_sport(tk)
        if not sport or side not in ("yes", "no"):
            return None
        parts = tk.split("-")
        sports.add(sport)
        if len(parts) > 1:
            games.add(parts[1])
        if len(parts) > 2 and PLAYER_TOKEN.match(parts[2]):
            players.append((parts[1], parts[2]))
        out.append(f"{tk}|{side}")
    return {
        "ticker": market["ticker"], "collection_ticker": market.get("mve_collection_ticker"), "n_legs": len(out),
        "legs": out, "sports": sorted(sports), "n_games": len(games),
        "repeat_player_legs": len(players) - len(set(players)),
        "created_time": _ts(market.get("created_time")), "close_time": _ts(market.get("close_time")),
        "settled_at": _ts(market.get("settlement_ts")), "last_price": _num(market.get("last_price_dollars")),
        "volume": _num(market.get("volume_fp")), "result": market.get("result") or None,
        "settlement_value": _num(market.get("settlement_value_dollars")),
    }


def _leg_quotes(conn, rows: List[Dict]) -> Dict[str, List]:
    """Our Kalshi quotes for every leg ticker, oldest first: ticker -> [(ts, bid, ask), ...]."""
    tickers = sorted({leg.split("|")[0] for r in rows for leg in r["legs"]})
    times = [r["created_time"] for r in rows if r["created_time"]]
    if not tickers or not times:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """SELECT kalshi_ticker, ts_recorded, yes_bid::float, yes_ask::float FROM multisport_kalshi_snapshots
                WHERE kalshi_ticker = ANY(%s) AND ts_recorded BETWEEN %s AND %s
                  AND yes_bid IS NOT NULL AND yes_ask IS NOT NULL
                ORDER BY kalshi_ticker, ts_recorded""",
            (tickers, min(times) - QUOTE_MAX_AGE, max(times)))
        out: Dict[str, List] = {}
        for tk, ts, bid, ask in cur.fetchall():
            out.setdefault(tk, []).append((ts, bid, ask))
    return out


def _quote_at(created, series) -> Optional[tuple]:
    """The last usable (ts, bid, ask) at or before `created`, not older than QUOTE_MAX_AGE."""
    best = None
    for ts, b, a in series:
        if created is None or ts > created:
            break
        best = (ts, b, a)
    if not best or created - best[0] > QUOTE_MAX_AGE or not (0 < best[1] < best[2] <= 1):
        return None
    return best


def leg_mids(row: Dict, quotes: Dict[str, List]) -> Optional[List[float]]:
    """Each leg's Yes mid price when the combo was created; None unless every leg has a usable quote."""
    out = []
    for leg in row["legs"]:
        q = _quote_at(row["created_time"], quotes.get(leg.split("|")[0], ()))
        if not q:
            return None
        out.append((q[1] + q[2]) / 2)
    return out


def price_legs(row: Dict, quotes: Dict[str, List]) -> None:
    """Fill legs_quoted and, when every leg has a usable quote, the products of the legs' prices."""
    mid, ask, n = 1.0, 1.0, 0
    for leg in row["legs"]:
        tk, side = leg.split("|")
        best = _quote_at(row["created_time"], quotes.get(tk, ()))
        if not best:
            continue
        n += 1
        m = (best[1] + best[2]) / 2
        mid *= m if side == "yes" else 1 - m
        ask *= best[2] if side == "yes" else 1 - best[1]
    row["legs_quoted"] = n
    full = n == len(row["legs"])
    row["leg_mid_product"], row["leg_ask_product"] = (mid, ask) if full else (None, None)


def _store(conn, rows: List[Dict]) -> None:
    quotes = _leg_quotes(conn, rows)
    for r in rows:
        price_legs(r, quotes)
    with conn.cursor() as cur:
        execute_values(cur, UPSERT, [(
            r["ticker"], r["collection_ticker"], r["n_legs"], r["legs"], r["sports"], r["n_games"],
            r["repeat_player_legs"], r["created_time"], r["close_time"], r["settled_at"], r["last_price"],
            r["volume"], r["result"], r["settlement_value"], r["legs_quoted"], r["leg_mid_product"],
            r["leg_ask_product"]) for r in rows], page_size=500)
    conn.commit()


def collect(conn, since: Optional[datetime] = None, now: Optional[datetime] = None, max_pages: int = MAX_PAGES,
            fetch: Optional[Callable[..., requests.Response]] = None, sleep=time.sleep) -> Dict:
    """Store settled NBA/NFL combos that traded, back to `since` (default: a margin before the newest stored)."""
    now = now or datetime.now(timezone.utc)
    fetch = fetch or requests.get
    if since is None:
        with conn.cursor() as cur:
            cur.execute("SELECT max(settled_at) FROM multisport_kalshi_combos")
            newest = cur.fetchone()[0]
        since = newest - OVERLAP if newest else now - FIRST_RUN_LOOKBACK
    out = {"since": since.isoformat(), "pages": 0, "seen": 0, "stored": 0, "reached_since": False}
    for series in COMBO_SERIES:
        cursor = None
        for _ in range(max_pages):
            params = {"series_ticker": series, "status": "settled", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            data = None
            for attempt in range(3):              # Kalshi sometimes answers 5xx deep into this listing
                try:
                    data = _get(fetch, "markets", params, sleep=sleep, timeout=60)
                    break
                except (RuntimeError, requests.RequestException) as e:
                    out["error"] = str(e)
                    sleep(2 * (attempt + 1))
            if data is None:                      # keep what is stored; the next run reads the listing again
                break
            out.pop("error", None)
            markets = data.get("markets") or []
            out["pages"] += 1
            out["seen"] += len(markets)
            rows = [r for r in (combo_row(m) for m in markets if sampled(m.get("ticker") or "")) if r]
            if rows:
                _store(conn, rows)
                out["stored"] += len(rows)
            settled = [t for t in (_ts(m.get("settlement_ts")) for m in markets) if t]
            cursor = data.get("cursor")
            if not markets or not cursor or (settled and max(settled) < since):
                out["reached_since"] = True
                break
    with conn.cursor() as cur:
        cur.execute("DELETE FROM multisport_kalshi_combos WHERE close_time < %s", (now - timedelta(days=KEEP_DAYS),))
        out["pruned"] = cur.rowcount
    conn.commit()
    return out
