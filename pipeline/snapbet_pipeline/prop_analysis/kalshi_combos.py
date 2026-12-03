"""Kalshi combos (multivariate markets) that traded, for NBA and NFL (public API, no key, no credits).

Kalshi lists every combo someone traded as its own market: its legs (`mve_selected_legs`), the last traded
price and, once every leg has settled, the result.

`collect_trades` (the hourly path) samples combos traded BEFORE games: every 5 minutes within 3 hours of an
NBA/NFL start it reads the 2000 most recent trades on all of Kalshi (about 10 seconds' worth), keeps the combo
trades, looks their markets up for the legs, and stores combos of 2-8 NBA/NFL legs with the price actually
paid (`trade_price`, `trade_time`) and the product of the legs' own prices from our quotes at that time.
`collect_history` then keeps every trade of each such combo (multisport_kalshi_combo_trades, append-only),
and `settle` fills in results. That lets us ask whether combos are priced above or below their legs, and
how often they hit, without trading. Nothing is deleted.

`collect` (manual) reads the settled-market listing instead. That listing is ordered by CREATION time and is
flooded by combos made during games, whose leg quotes are up to an hour old and whose last trade may already
know part of the result, so it is not a fair sample of pre-game prices.

Limits: a sample, not every combo (and a mark can also catch combos on a game already in play: compare
`trade_time` with the first leg's start); leg prices exist only for markets we quote (`leg_mid_product` is
NULL when a leg is missing); leg quotes are hourly, so up to an hour older than the trade.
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
TRADE_SLICE = timedelta(minutes=5)                 # the newest trades on all of Kalshi are read at each such mark
TRADE_PAGES = 2                                    # ... this many pages of 1000 (about 10 seconds of trading)
HISTORY_AFTER = timedelta(hours=3)                 # a combo's own trades are kept up to this long after the sampled one
HISTORY_PAGES = 3                                  # ... at most this many pages of 1000, newest first
PREGAME_WINDOW = timedelta(hours=3)                # ... when an NBA/NFL game starts within this long after the mark
LOOKUP_BATCH = 100                                 # tickers per markets request (longer URLs are refused)
SETTLE_WINDOW = timedelta(days=10)   # keep asking for a result this long after the trade
SETTLE_AFTER = timedelta(hours=2)   # a game cannot finish sooner than this after a pre-game trade


def sampled(ticker: str) -> bool:
    """A fixed pseudo-random quarter of tickers (the same answer on every run)."""
    return zlib.crc32(ticker.encode()) % SAMPLE_ONE_IN == 0

UPSERT = """
INSERT INTO multisport_kalshi_combos (ticker, collection_ticker, n_legs, legs, sports, n_games, repeat_player_legs,
    created_time, close_time, settled_at, last_price, volume, result, settlement_value, legs_quoted,
    leg_mid_product, leg_ask_product, trade_price, trade_time, trade_count, taker_side, leg_quote_age_min)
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


def _when(row: Dict):
    """The time a combo's legs are priced at: the sampled trade when there is one, else its creation."""
    return row.get("trade_time") or row["created_time"]


def _leg_quotes(conn, rows: List[Dict]) -> Dict[str, List]:
    """Our Kalshi quotes for every leg ticker, oldest first: ticker -> [(ts, bid, ask), ...]."""
    tickers = sorted({leg.split("|")[0] for r in rows for leg in r["legs"]})
    times = [_when(r) for r in rows if _when(r)]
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
        q = _quote_at(_when(row), quotes.get(leg.split("|")[0], ()))
        if not q:
            return None
        out.append((q[1] + q[2]) / 2)
    return out


def price_legs(row: Dict, quotes: Dict[str, List]) -> None:
    """Fill legs_quoted and, when every leg has a usable quote, the products of the legs' prices."""
    mid, ask, n, age = 1.0, 1.0, 0, timedelta(0)
    for leg in row["legs"]:
        tk, side = leg.split("|")
        best = _quote_at(_when(row), quotes.get(tk, ()))
        if not best:
            continue
        n += 1
        age = max(age, _when(row) - best[0])
        m = (best[1] + best[2]) / 2
        mid *= m if side == "yes" else 1 - m
        ask *= best[2] if side == "yes" else 1 - best[1]
    row["legs_quoted"] = n
    full = n == len(row["legs"])
    row["leg_mid_product"], row["leg_ask_product"] = (mid, ask) if full else (None, None)
    row["leg_quote_age_min"] = round(age.total_seconds() / 60, 1) if full else None


def _store(conn, rows: List[Dict]) -> None:
    quotes = _leg_quotes(conn, rows)
    for r in rows:
        price_legs(r, quotes)
    with conn.cursor() as cur:
        execute_values(cur, UPSERT, [(
            r["ticker"], r["collection_ticker"], r["n_legs"], r["legs"], r["sports"], r["n_games"],
            r["repeat_player_legs"], r["created_time"], r["close_time"], r["settled_at"], r["last_price"],
            r["volume"], r["result"], r["settlement_value"], r["legs_quoted"], r["leg_mid_product"],
            r["leg_ask_product"], r.get("trade_price"), r.get("trade_time"), r.get("trade_count"),
            r.get("taker_side"), r.get("leg_quote_age_min")) for r in rows], page_size=500)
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
    conn.commit()
    return out


# ----------------------------------------------------------------------------- pre-game combos, from the trade feed

def slice_marks(conn, start: datetime, end: datetime) -> List[datetime]:
    """Marks every TRADE_SLICE in (start, end] that fall within PREGAME_WINDOW before an NBA/NFL game starts."""
    with conn.cursor() as cur:
        cur.execute("""SELECT DISTINCT commence_time FROM multisport_fixtures
                        WHERE sport_key IN ('basketball_nba', 'americanfootball_nfl')
                          AND commence_time > %s AND commence_time <= %s""", (start, end + PREGAME_WINDOW))
        tips = [r[0] for r in cur.fetchall()]
    step = int(TRADE_SLICE.total_seconds())
    t = datetime.fromtimestamp((int(start.timestamp()) // step + 1) * step, timezone.utc)
    out = []
    while t <= end:
        if any(timedelta(0) < tip - t <= PREGAME_WINDOW for tip in tips):
            out.append(t)
        t += TRADE_SLICE
    return out


def _lookup(fetch, tickers: List[str], sleep) -> List[Dict]:
    out: List[Dict] = []
    for i in range(0, len(tickers), LOOKUP_BATCH):
        out.extend(_get(fetch, "markets", {"tickers": ",".join(tickers[i:i + LOOKUP_BATCH]), "limit": 1000},
                        sleep=sleep, timeout=60).get("markets") or [])
    return out


def collect_trades(conn, since: Optional[datetime] = None, now: Optional[datetime] = None,
                   fetch: Optional[Callable[..., requests.Response]] = None, sleep=time.sleep) -> Dict:
    """Sample combos traded shortly BEFORE NBA/NFL games: at each mark read the 1000 most recent Kalshi trades,
    keep the combo trades, look their markets up for the legs, and store each with the price actually paid."""
    now = now or datetime.now(timezone.utc)
    fetch = fetch or requests.get
    if since is None:
        with conn.cursor() as cur:
            cur.execute("SELECT max(trade_time) FROM multisport_kalshi_combos")
            newest = cur.fetchone()[0]
        since = max(newest, now - 2 * FIRST_RUN_LOOKBACK) if newest else now - FIRST_RUN_LOOKBACK
    out = {"since": since.isoformat(), "marks": 0, "combo_trades": 0, "stored": 0}
    for mark in slice_marks(conn, since, now):
        try:
            trades, cursor = [], None
            for _ in range(TRADE_PAGES):
                page = _get(fetch, "markets/trades", dict({"limit": 1000, "max_ts": int(mark.timestamp())},
                                                          **({"cursor": cursor} if cursor else {})),
                            sleep=sleep, timeout=60)
                trades.extend(page.get("trades") or [])
                cursor = page.get("cursor")
                if not cursor:
                    break
            first: Dict[str, Dict] = {}
            for t in trades:
                if (t.get("ticker") or "").startswith(COMBO_SERIES):
                    first[t["ticker"]] = t                # the feed is newest first: the earliest trade wins
            out["marks"] += 1
            out["combo_trades"] += len(first)
            with conn.cursor() as cur:
                cur.execute("SELECT ticker FROM multisport_kalshi_combos WHERE ticker = ANY(%s)", (list(first),))
                known = {r[0] for r in cur.fetchall()}
            rows = []
            for m in _lookup(fetch, sorted(set(first) - known), sleep):
                row, t = combo_row(m), first.get(m.get("ticker"))
                if row and t and row["ticker"] not in known:
                    row.update(trade_price=_num(t.get("yes_price_dollars")), trade_time=_ts(t.get("created_time")),
                               trade_count=_num(t.get("count_fp")), taker_side=t.get("taker_side"))
                    rows.append(row)
            if rows:
                _store(conn, rows)
                out["stored"] += len(rows)
        except (RuntimeError, requests.RequestException) as e:      # keep what is stored; later marks still run
            out["error"] = str(e)
    return out


def collect_history(conn, now: Optional[datetime] = None, limit: int = 1500,
                    fetch: Optional[Callable[..., requests.Response]] = None, sleep=time.sleep) -> Dict:
    """Keep every trade of each sampled combo, up to HISTORY_AFTER past the sampled trade (so all of its pre-game
    trading and the start of the game), in multisport_kalshi_combo_trades. Each combo is read once, after that
    window has passed; rows are only ever added."""
    now = now or datetime.now(timezone.utc)
    fetch = fetch or requests.get
    with conn.cursor() as cur:
        cur.execute("""SELECT ticker, trade_time FROM multisport_kalshi_combos
                        WHERE trades_through IS NULL AND trade_time IS NOT NULL AND trade_time < %s
                        ORDER BY trade_time LIMIT %s""", (now - HISTORY_AFTER, limit))
        todo = cur.fetchall()
    out = {"combos": 0, "trades": 0}
    for ticker, traded in todo:
        through, rows, cursor = traded + HISTORY_AFTER, [], None
        try:
            for _ in range(HISTORY_PAGES):
                page = _get(fetch, "markets/trades", dict({"ticker": ticker, "limit": 1000,
                                                           "max_ts": int(through.timestamp())},
                                                          **({"cursor": cursor} if cursor else {})),
                            sleep=sleep, timeout=60)
                rows.extend((t["trade_id"], ticker, _ts(t.get("created_time")), _num(t.get("yes_price_dollars")),
                             _num(t.get("count_fp")), t.get("taker_side"))
                            for t in page.get("trades") or [] if t.get("trade_id") and t.get("ticker") == ticker)
                cursor = page.get("cursor")
                if not cursor:
                    break
        except (RuntimeError, requests.RequestException) as e:      # what is stored stays; the rest waits for the next run
            out["error"] = str(e)
            break
        rows = [r for r in rows if r[2] and r[3] is not None and r[4] is not None]
        with conn.cursor() as cur:
            if rows:
                execute_values(cur, """INSERT INTO multisport_kalshi_combo_trades
                                           (trade_id, ticker, created_time, yes_price, count, taker_side)
                                       VALUES %s ON CONFLICT (trade_id) DO NOTHING""", rows, page_size=1000)
            cur.execute("UPDATE multisport_kalshi_combos SET trades_through = %s WHERE ticker = %s", (through, ticker))
        conn.commit()
        out["combos"] += 1
        out["trades"] += len(rows)
    return out


def settle(conn, now: Optional[datetime] = None, limit: int = 5000,
           fetch: Optional[Callable[..., requests.Response]] = None, sleep=time.sleep) -> Dict:
    """Read Kalshi's result for stored combos traded over 2 hours ago that have no result yet. Rows are never deleted:
    settled combos are the training set."""
    now = now or datetime.now(timezone.utc)
    fetch = fetch or requests.get
    with conn.cursor() as cur:
        # By trade time, not close_time: a combo's close_time is a scheduled date days after its games,
        # and Kalshi settles it as soon as the legs are decided.
        cur.execute("""SELECT ticker FROM multisport_kalshi_combos
                        WHERE result IS NULL AND COALESCE(trade_time, created_time) < %s
                          AND COALESCE(trade_time, created_time) > %s
                        ORDER BY COALESCE(trade_time, created_time) LIMIT %s""",
                    (now - SETTLE_AFTER, now - SETTLE_WINDOW, limit))
        tickers = [r[0] for r in cur.fetchall()]
    out = {"checked": len(tickers), "settled": 0}
    try:
        vals = [(m["ticker"], _num(m.get("last_price_dollars")), _num(m.get("volume_fp")), m["result"],
                 _num(m.get("settlement_value_dollars")), _ts(m.get("settlement_ts")))
                for m in _lookup(fetch, tickers, sleep) if m.get("result")]
    except (RuntimeError, requests.RequestException) as e:
        return dict(out, error=str(e))
    with conn.cursor() as cur:
        if vals:
            execute_values(cur, """UPDATE multisport_kalshi_combos c SET last_price = v.p, volume = v.vol,
                                       result = v.r, settlement_value = v.sv, settled_at = v.ts, collected_at = now()
                                     FROM (VALUES %s) AS v(ticker, p, vol, r, sv, ts) WHERE c.ticker = v.ticker""",
                           vals, template="(%s, %s::numeric, %s::numeric, %s, %s::numeric, %s::timestamptz)")
            out["settled"] = len(vals)
    conn.commit()
    return out
