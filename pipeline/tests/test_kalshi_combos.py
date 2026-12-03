"""Kalshi combos: which markets are kept, how legs are priced, and the paged collection."""
from datetime import datetime, timedelta, timezone

import pytest

from snapbet_pipeline.prop_analysis import kalshi_combos as kc


@pytest.fixture(autouse=True)
def keep_every_ticker(monkeypatch):
    monkeypatch.setattr(kc, "SAMPLE_ONE_IN", 1)

T0 = datetime(2026, 11, 28, 23, 0, tzinfo=timezone.utc)
A = "KXNBAAST-26NOV28PHIHOU-HOUASENGUN28-4"
P = "KXNBAPTS-26NOV28PHIHOU-HOUASENGUN28-15"
G = "KXNBAGAME-26NOV28PHIHOU-HOU"


def market(ticker, legs, volume="10.00", result="yes", settled=T0 + timedelta(hours=5), price="0.5000"):
    return {"ticker": ticker, "mve_collection_ticker": "KXMVECROSSCATEGORY-R", "volume_fp": volume, "result": result,
            "created_time": T0.isoformat(), "close_time": settled.isoformat(), "settlement_ts": settled.isoformat(),
            "last_price_dollars": price, "settlement_value_dollars": "1.0000" if result == "yes" else "0.0000",
            "mve_selected_legs": [{"market_ticker": t, "side": s} for t, s in legs]}


def test_combo_row_keeps_traded_nba_nfl_combos_only():
    row = kc.combo_row(market("C1", [(A, "yes"), (P, "yes"), (G, "no")]))
    assert row["n_legs"] == 3 and row["sports"] == ["nba"] and row["n_games"] == 1
    assert row["repeat_player_legs"] == 1 and row["legs"][2] == f"{G}|no"
    assert kc.combo_row(market("C2", [(A, "yes"), (P, "yes")], volume="0.00")) is None            # never traded
    assert kc.combo_row(market("C3", [(A, "yes"), ("KXNHLGAME-26NOV28BOSVAN-BOS", "yes")])) is None  # other sport
    assert kc.combo_row(market("C4", [(A, "yes")])) is None
    assert kc.combo_row(market("C8", [(A, "yes")] * 9)) is None                                  # too many legs


def test_sample_is_a_fixed_quarter(monkeypatch):
    monkeypatch.setattr(kc, "SAMPLE_ONE_IN", 4)
    kept = [kc.sampled(f"KXMVECROSSCATEGORY-S{i}") for i in range(4000)]
    assert 800 < sum(kept) < 1200 and kept == [kc.sampled(f"KXMVECROSSCATEGORY-S{i}") for i in range(4000)]


def test_price_legs_uses_the_last_quote_before_creation():
    row = kc.combo_row(market("C1", [(A, "yes"), (G, "no")]))
    quotes = {A: [(T0 - timedelta(hours=2), 0.70, 0.74), (T0 - timedelta(minutes=30), 0.80, 0.84),
                  (T0 + timedelta(minutes=5), 0.10, 0.12)],                     # after creation: ignored
              G: [(T0 - timedelta(hours=1), 0.58, 0.62)]}
    kc.price_legs(row, quotes)
    assert row["legs_quoted"] == 2
    assert abs(row["leg_mid_product"] - 0.82 * 0.40) < 1e-9
    assert abs(row["leg_ask_product"] - 0.84 * 0.42) < 1e-9
    stale = kc.combo_row(market("C5", [(A, "yes"), (G, "no")]))
    kc.price_legs(stale, {A: quotes[A], G: [(T0 - timedelta(hours=5), 0.58, 0.62)]})
    assert stale["legs_quoted"] == 1 and stale["leg_mid_product"] is None


class Resp:
    status_code = 200

    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


def test_collect_pages_until_since_and_stores_priced_rows(conn):
    with conn.cursor() as cur:
        for tk, bid, ask in ((A, 0.80, 0.84), (P, 0.76, 0.80)):
            cur.execute("""INSERT INTO multisport_kalshi_snapshots (sport_key, event_id, kalshi_ticker, kalshi_event,
                               game_key, market_type, line, yes_bid, yes_ask, last_price, ts_recorded, quote_source)
                           VALUES ('basketball_nba', 'ev1', %s, 'E', 'X', 'player_points', 1, %s, %s, 0.5, %s, 'live')""",
                        (tk, bid, ask, T0 - timedelta(minutes=20)))
    conn.commit()
    old = T0 - timedelta(days=2)
    pages = [{"cursor": "p2", "markets": [market("C1", [(A, "yes"), (P, "yes")], price="0.7000"),
                                          market("C2", [(A, "yes"), (P, "yes")], volume="0")]},
             {"cursor": "p3", "markets": [market("C6", [(A, "yes"), (G, "yes")], result="no", settled=old)]},
             {"cursor": "p4", "markets": [market("C7", [(A, "yes"), (P, "no")])]}]
    calls = []

    def fetch(url, params=None, timeout=None):
        calls.append(params.get("cursor"))
        return Resp(pages[len(calls) - 1])

    now = T0 + timedelta(hours=6)
    out = kc.collect(conn, since=T0, now=now, fetch=fetch, sleep=lambda s: None)
    assert calls == [None, "p2"] and out["stored"] == 2 and out["reached_since"]     # page 2 is older than `since`
    with conn.cursor() as cur:
        cur.execute("SELECT ticker, last_price::float, legs_quoted, leg_mid_product::float, result FROM "
                    "multisport_kalshi_combos ORDER BY ticker")
        rows = cur.fetchall()
    assert rows[0][:3] == ("C1", 0.7, 2) and abs(rows[0][3] - 0.82 * 0.78) < 1e-9
    assert rows[1][0] == "C6" and rows[1][2] == 1 and rows[1][3] is None and rows[1][4] == "no"
    # a later run with no `since` starts a margin before the newest stored combo and updates in place
    calls.clear()
    out = kc.collect(conn, now=now, fetch=fetch, sleep=lambda s: None)
    assert out["stored"] == 2 and calls == [None, "p2"]


def test_collect_keeps_stored_rows_when_kalshi_fails(conn):
    class Bad:
        status_code = 504

    calls = []

    def fetch(url, params=None, timeout=None):
        calls.append(1)
        return Resp({"cursor": "p2", "markets": [market("C1", [(A, "yes"), (P, "yes")])]}) if len(calls) == 1 else Bad()

    out = kc.collect(conn, since=T0, now=T0 + timedelta(hours=6), fetch=fetch, sleep=lambda s: None)
    assert out["stored"] == 1 and "504" in out["error"] and not out["reached_since"] and len(calls) == 4


def test_collect_trades_samples_pregame_marks_and_settle_fills_results(conn, monkeypatch):
    monkeypatch.setattr(kc, "TRADE_SLICE", timedelta(minutes=20))
    tip = T0 + timedelta(hours=1)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO multisport_fixtures (sport, sport_key, event_id, home_team, away_team, commence_time)
                       VALUES ('basketball', 'basketball_nba', 'ev1', 'Houston Rockets', 'Philadelphia 76ers', %s)""", (tip,))
        for tk, bid, ask in ((A, 0.80, 0.84), (P, 0.76, 0.80)):
            cur.execute("""INSERT INTO multisport_kalshi_snapshots (sport_key, event_id, kalshi_ticker, kalshi_event,
                               game_key, market_type, line, yes_bid, yes_ask, last_price, ts_recorded, quote_source)
                           VALUES ('basketball_nba', 'ev1', %s, 'E', 'X', 'player_points', 1, %s, %s, 0.5, %s, 'live')""",
                        (tk, bid, ask, T0 - timedelta(minutes=50)))
    conn.commit()
    # marks every 20 minutes, only within 3 h before the tip: none after it
    assert kc.slice_marks(conn, T0 - timedelta(minutes=45), T0 + timedelta(hours=3)) == [
        T0 - timedelta(minutes=40) + i * kc.TRADE_SLICE for i in range(5)]
    traded = (T0 - timedelta(minutes=25)).isoformat()
    # like Kalshi's: the scheduled close is days after the game, though the combo settles when the game ends
    open_market = dict(market("KXMVECROSSCATEGORY-C1", [(A, "yes"), (P, "yes")], result=""), settlement_ts=None,
                       close_time=(T0 + timedelta(days=8)).isoformat())
    state = {"markets": [open_market, market("KXMVECROSSCATEGORY-C3", [(A, "yes"), ("KXNHLGAME-26NOV28BOSVAN-BOS", "yes")])]}
    calls = []

    def fetch(url, params=None, timeout=None):
        calls.append((url.rsplit("/", 1)[-1], params))
        if url.endswith("trades"):
            return Resp({"trades": [
                {"ticker": "KXMVECROSSCATEGORY-C1", "yes_price_dollars": "0.7000", "count_fp": "5.00",
                 "taker_side": "yes", "created_time": (T0 - timedelta(minutes=21)).isoformat()},
                {"ticker": "KXBTC15M-X", "yes_price_dollars": "0.5", "count_fp": "1", "created_time": traded},
                {"ticker": "KXMVECROSSCATEGORY-C3", "yes_price_dollars": "0.2", "count_fp": "1", "created_time": traded},
                {"ticker": "KXMVECROSSCATEGORY-C1", "yes_price_dollars": "0.6500", "count_fp": "9.00",
                 "taker_side": "no", "created_time": traded}]})
        return Resp(state)

    now = T0 - timedelta(minutes=5)
    out = kc.collect_trades(conn, since=T0 - timedelta(minutes=45), now=now, fetch=fetch, sleep=lambda s: None)
    assert out["marks"] == 2 and out["stored"] == 1                      # second mark: C1 is already stored
    assert [c[0] for c in calls] == ["trades", "markets", "trades", "markets"]
    assert calls[1][1]["tickers"] == "KXMVECROSSCATEGORY-C1,KXMVECROSSCATEGORY-C3" and "C1" not in calls[3][1]["tickers"]
    with conn.cursor() as cur:
        cur.execute("SELECT trade_price::float, trade_count::float, taker_side, leg_mid_product::float, result "
                    "FROM multisport_kalshi_combos")
        rows = cur.fetchall()
    assert rows == [(0.65, 9.0, "no", pytest.approx(0.82 * 0.78), None)]  # the earliest sampled trade; legs at trade time
    with conn.cursor() as cur:
        cur.execute("SELECT leg_quote_age_min::float FROM multisport_kalshi_combos")
        assert cur.fetchone()[0] == 25.0                                  # quotes 50 min before the tip, trade 25 min before
    assert kc.settle(conn, now=T0 + timedelta(hours=1), fetch=fetch, sleep=lambda s: None)["checked"] == 0  # too soon
    state["markets"] = [market("KXMVECROSSCATEGORY-C1", [(A, "yes"), (P, "yes")], result="yes", price="0.9900")]
    assert kc.settle(conn, now=T0 + timedelta(hours=6), fetch=fetch, sleep=lambda s: None)["settled"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT result, trade_price::float, last_price::float FROM multisport_kalshi_combos")
        assert cur.fetchall() == [("yes", 0.65, 0.99)]
    assert kc.settle(conn, now=T0 + timedelta(hours=7), fetch=fetch, sleep=lambda s: None)["checked"] == 0


def test_collect_history_keeps_every_trade_once_the_window_has_passed(conn):
    traded = T0 - timedelta(minutes=25)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO multisport_kalshi_combos (ticker, n_legs, legs, sports, n_games, repeat_player_legs,
                           created_time, trade_time, trade_price) VALUES ('C1', 2, %s, '{nba}', 1, 1, %s, %s, 0.65)""",
                    ([f"{A}|yes", f"{P}|yes"], traded, traded))
    conn.commit()
    calls = []

    def trade(i, minutes, price):
        return {"trade_id": f"t{i}", "ticker": "C1", "created_time": (traded + timedelta(minutes=minutes)).isoformat(),
                "yes_price_dollars": price, "count_fp": "5.00", "taker_side": "yes"}

    def fetch(url, params=None, timeout=None):
        calls.append(params)
        if "cursor" in params:
            return Resp({"trades": [trade(1, 0, "0.6500")]})
        return Resp({"cursor": "p2", "trades": [trade(3, 40, "0.9000"), trade(2, 10, "0.7000"),
                                                 dict(trade(9, 5, "0.1"), ticker="OTHER")]})

    assert kc.collect_history(conn, now=traded + timedelta(hours=1), fetch=fetch, sleep=lambda s: None)["combos"] == 0
    out = kc.collect_history(conn, now=traded + timedelta(hours=4), fetch=fetch, sleep=lambda s: None)
    assert out == {"combos": 1, "trades": 3}
    assert calls[0]["ticker"] == "C1" and calls[0]["max_ts"] == int((traded + kc.HISTORY_AFTER).timestamp())
    with conn.cursor() as cur:
        cur.execute("SELECT trade_id, yes_price::float FROM multisport_kalshi_combo_trades ORDER BY created_time")
        assert cur.fetchall() == [("t1", 0.65), ("t2", 0.7), ("t3", 0.9)]
        cur.execute("SELECT trades_through FROM multisport_kalshi_combos")
        assert cur.fetchone()[0] == traded + kc.HISTORY_AFTER
    assert kc.collect_history(conn, now=traded + timedelta(hours=5), fetch=fetch, sleep=lambda s: None)["combos"] == 0
