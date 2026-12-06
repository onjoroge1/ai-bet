"""Leg-pair model: ticker parsing, pair types, the fit, combo pricing and the stored combo scores."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from snapbet_pipeline.prop_analysis import leg_pairs as lp
from snapbet_pipeline.prop_analysis.model import joint_over

G = "26NOV28PHIHOU"
PTS, AST = f"KXNBAPTS-{G}-HOUASENGUN28-15", f"KXNBAAST-{G}-HOUASENGUN28-4"
PTS20 = f"KXNBAPTS-{G}-HOUASENGUN28-20"
MATE, OPP = f"KXNBAPTS-{G}-HOUKDURANT7-25", f"KXNBAPTS-{G}-PHITMAXEY0-25"


def test_parse_leg_and_pair_types():
    v = lp.parse_leg(PTS)
    assert (v.sport, v.kind, v.side, v.orient) == ("nba", "pts", 1, 1)
    assert lp.parse_leg(f"KXNBAGAME-{G}-HOU").orient == -1 and lp.parse_leg(f"KXNBASPREAD-{G}-PHI4").orient == 1
    assert lp.parse_leg(f"KXNBATOTAL-{G}-220").side is None
    assert lp.parse_leg("KXNFLREC-26NOV29NOCIN-NOCOLAVE12-4").side == 0          # 'NO' + 'CIN', not 'NOC' + 'IN'
    assert lp.parse_leg("KXNFLRSHYDS-26DEC03KCLAR-LARKWILLIAMS23-60").side == 1
    assert lp.parse_leg(f"KXNBAPRA-{G}-HOUASENGUN28-30") is None and lp.parse_leg(f"KXNBA1H-{G}-TIE") is None
    key = lambda a, b: lp.pair_key(lp.parse_leg(a), lp.parse_leg(b))
    assert key(PTS, AST) == ("nba:same_player:ast+pts", 1)
    assert key(PTS, MATE) == ("nba:team:pts+pts", 1) and key(PTS, OPP) == ("nba:opp:pts+pts", 1)
    assert key(PTS, f"KXNBAGAME-{G}-PHI") == ("nba:own:margin+pts", -1)         # the margin is Philadelphia's
    assert key(PTS, f"KXNBATOTAL-{G}-220") == ("nba:game:pts+total", 1)
    assert key(f"KXNBAGAME-{G}-PHI", f"KXNBATOTAL-{G}-220") == (None, 0)
    assert key(PTS, "KXNBAPTS-26NOV28OKCMIL-OKCJMCCAIN3-10") == (None, 0)       # another game


def test_both_prob_matches_scipy():
    for pa, pb, r in [(0.5, 0.5, 0.3), (0.8, 0.2, -0.6), (0.1, 0.9, 0.85), (0.6, 0.7, 0.0)]:
        assert float(lp.both_prob(pa, pb, r)) == pytest.approx(joint_over(pa, pb, r), abs=1e-6)


def test_fit_recovers_a_known_link_and_ignores_rare_types():
    rng = np.random.default_rng(0)
    n, rho = 4000, 0.5
    z = rng.multivariate_normal([0, 0], [[1, rho], [rho, 1]], n)
    pa, pb = rng.uniform(0.2, 0.8, n), rng.uniform(0.2, 0.8, n)
    from scipy import stats
    pairs = pd.DataFrame({"key": "nba:same_player:ast+pts", "sign": 1, "game": rng.integers(0, 80, n), "pa": pa, "pb": pb,
                          "ya": (z[:, 0] > -stats.norm.ppf(pa)) * 1.0, "yb": (z[:, 1] > -stats.norm.ppf(pb)) * 1.0})
    rare = pairs.head(lp.MIN_PAIRS - 1).assign(key="nba:opp:pts+pts")
    out = lp.fit(pd.concat([pairs, rare]))
    assert set(out) == {"nba:same_player:ast+pts"}
    assert out["nba:same_player:ast+pts"]["raw"] == pytest.approx(rho, abs=0.06)
    assert out["nba:same_player:ast+pts"]["rho"] < out["nba:same_player:ast+pts"]["raw"]      # shrunk toward 0


def test_combo_prob_nests_links_and_flips():
    rhos = {"nba:same_player:ast+pts": {"rho": 0.5}, "nba:own:margin+pts": {"rho": 0.4}}
    assert lp.combo_prob([f"{PTS}|yes", f"{MATE}|yes"], [0.6, 0.5], {}) == pytest.approx(0.30, abs=0.01)
    assert lp.combo_prob([f"{PTS}|yes", f"{PTS20}|yes"], [0.7, 0.4], rhos) == pytest.approx(0.40, abs=0.01)
    assert lp.combo_prob([f"{PTS}|yes", f"{PTS20}|no"], [0.7, 0.4], rhos) == pytest.approx(0.30, abs=0.01)
    assert lp.combo_prob([f"{PTS}|yes", f"{AST}|yes"], [0.6, 0.5], rhos) == pytest.approx(joint_over(0.6, 0.5, 0.5), abs=0.01)
    own = lp.combo_prob([f"{PTS}|yes", f"KXNBAGAME-{G}-HOU|yes"], [0.5, 0.5], rhos)
    other = lp.combo_prob([f"{PTS}|yes", f"KXNBAGAME-{G}-PHI|yes"], [0.5, 0.5], rhos)
    assert own > 0.28 > 0.22 > other and own + other == pytest.approx(0.5, abs=0.01)
    assert lp.combo_prob([f"{PTS}|yes", f"KXNBAPRA-{G}-HOUASENGUN28-30|yes"], [0.6, 0.5], rhos) is None


def test_obs_frame_keeps_one_market_per_variable_on_the_first_teams_margin():
    t = datetime(2026, 11, 28, 23, tzinfo=timezone.utc)
    df = pd.DataFrame([(PTS, t, "yes", 0.78, 0.82), (PTS20, t, "no", 0.44, 0.48), (f"KXNBAGAME-{G}-HOU", t, "yes", 0.58, 0.62),
                       (AST, t, "yes", 0.97, 0.99)], columns=["ticker", "commence_time", "result", "yes_bid", "yes_ask"])
    obs = lp.obs_frame(df).set_index("var")
    assert len(obs) == 2                                                          # 20+ kept for points; 98% leg dropped
    assert obs.loc[lp.parse_leg(PTS20), ["p", "y"]].tolist() == [pytest.approx(0.46), 0.0]
    assert obs.loc[lp.parse_leg(f"KXNBAGAME-{G}-PHI"), ["p", "y"]].tolist() == [pytest.approx(0.40), 0.0]


def test_score_combos_fills_pair_prob_walk_forward(conn):
    created = datetime(2026, 11, 28, 22, tzinfo=timezone.utc)
    with conn.cursor() as cur:
        for tk, bid, ask in ((PTS, 0.58, 0.62), (AST, 0.48, 0.52)):
            cur.execute("""INSERT INTO multisport_kalshi_snapshots (sport_key, kalshi_ticker, kalshi_event, market_type,
                               yes_bid, yes_ask, ts_recorded) VALUES ('basketball_nba', %s, 'E', 'player_points', %s, %s, %s)""",
                        (tk, bid, ask, created - timedelta(minutes=30)))
        for ticker, legs, product in (("C1", [f"{PTS}|yes", f"{AST}|yes"], 0.30),
                                      ("C2", [f"{PTS}|yes", f"KXNBAPRA-{G}-HOUASENGUN28-30|yes"], 0.2)):
            cur.execute("""INSERT INTO multisport_kalshi_combos (ticker, n_legs, legs, sports, n_games, repeat_player_legs,
                               created_time, leg_mid_product) VALUES (%s, 2, %s, '{nba}', 1, 1, %s, %s)""",
                        (ticker, legs, created, product))
    conn.commit()
    out = lp.score_combos(conn, pd.DataFrame(columns=["var", "game", "commence_time", "p", "y"]))
    assert out == {"combos": 2, "priced": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT ticker, pair_prob::float, pair_fit_through FROM multisport_kalshi_combos ORDER BY ticker")
        rows = cur.fetchall()
    assert rows[0][1] == pytest.approx(0.30, abs=0.01) and rows[1][1] is None     # no fit yet -> independent; PRA unmodelled
    assert rows[0][2] == rows[1][2] == datetime(2026, 11, 28, tzinfo=timezone.utc)
    assert lp.score_combos(conn, pd.DataFrame())["combos"] == 0                    # nothing is scored twice


def test_side_returns_charge_the_taker_fee_on_both_sides():
    r = lp.side_returns([0.25, 0.25], [1.0, 0.0])
    assert r["yes"].tolist() == [3.0, -1.0] and r["no"].tolist() == pytest.approx([-1.0, 1 / 3])
    fee = 0.07 * 0.25 * 0.75
    assert r["yes_net"].tolist() == pytest.approx([(0.75 - fee) / (0.25 + fee), -1.0])
    assert r["no_net"].tolist() == pytest.approx([-1.0, (0.25 - fee) / (0.75 + fee)])


def test_combo_eval_uses_sampled_trades_and_needs_every_leg_mapped_to_call_a_combo_pregame(conn):
    tip = datetime(2026, 11, 28, 23, tzinfo=timezone.utc)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO multisport_fixtures (sport, sport_key, event_id, home_team, away_team, commence_time)
                       VALUES ('basketball', 'basketball_nba', 'ev1', 'Houston Rockets', 'Philadelphia 76ers', %s)""", (tip,))
        for tk in (PTS, AST):
            cur.execute("""INSERT INTO multisport_kalshi_markets (ticker, event_ticker, series_ticker, sport_key,
                               event_id, market_type) VALUES (%s, 'E', 'S', 'basketball_nba', 'ev1', 'player_points')""", (tk,))
        rows = [("PRE1", [PTS, AST], 0.25, -30, "yes", 0.24, 0.26),       # before the tip, every leg mapped
                ("PRE2", [PTS, AST], 0.25, -20, "no", None, None),        # ... and no leg prices: market block only
                ("LIVE", [PTS, AST], 0.60, 15, "yes", 0.3, 0.3),          # traded after the tip
                ("UNK", [PTS, OPP], 0.20, -30, "no", 0.2, 0.2),           # one leg has no fixture
                ("LAST", [PTS, AST], None, None, "yes", 0.3, 0.3)]        # only a last price: not used at all
        for ticker, legs, price, mins, result, product, pair in rows:
            when = tip + timedelta(minutes=mins) if mins is not None else None
            cur.execute("""INSERT INTO multisport_kalshi_combos (ticker, n_legs, legs, sports, n_games, repeat_player_legs,
                               created_time, trade_time, trade_price, last_price, result, leg_mid_product, pair_prob)
                           VALUES (%s, 2, %s, '{nba}', 1, 1, %s, %s, %s, 0.9, %s, %s, %s)""",
                        (ticker, [f"{t}|yes" for t in legs], tip - timedelta(hours=1), when, price, result, product, pair))
    conn.commit()
    out = lp.combo_eval(conn)
    assert out["combos"] == 4 and out["nights"] == 1
    assert {g["group"]: g["combos"] for g in out["by_when"]} == {
        "before the games": 2, "during the games": 1, "start unknown": 1}
    m = out["market"]["all"]
    assert m["combos"] == 2 and m["avg_price"] == 0.25 and m["hit_rate"] == 0.5
    assert m["yes_return"] == 1.0 and m["no_return"] == pytest.approx(-1 / 3, abs=1e-4)
    assert m["yes_net_return"] < m["yes_return"] and m["no_net_ci90"] == [None, None]     # one night: no range
    assert out["estimates"]["all"]["combos"] == 1 and out["estimates"]["paper_pair"]["combos"] == 0
