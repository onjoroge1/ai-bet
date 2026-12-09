"""Shadow scoring: candidates are scored unpublished, locked at first look, graded after the final."""
from __future__ import annotations

from datetime import timedelta

import pytest

from snapbet_pipeline import shadow
from snapbet_pipeline.collect import collect_odds
from snapbet_pipeline.results import collect_results
from snapbet_pipeline.training_sync import sync_training

from .factories import FakeOddsApi, odds_event, score_event, synthetic_season
from .test_pipeline_integration import NFL, _count, load_season


def test_grade_compares_candidate_with_market_and_close():
    # candidate leans home on game 1 (wins, close moves toward it) and away on game 2 (loses, close moves away)
    g = shadow.grade(model=[0.60, 0.40, 0.505], market=[0.50, 0.50, 0.50], closing=[0.55, 0.52, None],
                     home_won=[True, True, False])
    assert g["n"] == 3 and g["verdict"].startswith("too few games")
    assert g["market_logloss"] == pytest.approx(0.6931, abs=1e-4)
    assert g["leans"]["n"] == 2                                  # the 0.005 gap is not a lean
    assert g["leans"]["hit_rate"] == 0.5 and g["leans"]["market_expected_hit_rate"] == 0.5
    assert g["leans"]["roi_at_fair_price"] == pytest.approx(0.0)   # one win at 2.0, one loss
    assert g["leans"]["mean_clv"] == pytest.approx((0.55 / 0.5 - 1 + 0.48 / 0.5 - 1) / 2, abs=1e-4)
    assert g["leans"]["close_moved_toward_rate"] == 0.5
    assert shadow.grade([], [], [], [])["n"] == 0


def test_grade_verdict_needs_sample_and_two_standard_errors():
    n = shadow.MIN_VERDICT_N
    won = [i % 4 != 0 for i in range(n)]                         # home wins 75%
    ahead = shadow.grade([0.75] * n, [0.5] * n, [0.5] * n, won)
    assert ahead["verdict"] == "ahead of the market" and ahead["gain"] > 0
    behind = shadow.grade([0.25] * n, [0.5] * n, [0.5] * n, won)
    assert behind["verdict"] == "behind the market"
    same = shadow.grade([0.5] * n, [0.5] * n, [0.5] * n, won)
    assert same["verdict"] == "no measurable difference from the market" and same["leans"]["n"] == 0


def test_shadow_train_score_settle_report(conn):
    api = FakeOddsApi()
    games = synthetic_season(n_teams=20, n_weeks=16)
    load_season(conn, api, games)
    sync_training(conn, NFL)

    assert shadow.score_upcoming(conn, NFL)["status"] == "no_shadow_model"
    t = shadow.train_shadow(conn, NFL)
    assert t["status"] == "ok" and set(t["backtest"]) == set(shadow.CANDIDATES)
    assert all(b["n"] > 0 and b["market_logloss"] > 0 for b in t["backtest"].values())
    assert shadow.train_shadow(conn, NFL)["status"] == "skipped"   # nothing retrained since
    assert shadow.train_shadow(conn, NFL, force=True)["status"] == "ok"
    assert _count(conn, "SELECT COUNT(*) FROM multisport_shadow_models") == 2   # every run kept

    now = max(g["commence"] for g in games) + timedelta(days=4)
    upcoming = synthetic_season(n_teams=20, n_weeks=1, start=now + timedelta(days=3), seed=99)

    def quote(shift):
        return [odds_event(g["event_id"], NFL, g["home"], g["away"], g["commence"],
                           min(0.95, max(0.05, g["p_home"] + shift)), g["spread"], g["total"]) for g in upcoming]

    api.odds[NFL] = quote(0.0)
    collect_odds(conn, api.client(), [NFL], now=now)
    s1 = shadow.score_upcoming(conn, NFL, now=now)
    n_cand = len(shadow.CANDIDATES)
    assert s1["games"] == 10 and s1["rows"] == 10 * n_cand
    # nothing is published
    assert _count(conn, 'SELECT COUNT(*) FROM "MultisportMatch"') == 0
    assert _count(conn, "SELECT COUNT(*) FROM multisport_pick_ledger") == 0

    # the line moves; a second look refreshes the last look and leaves the first one locked
    api.odds[NFL] = quote(0.05)
    later = now + timedelta(days=2)
    collect_odds(conn, api.client(), [NFL], now=later)
    shadow.score_upcoming(conn, NFL, now=later)
    assert _count(conn, "SELECT COUNT(*) FROM multisport_shadow_picks") == 10 * n_cand
    with conn.cursor() as cur:
        cur.execute("""SELECT first_scored_at, last_scored_at, market_home_first, market_home_last, n_scores,
                              model_home_first
                         FROM multisport_shadow_picks WHERE event_id = %s AND candidate = 'anchor_r10'""",
                    (upcoming[0]["event_id"],))
        first_at, last_at, m_first, m_last, n_scores, p_first = cur.fetchone()
    assert first_at == now and last_at == later and n_scores == 2
    assert float(m_last) > float(m_first) and 0 < float(p_first) < 1

    assert shadow.settle(conn, NFL) == {"games": 0, "rows": 0, "without_closing_line": 0}
    assert shadow.report(conn, NFL)["open_games"] == 10

    api.scores[NFL] = [score_event(g["event_id"], NFL, g["home"], g["away"], g["commence"],
                                   g["home_score"], g["away_score"]) for g in upcoming]
    collect_results(conn, api.client(), [NFL], now=upcoming[-1]["commence"] + timedelta(hours=4))
    st = shadow.settle(conn, NFL)
    assert st == {"games": 10, "rows": 10 * n_cand, "without_closing_line": 0}
    assert shadow.settle(conn, NFL)["rows"] == 0                  # idempotent
    # a settled row is never rescored
    shadow.score_upcoming(conn, NFL, now=later)
    assert _count(conn, "SELECT MAX(n_scores) FROM multisport_shadow_picks") == 2

    rep = shadow.report(conn, NFL)
    assert rep["open_games"] == 0 and list(rep["candidates"]) == list(shadow.CANDIDATES)
    c = rep["candidates"]["anchor_r10"]
    assert c["first_look"]["n"] == 10 and c["last_look"]["n"] == 10
    assert c["first_look"]["closing_logloss"] == c["last_look"]["market_logloss"]   # close = last snapshot
    assert c["first_look"]["verdict"].startswith("too few games") and c["backtest"]["n"] > 0
