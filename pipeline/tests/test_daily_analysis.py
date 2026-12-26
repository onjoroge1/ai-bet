"""The slow daily jobs: own connection, one failure never hides or stops the other."""
from contextlib import contextmanager
from types import SimpleNamespace as NS

import pytest

from snapbet_pipeline import cli, db


class _Cur:
    def __init__(self, row): self.row = row
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, *a): pass
    def fetchone(self): return self.row


def _conn(row=None):
    return NS(cursor=lambda: _Cur(row), commit=lambda: None, rollback=lambda: None)


def _patch(monkeypatch, backtest):
    opened, logged = [], []

    @contextmanager
    def fresh(url):
        opened.append(url)
        yield _conn()
    monkeypatch.setattr(cli.db, "analysis_connection", fresh)
    monkeypatch.setattr(cli.db, "log_run", lambda conn, job, status, *a, **k: logged.append((job, status)))
    monkeypatch.setattr(cli.prop_analysis, "backtest", backtest)
    monkeypatch.setattr(cli.prop_analysis, "report", lambda c: {"report_id": 7})
    monkeypatch.setattr(cli.leg_pairs, "run", lambda c: {"report_id": 8, "games": 3, "scored": {}, "combos": {}})
    return opened, logged


def test_one_failure_does_not_stop_the_other(monkeypatch):
    def boom(c):
        raise RuntimeError("lost it")
    opened, logged = _patch(monkeypatch, boom)
    out = cli.cmd_daily_analysis(_conn(), NS(database_url="u"), NS(force=False))
    assert out["prop_backtest"] == {"status": "error", "error": "lost it"} and out["leg_pairs"]["report_id"] == 8
    assert opened == ["u", "u"] and logged == [("prop_backtest", "error"), ("leg_pairs", "ok")]


def test_skips_when_done_today_unless_forced(monkeypatch):
    opened, _ = _patch(monkeypatch, lambda c: {})
    assert cli.cmd_daily_analysis(_conn((1,)), NS(database_url="u"), NS(force=False))["leg_pairs"]["status"] == "skipped"
    assert opened == []
    assert cli.cmd_daily_analysis(_conn((1,)), NS(database_url="u"), NS(force=True))["prop_backtest"]["report_id"] == 7


def test_a_dead_connection_does_not_hide_the_real_error(monkeypatch):
    def dead():
        raise RuntimeError("connection already closed")
    def job():
        raise ValueError("the real problem")
    with pytest.raises(ValueError, match="the real problem"):
        cli._job(NS(rollback=dead), "x", job)


def test_run_no_longer_contains_the_slow_jobs(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_job", lambda conn, name, fn: calls.append(name) or {})
    monkeypatch.setattr(cli, "minutes_since_last_odds", lambda conn: None)
    cli.cmd_run(_conn(), NS(sports=["basketball_nba"]), NS(min_collect_gap=50, ignore_season=False))
    assert "prop_backtest" not in calls and "leg_pairs" not in calls
    assert calls.index("settle") < calls.index("prop_tickets")


def test_analysis_session_survives_long_calculations(database_url):
    """With Neon's rule (a session idle inside a transaction is closed), a normal connection dies during the
    calculation and an analysis connection does not."""
    import time

    def read_compute_write(conn):
        with conn.cursor() as cur:
            cur.execute("SET idle_in_transaction_session_timeout = 200")       # Neon: 300000
            conn.commit()
            cur.execute("SELECT 1")
            time.sleep(0.6)                                                    # the calculation
            cur.execute("SELECT 2")
            return cur.fetchone()[0]

    with db.analysis_connection(database_url) as c:
        assert read_compute_write(c) == 2
    with db.connection(database_url) as c, pytest.raises(Exception):
        read_compute_write(c)
