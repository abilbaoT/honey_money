"""Freshness of every Macro series against its own calendar, and what an incomplete reading may change."""
import os
from datetime import date, datetime, timedelta

from src.fetch import sessions
from src.macro import config as macro_cfg, engine, fetch as macro_fetch

NY = sessions.NEW_YORK


def _ny(text):
    return datetime.fromisoformat(text).replace(tzinfo=NY)


def _series(end, n=260, value=20.0):
    d0 = date.fromisoformat(end)
    return [((d0 - timedelta(days=n - 1 - i)).isoformat(), value) for i in range(n)]


def test_calendar_knows_holidays_and_the_close_in_new_york():
    assert not sessions.is_session(date(2026, 12, 25))           # Christmas (Friday)
    assert not sessions.is_session(date(2026, 12, 19))           # Saturday
    assert sessions.last_closed_session(_ny("2026-12-21T16:29")) == date(2026, 12, 18)
    assert sessions.last_closed_session(_ny("2026-12-21T16:30")) == date(2026, 12, 21)
    assert sessions.last_closed_session(_ny("2026-12-26T12:00")) == date(2026, 12, 24)
    assert sessions.sessions_between(date(2026, 12, 23), date(2026, 12, 28)) == 2   # 24 and 28
    # An intraday download is stale at that session's close even within the 12 hours of the cache
    assert sessions.closed_since(_ny("2026-12-21T15:00"), now=_ny("2026-12-21T17:00"))
    assert not sessions.closed_since(_ny("2026-12-21T17:00"), now=_ny("2026-12-21T23:00"))
    assert not sessions.closed_since(_ny("2026-12-18T17:00"), now=_ny("2026-12-19T10:00"))


def test_short_session_expires_intraday_cache_and_releases_the_daily_bar(monkeypatch):
    from src.fetch import market_data

    for day in ("2025-07-03", "2026-11-27", "2026-12-24"):
        before, after = _ny(day + "T13:29"), _ny(day + "T13:30")
        assert sessions.last_closed_session(before) < before.date()
        assert sessions.closed_since(before, after)
        monkeypatch.setattr(market_data, "_now_new_york", lambda: after)
        assert market_data.closed_cutoff(day) == day
    assert sessions.last_closed_session(_ny("2026-07-02T13:30")) == date(2026, 7, 1)


def test_reading_does_not_peek_at_intraday_quotes_or_unpublished_data():
    data = {"vix": [("2026-12-18", 15), ("2026-12-21", 50)],
            "nfci": [("2026-12-11", 0.1), ("2026-12-18", 1.5)]}
    snap = engine.evaluate(data, "2026-12-21", internal={}, now=_ny("2026-12-21T11:00"))
    assert snap["tactical"]["vix"]["value"] == 15
    assert snap["freshness"]["nfci"]["observed"] == "2026-12-11"
    assert not snap["complete"] and "50" not in snap["deep_context_line"]


def test_daily_market_series_on_both_sides_of_the_tolerance():
    cfg = macro_cfg.load()
    fri = {"vix": _series("2026-12-18")}
    morning = engine.series_freshness(fri, "2026-12-21", cfg, now=_ny("2026-12-21T10:00"))["vix"]
    assert morning["status"] == "current" and morning["expected"] == "2026-12-18" and morning["behind"] == 0
    evening = engine.series_freshness(fri, "2026-12-21", cfg, now=_ny("2026-12-21T17:00"))["vix"]
    assert evening["status"] == "current" and evening["behind"] == 1          # equal to the tolerance
    late = engine.series_freshness(fri, "2026-12-22", cfg, now=_ny("2026-12-22T17:00"))["vix"]
    assert late["status"] == "stale" and late["behind"] == 2                  # beyond it
    assert late["next_publication"] == "2026-12-23"


def test_holiday_is_not_a_stale_source_and_missing_is_not_zero():
    cfg = macro_cfg.load()
    fresh = engine.series_freshness({"vix": _series("2026-12-24")}, "2026-12-25", cfg, now=_ny("2026-12-25T18:00"))
    assert fresh["vix"]["status"] == "market_closed"
    assert fresh["spy"]["status"] == "missing" and fresh["spy"]["observed"] is None


def test_fred_publication_lag_weekly_and_quarterly_calendars():
    cfg = macro_cfg.load()
    now = _ny("2026-12-18T17:00")
    f = engine.series_freshness({"hy_oas": _series("2026-12-17"), "nfci": _series("2026-12-11"),
                                 "us_nominal_gdp": [("2026-07-01", 31000.0)]}, "2026-12-18", cfg, now=now)
    assert f["hy_oas"]["expected"] == "2026-12-17" and f["hy_oas"]["status"] == "current"
    assert f["hy_oas"]["published"] == "2026-12-18"
    assert f["nfci"]["expected"] == "2026-12-11" and f["nfci"]["status"] == "current"
    assert f["nfci"]["next_publication"] == "2026-12-23"
    # Quarterly data never follows a daily norm: its observation is months old and still current
    assert f["us_nominal_gdp"]["expected"] == "2026-07-01" and f["us_nominal_gdp"]["status"] == "current"
    old = engine.series_freshness({"nfci": _series("2026-12-04")}, "2026-12-23", cfg, now=_ny("2026-12-23T18:00"))
    assert old["nfci"]["status"] == "stale" and old["nfci"]["behind"] == 14


def test_stale_vix_makes_the_reading_incomplete_instead_of_current_panic():
    cfg = macro_cfg.load()
    data = {k: _series("2026-12-18") for k in ("vix3m", "spy", "qqq", "iwm", "hy_oas", "ccc_oas")}
    data["vix"] = _series("2026-12-08", value=45.0)        # an old panic reading
    snap = engine.evaluate(data, "2026-12-18", internal={}, cfg=cfg, now=_ny("2026-12-18T18:00"))
    assert snap["complete"] is False and snap["incomplete_series"] == ["vix"]
    assert snap["freshness"]["vix"]["status"] == "stale"
    data["vix"] = _series("2026-12-18")
    assert engine.evaluate(data, "2026-12-18", internal={}, cfg=cfg, now=_ny("2026-12-18T18:00"))["complete"] is True


def test_cached_download_expires_at_the_close(tmp_path, monkeypatch):
    path = tmp_path / "yahoo_VIX.csv"
    path.write_text("date,value\n2026-12-18,20\n", encoding="utf-8")
    monkeypatch.setattr(sessions, "closed_since", lambda moment, now=None: True)
    assert macro_fetch._is_fresh(path, 12) is False
    monkeypatch.setattr(sessions, "closed_since", lambda moment, now=None: False)
    assert macro_fetch._is_fresh(path, 12) is True
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime - 13 * 3600))
    assert macro_fetch._is_fresh(path, 12) is False


def _store(conn, cutoff, level, complete):
    from src import state

    snap = {"cutoff": cutoff, "macro_config_version": "2.5.0", "complete": complete,
            "incomplete_series": [] if complete else ["vix"],
            "tactical": {"alert_level": level, "alert_label": "Pánico" if level == 3 else ""},
            "technical_contract": {"alert_level": level, "stressed_tranches": level >= 2},
            "allocation": {"suggested_weights": {}}}
    state.save_macro_snapshot(conn, snap, charts={})


def test_automatic_consumers_keep_the_last_complete_reading(tmp_path, monkeypatch):
    from src import db, state
    from src.technical import bridge

    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "federales.db")
    conn = db.connect()
    today = date.today()
    _store(conn, (today - timedelta(days=2)).isoformat(), 0, True)
    _store(conn, today.isoformat(), 3, False)
    contract = bridge.load_macro_contract(today.isoformat(), conn=conn)
    assert contract["alert_level"] == 0 and contract["stressed_tranches"] is False
    assert contract["source"].endswith((today - timedelta(days=2)).isoformat())
    kinds = [t["kind"] for t in state.recommended_tasks(conn)]
    assert "macro_incomplete" in kinds and "macro_update" not in kinds
    stored = conn.execute("SELECT complete FROM macro_snapshot ORDER BY cutoff").fetchall()
    assert [r["complete"] for r in stored] == [1, 0]
    conn.close()
