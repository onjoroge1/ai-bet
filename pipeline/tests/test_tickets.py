"""Paper combo tickets: written once a day per variant, graded on price, closing line and result."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from snapbet_pipeline import tickets
from snapbet_pipeline.collect import collect_odds
from snapbet_pipeline.results import collect_results

from .factories import FakeOddsApi, odds_event, score_event
from .test_pipeline_integration import NFL, _count


def test_variants_cover_leg_counts_and_pricings():
    names = [v[0] for v in tickets.variants()]
    assert names == ["top2_consensus", "top2_best_book", "top3_consensus", "top3_best_book",
                     "top5_consensus", "top5_best_book"]


def test_best_single_book_needs_one_book_for_every_leg():
    legs = [{"event_id": "a", "side": "H"}, {"event_id": "b", "side": "A"}]
    books = {"a": {"x": {"H": 1.30, "A": 3.4}, "y": {"H": 1.40, "A": 3.0}, "z": {"H": 1.50, "A": 2.8}},
             "b": {"x": {"H": 3.0, "A": 1.35}, "y": {"H": 3.2, "A": 1.25}}}
    book, odds = tickets.best_single_book(legs, books)          # z has the best leg a but does not quote b
    assert book == "x" and odds == [1.30, 1.35]                 # 1.755 beats y's 1.75
    assert tickets.best_single_book(legs, {"a": books["a"], "b": {"q": {"H": 3.0, "A": 1.3}}}) is None
    assert tickets.best_single_book(legs, {"a": {"x": {"H": None, "A": 3.0}}, "b": {"x": {"H": 3.0, "A": 1.3}}}) is None


def test_grade_reports_expected_and_realized_return():
    # two tickets at 2.0 with fair probability 0.45: expected return -10% each; one wins
    g = tickets.grade([(0.45, -0.10, -0.08, True, 1.0), (0.45, -0.10, None, False, -1.0)])
    assert g["n"] == 2 and g["won"] == 1 and g["hit_rate"] == 0.5 and g["expected_hit_rate"] == 0.45
    assert g["expected_return"] == pytest.approx(-0.10) and g["realized_return"] == 0.0
    assert g["closing_line_value"] == pytest.approx(-0.08) and g["verdict"].startswith("too few tickets")
    assert tickets.grade([])["n"] == 0
    n = tickets.MIN_VERDICT_N
    assert tickets.grade([(0.4, -0.1, None, False, -1.0)] * n)["verdict"] == "losing beyond luck"
    mixed = [(0.5, -0.05, None, i % 2 == 0, 1.0 if i % 2 == 0 else -1.0) for i in range(n)]
    assert tickets.grade(mixed)["verdict"] == "result within luck; judge by expected return"


def test_tickets_are_written_once_then_graded(conn):
    api = FakeOddsApi()
    now = datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc)          # Sunday 11:00 ET
    kick = now + timedelta(hours=4)
    games = [(f"tk-{i}", f"Home {i}", f"Away {i}", p) for i, p in enumerate([0.85, 0.80, 0.75, 0.55])]
    api.odds[NFL] = [odds_event(e, NFL, h, a, kick, p, -6.5, 44.5) for e, h, a, p in games]
    collect_odds(conn, api.client(), [NFL], now=now)

    early = tickets.build(conn, [NFL], now=now - timedelta(hours=3))  # 08:00 ET
    assert early["status"] == "too_early" and early["written"] == 0
    b = tickets.build(conn, [NFL], now=now)
    assert b["qualifying_picks"] == 3                                  # the 55% favourite is not a pick
    assert b["variants"] == ["top2_consensus", "top2_best_book", "top3_consensus", "top3_best_book"]
    assert tickets.build(conn, [NFL], now=now + timedelta(hours=1))["written"] == 0   # locked
    assert _count(conn, "SELECT COUNT(*) FROM multisport_pick_ledger") == 0           # nothing published

    with conn.cursor() as cur:
        cur.execute("""SELECT variant, n_legs, book, price::float, fair_prob::float, cost::float, legs
                         FROM multisport_shadow_tickets ORDER BY variant""")
        rows = {r[0]: r for r in cur.fetchall()}
    cons, best = rows["top3_consensus"], rows["top3_best_book"]
    assert cons[2] is None and best[2] is not None
    assert best[3] >= cons[3] - 0.02 and cons[5] < 0                    # margin makes the ticket cost money
    assert cons[5] == pytest.approx(cons[3] * cons[4] - 1, abs=1e-3)
    assert [l["side"] for l in cons[6]] == ["H", "H", "H"]
    assert rows["top3_consensus"][5] < rows["top2_consensus"][5]        # more legs, more margin given up

    # a game that has started is never a leg
    assert tickets.build(conn, [NFL], now=kick + timedelta(minutes=5),
                         day=datetime(2026, 12, 13).date())["qualifying_picks"] == 0

    assert tickets.settle(conn) == {"open": 4, "settled": 0}
    scores = {"tk-0": (27, 10), "tk-1": (24, 20), "tk-2": (13, 17), "tk-3": (20, 3)}   # third favourite loses
    api.scores[NFL] = [score_event(e, NFL, h, a, kick, *scores[e]) for e, h, a, _ in games]
    collect_results(conn, api.client(), [NFL], now=kick + timedelta(hours=4))
    assert tickets.settle(conn) == {"open": 4, "settled": 4}
    assert tickets.settle(conn) == {"open": 0, "settled": 0}

    rep = tickets.report(conn)
    assert rep["top2_consensus"]["won"] == 1 and rep["top2_consensus"]["realized_return"] > 0
    assert rep["top3_consensus"]["won"] == 0 and rep["top3_consensus"]["realized_return"] == -1.0
    assert rep["top3_consensus"]["closing_line_value"] == pytest.approx(rep["top3_consensus"]["expected_return"], abs=1e-3)
    assert rep["top5_consensus"]["n"] == 0 and rep["top5_consensus"]["open"]["n"] == 0
