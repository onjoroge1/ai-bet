"""Paper combos of player props: legs chosen by price or by recent average, one book, different games."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from snapbet_pipeline import prop_tickets as pt

NOW = datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc)      # 18:30 ET
TIP = NOW + timedelta(minutes=45)
BOOKS = ("fanduel", "draftkings", "betmgm", "bovada")


def quotes(event, player, odds, line=20.5, market="player_points"):
    """One row per book; odds = {book: (over, under)}, every other book quotes 1.91 / 1.91."""
    return [{"sport_key": pt.SPORT, "event_id": event, "commence_time": TIP, "bookmaker": b, "market": market,
             "player_name": player, "line": line, "over_price": odds.get(b, (1.91, 1.91))[0],
             "under_price": odds.get(b, (1.91, 1.91))[1]} for b in BOOKS]


def key(event, player, line=20.5, market="player_points"):
    return (event, market, pt._name(player), line)


def test_leg_worth_is_the_average_of_other_books_and_kalshi():
    legs = pt.candidate_legs(quotes("g1", "A One", {"bovada": (2.10, 1.75)}), {key("g1", "A One"): 0.52})
    leg = next(l for l in legs if l["book"] == "bovada" and l["side"] == "over")
    assert leg["books_prob"] == 0.5 and leg["kalshi_prob"] == 0.52 and leg["fair_prob"] == 0.51    # own quote left out
    assert leg["ev"] == pytest.approx(0.51 * 2.10 - 1, abs=1e-4) and leg["n_books"] == 3
    under = next(l for l in legs if l["book"] == "bovada" and l["side"] == "under")
    assert under["fair_prob"] == pytest.approx(0.49)


def test_price_rule_needs_kalshi_and_enough_books():
    rows = quotes("g1", "A One", {"bovada": (2.30, 1.65)}) + quotes("g2", "B Two", {"bovada": (2.30, 1.65)})
    assert pt.choose(pt.candidate_legs(rows, {}), 2, "price") is None                   # no Kalshi price
    kal = {key("g1", "A One"): 0.5, key("g2", "B Two"): 0.5}
    assert pt.candidate_legs([r for r in rows if r["bookmaker"] != "betmgm"], kal) == []     # two other books
    assert len(pt.choose(pt.candidate_legs(rows, kal), 2, "price")) == 2


def test_absurd_gap_is_treated_as_a_wrong_line():
    rows = quotes("g1", "A One", {"bovada": (3.5, 1.3)}) + quotes("g2", "B Two", {"bovada": (3.5, 1.3)})
    kal = {key("g1", "A One"): 0.5, key("g2", "B Two"): 0.5}
    assert pt.choose(pt.candidate_legs(rows, kal), 2, "price") is None                  # +75% is not value


def test_ticket_is_one_book_and_one_leg_per_game():
    rows = (quotes("g1", "A One", {"bovada": (2.20, 1.70), "fanduel": (2.12, 1.75)})
            + quotes("g1", "A Two", {"bovada": (2.30, 1.65)})                           # same game, better price
            + quotes("g2", "B One", {"fanduel": (2.12, 1.75)}))
    kal = {key("g1", "A One"): 0.5, key("g1", "A Two"): 0.5, key("g2", "B One"): 0.5}
    picked = pt.choose(pt.candidate_legs(rows, kal), 2, "price")
    assert {l["book"] for l in picked} == {"fanduel"}               # bovada has two legs, but from one game
    assert {l["event_id"] for l in picked} == {"g1", "g2"}
    assert pt.choose(pt.candidate_legs(rows, kal), 3, "price") is None


def test_average_rule_ranks_by_how_often_the_side_landed():
    rows = quotes("g1", "A One", {}) + quotes("g2", "B Two", {}) + quotes("g3", "C Three", {})
    over = {"A One": 0.9, "B Two": 0.2, "C Three": 0.6}
    picked = pt.choose(pt.candidate_legs(rows, {}, lambda r: over[r["player_name"]]), 2, "last10")
    assert [(l["player"], l["side"], l["hit_rate"]) for l in picked] == [("A One", "over", 0.9), ("B Two", "under", 0.8)]
    assert picked[0]["ev"] is None and picked[0]["fair_prob"] == 0.5
    assert pt.choose(pt.candidate_legs(rows, {}, lambda r: None), 2, "last10") is None


def test_hit_rate_needs_ten_games():
    games = [{"points": p} for p in (25, 30, 10, 21, 20, 22, 23, 24, 19, 26)]
    assert pt.hit_rate(games, "points", 20.5) == 0.7
    assert pt.hit_rate(games[:9], "points", 20.5) is None


def test_kalshi_probs_ignore_wide_or_one_sided_quotes():
    rows = [("e", "player_points", "José Doe Jr.", 20.5, 0.50, 0.54), ("e", "player_points", "Wide", 20.5, 0.40, 0.60),
            ("e", "player_points", "NoBid", 20.5, 0.0, 0.02)]
    assert pt.kalshi_probs(rows) == {("e", "player_points", "josedoe", 20.5): pytest.approx(0.52)}


def _leg(event, player, side, odds=2.0, line=20.5):
    return {"event_id": event, "market": "player_points", "player": player, "side": side, "line": line, "odds": odds}


def test_grading_void_push_and_missing_box_score():
    legs = [_leg("g1", "A", "over", 2.0), _leg("g2", "B", "under", 1.5)]
    box = {"g1": {"a": {"points": 25}}, "g2": {"b": {"points": 12}}}
    assert pt.grade_legs(legs, box) == {"results": ["won", "won"], "legs_won": 2, "won": True, "pnl": 2.0}
    assert pt.grade_legs(legs, {**box, "g2": {}}) is None                                   # game not in yet
    dnp = pt.grade_legs(legs, {**box, "g2": {"b": None}})                                   # did not play: leg drops out
    assert dnp["results"] == ["won", "void"] and dnp["won"] is True and dnp["pnl"] == 1.0
    lost = pt.grade_legs(legs, {**box, "g1": {"a": {"points": 9}}})
    assert lost["won"] is False and lost["pnl"] == -1.0
    push = pt.grade_legs([_leg("g1", "A", "over", 2.0, line=25)], box)
    assert push == {"results": ["void"], "legs_won": 0, "won": None, "pnl": 0.0}


def test_closing_prob_needs_every_leg():
    legs = [_leg("g1", "A", "over"), _leg("g2", "B", "under")]
    close = {key("g1", "A"): 0.55, key("g2", "B"): 0.40}
    assert pt.closing_prob(legs, close) == pytest.approx(0.55 * 0.60)
    assert pt.closing_prob(legs, {key("g1", "A"): 0.55}) is None


# ------------------------------------------------------------------ end to end (needs the test database)

def _seed(conn):
    with conn.cursor() as cur:
        for ev, player in (("g1", "A One"), ("g2", "B Two")):
            cur.execute("""INSERT INTO multisport_fixtures (sport, sport_key, event_id, home_team, away_team, commence_time)
                           VALUES ('basketball', %s, %s, %s, %s, %s)""", (pt.SPORT, ev, f"H {ev}", f"V {ev}", TIP))
            for r in quotes(ev, player, {"bovada": (2.30, 1.65)}):
                cur.execute("""INSERT INTO multisport_player_props (sport_key, event_id, commence_time, home_team, away_team,
                                   bookmaker, market, player_name, line, over_price, under_price, ts_recorded)
                               VALUES (%s,%s,%s,'H','V',%s,%s,%s,%s,%s,%s,%s)""",
                            (pt.SPORT, ev, TIP, r["bookmaker"], r["market"], player, r["line"], r["over_price"],
                             r["under_price"], NOW - timedelta(minutes=2)))
            cur.execute("""INSERT INTO multisport_kalshi_markets (ticker, event_ticker, series_ticker, sport_key, event_id,
                               market_type, player_name, strike) VALUES (%s, %s, 'S', %s, %s, 'player_points', %s, 20.5)""",
                        (f"T-{ev}", f"E-{ev}", pt.SPORT, ev, player))
            for ts, bid, ask in ((NOW - timedelta(minutes=3), 0.49, 0.51), (TIP - timedelta(minutes=5), 0.54, 0.56),
                                 (TIP + timedelta(minutes=5), 0.90, 0.92)):                  # in play: never used
                cur.execute("""INSERT INTO multisport_kalshi_snapshots (sport_key, event_id, kalshi_ticker, kalshi_event,
                                   yes_bid, yes_ask, ts_recorded) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                            (pt.SPORT, ev, f"T-{ev}", f"E-{ev}", bid, ask, ts))
    conn.commit()


def test_prop_tickets_are_written_once_and_graded(conn):
    from snapbet_pipeline import tickets
    _seed(conn)
    assert pt.build(conn, now=TIP + timedelta(minutes=1))["status"] == "too_few_games"       # started
    b = pt.build(conn, now=NOW)
    assert b["variants"] == ["props2_price"] and b["kalshi_lines"] == 2
    assert pt.build(conn, now=NOW + timedelta(minutes=10))["written"] == 0                    # locked
    assert tickets.settle(conn) == {"open": 0, "settled": 0}                                  # not its tickets
    assert pt.settle(conn, now=TIP) == {"open": 1, "settled": 0}
    with conn.cursor() as cur:
        cur.execute("UPDATE multisport_fixtures SET status = 'finished', outcome = 'H'")
        for ev, player, pts in (("g1", "A One", 30), ("g2", "B Two", 24)):
            cur.execute("""INSERT INTO multisport_player_boxscores (sport_key, espn_event_id, event_id, game_time, team,
                               opponent, is_home, player_id, player_name, starter, did_not_play, minutes, points)
                           VALUES (%s,%s,%s,%s,'H','V',TRUE,%s,%s,TRUE,FALSE,30,%s)""",
                        (pt.SPORT, ev, ev, TIP, player, player, pts))
    conn.commit()
    assert pt.settle(conn, now=TIP + timedelta(hours=4)) == {"open": 1, "settled": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT book, price::float, won, pnl_1u::float, closing_fair_prob::float, legs FROM multisport_shadow_tickets")
        book, price, won, pnl, closing, legs = cur.fetchone()
    legs = json.loads(legs) if isinstance(legs, str) else legs
    assert (book, price, won, pnl) == ("bovada", 5.29, True, 4.29) and [l["result"] for l in legs] == ["won", "won"]
    assert closing == pytest.approx(0.55 * 0.55)                                              # last quote before the start
    rep = tickets.report(conn)["props2_price"]
    assert rep["n"] == 1 and rep["won"] == 1 and rep["closing_line_value"] == pytest.approx(5.29 * 0.3025 - 1, abs=1e-3)
