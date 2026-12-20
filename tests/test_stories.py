"""The nine stories that connect the phases (plan original, «Ensayos que conectan las fases»).

Each story runs in its own SQLite file with a controlled clock (explicit cutoffs), compares SQLite before
and after, looks at what a page shows and checks the result against an independent calculation where
there is one. Repeating the last event must not change the story. The data are synthetic: they exercise
the real engine, not the user's companies."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src import i18n, user_settings
from src.db import connect
from src.screening.config.settings import settings

from tests.monitoring.test_triggers import _CRITICAL_8K, _MKT_MARCH, _mk_series, _seed_pair

DECK = "0000910521"


def _snapshot(conn, tables):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables}


def _df(rows):
    return pd.DataFrame(rows, columns=["date", "close", "adj_close", "dividends", "splits"])


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")
    user_settings.clear_caches()
    yield tmp_path
    user_settings.clear_caches()


# 1 ------------------------------------------------------------------------------------------------
def test_story_1_one_company_two_strategies_until_the_close(home):
    from src.deep.run import _close_review
    from src.monitoring.triggers import evaluate_triggers, pending_strategies
    from src.portfolio import metrics, store
    from src.ui.app import create_app

    conn = connect()
    a_value = _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    a_comp = _seed_pair(conn, "MID_LARGE_COMPOUNDER", "2026-01-15")
    for aid in (a_value, a_comp):
        for name, prob, mid in (("bear", 0.25, 80.0), ("base", 0.5, 120.0), ("bull", 0.25, 160.0)):
            conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, "
                         "implied_return) VALUES (?,?,?,?,?,?,0.1)", (aid, name, prob, mid * 0.9, mid, mid * 1.1))
    conn.commit()
    store.record_trade(conn, "DECK", "BUY", "2026-01-20", 10, 100, strategy_id="VALUE_INVESTING", fx_eurusd=1.1)
    run = lambda: evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False,
                                    filings_fetcher=lambda *a: _CRITICAL_8K, body_fetcher=lambda *a: "")
    run()
    ev = dict(conn.execute("SELECT * FROM monitoring_event WHERE event_type='sec_8k_critical'").fetchone())
    assert pending_strategies(ev) == ["MID_LARGE_COMPOUNDER", "VALUE_INVESTING"]      # one fact, two theses
    fx = pd.DataFrame({"date": ["2026-03-25"], "rate": [1.1]})
    positions = metrics.evaluate_portfolio(conn, _MKT_MARCH, fx, None, "2026-03-25", cash_eur=0)["open_positions"]
    assert len(positions) == 1 and positions[0]["weight"] == 1 and positions[0]["market_value_usd"] == 1010

    def review(previous, sid, cut):
        aid = conn.execute("INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, mode, inputs_key, price) "
                           "SELECT cik, fast_run_id, strategy_id, ?, 'done', 'llm', ?, 101 FROM analysis WHERE id=?",
                           (cut, sid + cut, previous)).lastrowid
        conn.execute("INSERT INTO result (analysis_id, name, content) SELECT ?, name, content FROM result "
                     "WHERE analysis_id=?", (aid, previous))
        evidence = {"facts": [], "data": [], "documents": ["doc"], "reading": {
            "doc": {"accession": _CRITICAL_8K[0]["accessionNumber"], "section": "BODY", "confirmed": 1}}}
        conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (?, 'evidence', ?)", (aid, json.dumps(evidence)))
        rec, resolved = _close_review(conn, DECK, sid, aid, cut, "llm", run_reconcile_llm=False)
        assert rec["prev_analysis_id"] == previous and resolved == 1

    review(a_value, "VALUE_INVESTING", "2026-03-26")
    ev = dict(conn.execute("SELECT * FROM monitoring_event WHERE id=?", (ev["id"],)).fetchone())
    assert pending_strategies(ev) == ["MID_LARGE_COMPOUNDER"]                         # specific alert kept
    wl = conn.execute("SELECT id FROM watchlist_item WHERE strategy_id='MID_LARGE_COMPOUNDER'").fetchone()[0]
    store.archive_watchlist_item(conn, wl, "pausa")
    store.reactivate_watchlist_item(conn, wl)
    assert pending_strategies(dict(conn.execute("SELECT * FROM monitoring_event WHERE id=?", (ev["id"],)).fetchone())) \
        == ["MID_LARGE_COMPOUNDER"]
    review(a_comp, "MID_LARGE_COMPOUNDER", "2026-03-27")
    store.record_trade(conn, "DECK", "SELL", "2026-03-30", 10, 110, fx_eurusd=1.1, exit_reason="valuation")
    positions = conn.execute("SELECT status, strategy_id FROM portfolio_position WHERE cik=?", (DECK,)).fetchall()
    assert [tuple(p) for p in positions] == [("closed", "VALUE_INVESTING")]           # one position per CIK
    before = _snapshot(conn, ["monitoring_event", "portfolio_position", "portfolio_trade"])
    run()                                                                             # the last event again
    assert _snapshot(conn, ["monitoring_event", "portfolio_position", "portfolio_trade"]) == before
    page = TestClient(create_app()).get("/company/DECK?strategy=mid_large&tab=novedades").text
    assert "4.02" in page
    conn.close()


# 3 ------------------------------------------------------------------------------------------------
def test_story_3_panic_expiry_results_and_invalidation(home):
    from src import state
    from src.monitoring.triggers import _check_technical_entry_levels
    from src.macro import engine
    from src.portfolio import allocator, metrics, store
    from src.technical import bridge
    from tests.macro.test_macro import _make_series
    from tests.portfolio.test_journal_allocator import _seed_companies, _seed_deep, _seed_tech_plan, _mk_df, _fx_df

    conn = connect()
    _seed_companies(conn)
    cik, sid, cut = "0000910521", "MID_LARGE_COMPOUNDER", "2026-06-29"
    aid = _seed_deep(conn, strategy_id=sid, cutoff="2026-05-01")
    _seed_tech_plan(conn, cik, "DECK", sid, aid, price=110)
    for symbol, shares, px, strategy in [("DECK", 10, 110, sid), ("MSFT", 20, 400, "UNASSIGNED")]:
        store.record_trade(conn, symbol, "BUY", "2026-06-01", shares=shares, price_usd=px,
                           strategy_id=strategy, fx_eurusd=1.1, target_weight=.25)

    def snapshot(day, panic):
        data = {k: _make_series([v] * 260, day) for k, v in
                dict(qqq=400, iwm=200, spy=500, vix=18, vix3m=19, ccc_oas=7, hy_oas=3.5).items()}
        if panic:
            data["vix"] = _make_series([18] * 259 + [45], day)
            data["hy_oas"] = _make_series([3.5] * 254 + [6.5] * 6, day)
        return engine.evaluate(data, day, internal={})

    calm, panic = snapshot("2026-06-26", False), snapshot(cut, True)
    assert calm["complete"] and calm["tactical"]["alert_level"] == 0
    assert panic["complete"] and panic["tactical"]["alert_level"] == 3 and panic["credit"]["state"] == "estres"
    for snap in (calm, panic):
        state.save_macro_snapshot(conn, snap, charts={})
    assert bridge.load_macro_contract(cut, conn=conn)["stressed_tranches"]
    incomplete = engine.evaluate({}, "2026-06-30", internal={})
    state.save_macro_snapshot(conn, incomplete, charts={})
    assert bridge.load_macro_contract("2026-06-30", conn=conn)["alert_level"] == 3
    assert bridge.load_macro_contract("2026-06-26", conn=conn)["alert_level"] == 0
    market = {t: _mk_df([(cut, p, p, 0, 0)]) for t, p in [("DECK", 95), ("MSFT", 400)]}
    fx = _fx_df([(cut, 1.1)])

    def observe():
        pf = metrics.evaluate_portfolio(conn, market, fx, None, cut)
        weight = next(p["weight"] for p in pf["open_positions"] if p["ticker"] == "DECK")
        plan = allocator.recompute_live_technical_plan(conn, cik, sid, cut, 95, weight, .25)["plan"]
        alerts = _check_technical_entry_levels(conn, cik, "DECK", sid, aid, 95, cut, position_pct=weight/.25)
        money = allocator.evaluate_new_money(conn, 2500, "EUR", pf, {}, market, None, as_of=cut)
        assert money["macro"]["is_stressed"] and plan["stressed_regime"]
        return plan["plan_status"], alerts, money["eligible"]

    status, alerts, options = observe()
    assert status == "ENTER_PARTIAL" and alerts and options[0]["immediate_tranche_eur"] > 0
    conn.execute("INSERT INTO calendar_event(cik,ticker,event_type,event_date,title,dedup_key,updated_at) "
                 "VALUES ('0000910521','DECK','earnings','2026-07-01','Results','release','2026-06-25')")
    status, alerts, options = observe()
    assert status == "PAUSE_FOR_EVENT" and not alerts and options[0]["immediate_tranche_eur"] == 0
    conn.execute("INSERT INTO monitoring_event (cik,strategy_id,ticker,event_type,severity,source,event_date,"
                 "detected_at,dedup_key,title,detail,recommends_deep,status) VALUES "
                 "(?,?,'DECK','sec_8k_leadership','trigger','sec',?,?,'x','CEO','8-K',1,'unread')",
                 (cik, sid, cut, cut))
    assert observe() == ("REQUIRE_FUNDAMENTAL_REVIEW", [], [])
    conn.execute("UPDATE monitoring_event SET status='resolved' WHERE dedup_key='x'")
    conn.execute("INSERT INTO review (analysis_id, cutoff, reviewed_at, thesis_state, alert_level, alert_cause, mode) "
                 "VALUES (?, ?, '2026-06-29T21:00:00Z', 'rota', 3, 'fundamental', 'llm')", (aid, cut))
    conn.commit()
    before = _snapshot(conn, ["technical_plan", "macro_snapshot", "review", "portfolio_trade"])
    assert observe() == ("REQUIRE_FUNDAMENTAL_REVIEW", [], [])
    assert observe() == ("REQUIRE_FUNDAMENTAL_REVIEW", [], [])
    assert before == _snapshot(conn, ["technical_plan", "macro_snapshot", "review", "portfolio_trade"])
    conn.close()


# 4 ------------------------------------------------------------------------------------------------
def test_story_4_symbol_change_splits_dividend_sale_and_void(home, monkeypatch):
    from src.portfolio import market, metrics, store

    conn = connect()
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0001326801','FB','Meta','7370','BusEq')")
    conn.execute("INSERT INTO security_symbol (as_of, cik, symbol) VALUES ('2026-01-01','0001326801','FB')")
    conn.commit()
    store.record_trade(conn, "FB", "BUY", "2026-01-05", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0, commission_usd=0)
    store.record_trade(conn, "FB", "BUY", "2026-01-12", 10, 120, fx_eurusd=1.0, commission_usd=0)
    # The symbol changes: the same CIK now trades as META
    conn.execute("INSERT INTO security_symbol (as_of, cik, symbol) VALUES ('2026-02-01','0001326801','META')")
    conn.execute("UPDATE company SET ticker='META' WHERE cik='0001326801'")
    conn.commit()
    store.record_split(conn, "META", "2026-03-02", 2.0)            # 2:1 → 40 shares
    store.record_split(conn, "META", "2026-03-02", 2.0)            # retried: one split
    div = store.record_manual_dividend(conn, "META", "2026-04-01", 0.5, withholding_rate=0.0, fx_eurusd=1.0)
    assert div["shares_at_ex"] == 40 and div["net_usd"] == 20.0
    store.record_manual_dividend(conn, "META", "2026-04-01", 0.5, withholding_rate=0.0, fx_eurusd=1.0)   # retry
    store.record_split(conn, "META", "2026-05-04", 0.5)            # 1:2 reverse split → 20 shares
    sale = store.record_trade(conn, "META", "SELL", "2026-06-01", 5, 260, fx_eurusd=1.0, commission_usd=0,
                              exit_reason="valuation")
    voided = store.record_trade(conn, "META", "SELL", "2026-06-02", 5, 262, fx_eurusd=1.0, commission_usd=0,
                                exit_reason="valuation")
    store.void_trade(conn, voided["trade"]["id"])
    days = ["2026-01-05", "2026-06-03"]
    asked = []
    monkeypatch.setattr(market, "fetch_market_batch", lambda syms, cut, **kw: asked.extend(syms) or {
        "META": _df([("2026-01-05", 100.0, 100.0, 0, 0), ("2026-06-03", 250.0, 250.0, 0, 0)])})
    mkt = market.tracked_quotes(conn, ["FB"], "2026-06-03")   # the operation symbol is quoted as META
    assert asked == ["META"] and set(mkt) == {"FB"}
    pv = metrics.evaluate_portfolio(conn, mkt, pd.DataFrame({"date": days, "rate": [1.0, 1.0]}), None, "2026-06-03",
                                    fast_quality={}, cash_eur=0.0)
    pos = pv["open_positions"][0]
    # Independent ledger: 20 bought (2,200 $) → ×2 → ÷2 = 20; 5 sold at 260; 15 left at 250
    assert pos["shares"] == pytest.approx(15.0)
    assert pos["realized_usd"] == pytest.approx(5 * 260 - 2200 * 5 / 20)
    assert pos["dividends_net_usd"] == pytest.approx(20.0)
    assert pos["market_value_usd"] == pytest.approx(15 * 250)
    assert conn.execute("SELECT COUNT(*) FROM portfolio_dividend WHERE status='confirmed'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM corporate_split").fetchone()[0] == 2
    assert sale["trade"]["ticker"] == "META"
    from src.ui.app import create_app
    page = TestClient(create_app(auto_update=False)).get("/portfolio?tab=rentabilidad")
    assert page.status_code == 200 and "META" in page.text
    before = _snapshot(conn, ["portfolio_trade", "portfolio_dividend", "corporate_split", "portfolio_position"])
    store.record_split(conn, "META", "2026-05-04", 0.5)            # the last event again
    assert _snapshot(conn, ["portfolio_trade", "portfolio_dividend", "corporate_split", "portfolio_position"]) == before
    conn.close()


# 6 ------------------------------------------------------------------------------------------------
def test_story_6_compounders_persistence_amendment_recovery_and_sharp_drop(home):
    from src.monitoring.triggers import evaluate_deterioration_state
    from src.strategy import load

    cfg = load("mid-large")
    q3 = dict(data_cutoff="2026-12-05", period_end="2026-09-30", form="10-Q", filed="2026-11-05", accn="3",
              quality=59, strategy_version="1")
    same_accounts = dict(q3, data_cutoff="2026-12-08")              # two cutoffs, same accounts
    amendment = dict(same_accounts, form="10-Q/A", filed="2026-12-07", accn="3a")
    next_period = dict(q3, data_cutoff="2027-03-02", period_end="2026-12-31", form="10-K", filed="2027-03-01", accn="4")
    recovered = dict(next_period, form="10-K/A", data_cutoff="2027-03-03", filed="2027-03-03", accn="4a", quality=61)
    state = lambda *ev, entry_q=70: evaluate_deterioration_state(cfg, list(ev), entry_quality=entry_q, entry_date="2026-09-01")
    assert state(same_accounts, q3)["status"] == "watch"            # 2 cutoffs ≠ 2 periods
    assert state(amendment, same_accounts, q3)["s2_streak"] == 1   # an amendment adds no period
    assert state(next_period, amendment, q3)["status"] == "exit"    # a distinct next period confirms
    assert state(recovered, q3)["s2_streak"] == 0                   # recovery resets the streak
    drop = dict(q3, quality=62)
    assert state(drop, entry_q=80)["status"] == "exit"              # 18 points below entry, above 60
    assert state(dict(q3, quality=62.01), entry_q=80)["status"] != "exit"
    from src.monitoring.triggers import load_fast_history_for_exit
    from src.ui.app import create_app

    conn = connect()
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES (?, 'DECK', 'Deckers')", (DECK,))
    sid = "MID_LARGE_COMPOUNDER"

    def record(event, cutoff):
        rid = conn.execute("INSERT OR IGNORE INTO fast_run (run_dir, strategy_id, strategy_version, data_cutoff) "
                           "VALUES (?, ?, '1', ?) RETURNING id", (cutoff, sid, cutoff)).fetchone()
        if rid:
            conn.execute("INSERT INTO fast_company_result (fast_run_id, cik, ticker, quality, publication_json) "
                         "VALUES (?, ?, 'DECK', ?, ?)", (rid[0], DECK, event["quality"], json.dumps(event)))
            conn.commit()
        return load_fast_history_for_exit(conn, DECK, sid, cutoff)

    for event, cut, expected in [(q3, "2026-12-05", 1), (same_accounts, "2026-12-06", 1),
                                 (amendment, "2026-12-08", 1), (next_period, "2027-03-02", 2),
                                 (recovered, "2027-03-03", 0)]:
        assert state(*record(event, cut))["s2_streak"] == expected
    drop = dict(drop, period_end="2027-03-31", filed="2027-05-01", accn="5")
    last = record(drop, "2027-06-02")
    assert state(*last, entry_q=80)["status"] == "exit"
    assert record(drop, "2027-06-02") == last
    assert state(*load_fast_history_for_exit(conn, DECK, sid, "2026-12-08"))["status"] == "watch"
    conn.close()
    assert "DECK" in TestClient(create_app(auto_update=False)).get("/fast?strategy=mid-large").text


# 9 ------------------------------------------------------------------------------------------------
def test_story_9_future_horizon_sales_at_six_and_twelve_months(home, monkeypatch):
    from src.portfolio import journal, store

    conn = connect()
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES (?, 'DECK', 'Deckers', '3140', 'NoDur')", (DECK,))
    conn.commit()
    store.record_trade(conn, "DECK", "BUY", "2025-01-02", 20, 100, strategy_id="EXTERNAL", fx_eurusd=1.0)
    store.record_trade(conn, "DECK", "SELL", "2025-03-03", 10, 110, fx_eurusd=1.0, exit_reason="valuation")
    dates = pd.bdate_range("2025-01-02", "2026-12-31").strftime("%Y-%m-%d")
    deck = _df([(d, 110.0, 110.0, 0, 0) for d in dates])
    spy = _df([(d, 500.0, 500.0 * (1.05 if d >= "2025-06-01" else 1.0), 0, 0) for d in dates])
    views = {}
    for as_of in ("2025-06-02", "2025-09-03", "2026-03-04"):         # the clock moves forward
        views[as_of] = journal.evaluate_sales(conn, {"DECK": deck}, spy, as_of)["sales"][0]
    assert views["2025-06-02"]["post_6m"]["matured"] is False       # never the future
    assert views["2025-09-03"]["post_6m"]["excess_vs_spy"] == pytest.approx(-0.05)
    assert views["2025-09-03"]["post_12m"]["matured"] is False      # partial and final kept apart
    assert views["2026-03-04"]["post_12m"]["excess_vs_spy"] == pytest.approx(-0.05)
    from src.study import track_record as registry
    from tests.study.test_track_record import Fact, _mk_cf, _seed_analysis, fstore

    company = {"cik": "0000089439", "ticker": "MLI", "facts_as_of": "2026-09-26"}
    original = _seed_analysis(conn, **company, cutoff="2026-11-22",
                              projections=[(1, "2027-09-26", 0.1, 1100e6, 0.2)])
    _seed_analysis(conn, **company, cutoff="2027-03-02",
                   projections=[(1, "2027-10-02", 0.25, 1250e6, 0.2)])
    periods = ["2026-12-26", "2027-03-27", "2027-06-26"]
    published = ["2027-02-01", "2027-05-01", "2027-08-01"]

    def filings(cik, cutoff, *args, **kwargs):
        base = [(d, 250e6) for d in ("2025-12-27", "2026-03-28", "2026-06-27", "2026-09-26")]
        cf = _mk_cf(cik, base + [(d, 260e6) for d, pub in zip(periods, published) if pub <= cutoff],
                    annual_rev={"2026-09-26": 1000e6})
        cf.annual["revenue"]["2027-10-02"] = Fact(end="2027-10-02", filed="2027-11-14", val=1110e6, form="10-K")
        return cf

    monkeypatch.setattr(fstore, "load", filings)
    def score(cutoff):
        return registry.load_projection_calibration(conn, cutoff=cutoff)

    for n, day in enumerate(published, 1):
        interim = score(day)
        assert not interim["closed"]
        row = next(r for r in interim["pending_y1"] if r["analysis_id"] == original)
        assert row["interim"]["quarters_elapsed"] == n
    assert not score("2027-11-13")["closed"]
    before = _snapshot(conn, ["projection", "analysis", "portfolio_trade"])
    for _ in range(2):
        closed = score("2027-11-14")["closed"]
        assert [(row["analysis_id"], row["actual_rev"]) for row in closed] == [(original, 1110e6)]
        assert not score("2027-08-01")["closed"]
    assert _snapshot(conn, list(before)) == before
    # Reopening the earlier cutoff gives back the earlier view: the sale and the journal are unchanged
    assert journal.evaluate_sales(conn, {"DECK": deck}, spy, "2025-09-03")["sales"][0] == views["2025-09-03"]
    conn.close()


# 5 ------------------------------------------------------------------------------------------------
def test_story_5_thesis_under_review_reports_failure_and_selective_resolution(home):
    from src.deep.run import _close_review
    from src.monitoring.triggers import evaluate_triggers
    from tests.monitoring.test_triggers import _form4_xml, _seed_tracked

    conn = connect()
    aid = _seed_tracked(conn, deep_cutoff="2026-01-15", in_portfolio=True)
    mkt = {"DECK": _mk_series([("2026-01-15", 100.0), ("2026-06-01", 100.0)]),
           "SPY": _mk_series([("2026-01-15", 500.0), ("2026-06-01", 500.0)])}
    q1 = {"form": "10-Q", "filingDate": "2026-02-20", "reportDate": "2026-01-31", "accessionNumber": "q1",
          "primaryDocument": "q1.htm", "items": ""}
    evaluate_triggers(conn, "2026-03-01", mkt, online=False, filings_fetcher=lambda *a: [q1])
    evaluate_triggers(conn, "2026-03-02", mkt, online=False, filings_fetcher=lambda *a: [q1])   # same report again
    assert [r[0] for r in conn.execute("SELECT event_type FROM monitoring_event")] == ["new_10q_context"]
    later = [q1,
             {"form": "10-Q", "filingDate": "2026-05-20", "reportDate": "2026-04-30", "accessionNumber": "q2",
              "primaryDocument": "q2.htm", "items": ""},
             {"form": "8-K", "filingDate": "2026-05-22", "reportDate": "", "accessionNumber": "k402",
              "primaryDocument": "k.htm", "items": "4.02"},
             {"form": "8-K", "filingDate": "2026-05-25", "reportDate": "", "accessionNumber": "k502",
              "primaryDocument": "k2.htm", "items": "5.02"},
             {"form": "4", "filingDate": "2026-05-26", "accessionNumber": "f4", "primaryDocument": "f.xml"}]
    xml = _form4_xml("Alice CEO", "Chief Executive Officer", True, True, "S", 5000, 100.0, 20000,
                     tx_date="2026-05-26", tranches=4)
    run = lambda: evaluate_triggers(conn, "2026-06-01", mkt, online=False, filings_fetcher=lambda *a: later,
                                    body_fetcher=lambda *a: "", form4_fetcher=lambda *a: xml)
    run()
    kinds = {r["event_type"]: (r["recommends_deep"], r["status"]) for r in conn.execute("SELECT * FROM monitoring_event")}
    assert kinds["two_new_10q"] == (1, "unread") and kinds["sec_8k_critical"] == (1, "unread")
    assert kinds["insider_sale_ceo_cfo"] == (1, "unread") and kinds["sec_8k_context"] == (0, "unread")   # read failure
    # A numeric review without the assistant closes only what numbers can settle; the documents stay open
    conn.execute("INSERT INTO analysis (cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) "
                 "VALUES (?, 1, '2026-06-02', 'done', '3.7.0', 'k_review', 100.0)", (DECK,))
    review_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()
    _close_review(conn, DECK, "VALUE_INVESTING", review_id, "2026-06-02", "mechanical")
    open_after = {r[0] for r in conn.execute("SELECT event_type FROM monitoring_event WHERE status='unread' AND recommends_deep=1")}
    assert {"sec_8k_critical", "insider_sale_ceo_cfo"} <= open_after
    conn.execute("INSERT INTO result (analysis_id, name, content) SELECT ?, name, "
                 "json_set(content, '$.weighted_return', -0.07, '$.scenarios.base.range.mid', 75) "
                 "FROM result WHERE analysis_id=? AND name='numbers'", (review_id, aid))
    from src.deep.collect import select
    assert {row["accessionNumber"] for row in select(later, "2026-06-02") if row["role"] == "8-K"} == {"k402", "k502"}
    for analysis, base in ((aid, 120), (review_id, 75)):
        for name, mid in (("bear", 80), ("base", base), ("bull", 160)):
            conn.execute("INSERT OR IGNORE INTO scenario (analysis_id, name, probability, value_low, value_mid, "
                         "value_high, implied_return) VALUES (?,?,?,?,?,?,0.1)",
                         (analysis, name, 0.5 if name == "base" else 0.25, mid * .9, mid, mid * 1.1))
    conn.execute("UPDATE result SET content=json_set(content, '$.scenarios.bear.probability', 0.25, "
                 "'$.scenarios.base.probability', 0.5, '$.scenarios.bull.probability', 0.25) WHERE name='numbers'")
    for section in ("EX99", "BODY"):
        evidence = {"data": [], "facts": [], "documents": ["doc"],
                    "reading": {"doc": {"accession": "k402", "section": section, "confirmed": 1}}}
        conn.execute("INSERT OR REPLACE INTO result (analysis_id, name, content) VALUES (?, 'evidence', ?)",
                     (review_id, json.dumps(evidence)))
        rec, _ = _close_review(conn, DECK, "VALUE_INVESTING", review_id, "2026-06-02", "llm", run_reconcile_llm=False)
        assert rec["prev_analysis_id"] == aid and rec["status"] == "python_only"
        if section == "EX99":
            assert conn.execute("SELECT status FROM monitoring_event WHERE event_type='sec_8k_critical'").fetchone()[0] == "unread"
    assert conn.execute("SELECT COUNT(*) FROM analysis_reconciliation").fetchone()[0] == 1
    from src.ui.app import create_app
    page = TestClient(create_app(auto_update=False)).get("/company/DECK?strategy=value_investing&tab=novedades")
    assert page.status_code == 200 and "4.02" in page.text
    assert conn.execute("SELECT COUNT(*) FROM monitoring_event WHERE status='unread' AND recommends_deep=1").fetchone()[0] == 0
    assert conn.execute("SELECT stage FROM analysis WHERE id=?", (aid,)).fetchone()[0] == "done"   # earlier one kept
    assert conn.execute("SELECT status FROM monitoring_event WHERE event_type='sec_8k_context'").fetchone()[0] == "unread"
    before = _snapshot(conn, ["monitoring_event"])
    run()
    assert _snapshot(conn, ["monitoring_event"]) == before
    conn.close()


# 7 ------------------------------------------------------------------------------------------------
def test_story_7_cloned_small_caps_modified_activated_retired_and_restored(tmp_path, monkeypatch):
    from src import lab as LAB, strategy_registry as SR
    from src.db import db_path
    from tests.test_lab import _isolate_lab, _registry_sees

    s_dir, d_dir = _isolate_lab(tmp_path, monkeypatch)
    _registry_sees(monkeypatch, s_dir, d_dir)
    try:
        slug = LAB.create_draft("small", "Small propia")["slug"]
        original = json.loads(json.dumps(LAB.load_draft(slug)["strategy"]))
        untouched = LAB.load_draft(slug)
        LAB.save_draft(slug, untouched)                                   # intact clone stays identical
        assert LAB.load_draft(slug)["strategy"] == original
        changed = LAB.load_draft(slug)
        changed["strategy"]["selection"]["auto_threshold"] = 88.0        # one rule only
        LAB.save_draft(slug, changed)
        diff = {k for k in original if original[k] != LAB.load_draft(slug)["strategy"][k]}
        assert diff == {"selection"}
        LAB.activate_draft(slug)
        row = lambda: connect(db_path()).execute(
            "SELECT active, fast_version, display_name FROM strategy_registry WHERE strategy_id=?", (slug.upper(),)).fetchone()
        assert tuple(row())[:2] == (1, "1.0.0")
        LAB.set_strategy_active(slug, False)                              # retired
        assert row()["active"] == 0 and row()["display_name"]             # the catalog keeps its history
        LAB.set_strategy_active(slug, True)                               # restored
        assert tuple(row())[:2] == (1, "1.0.0")
        LAB.activate_draft(slug)                                          # same rules again: same version
        assert tuple(row())[:2] == (1, "1.0.0")
    finally:
        SR.clear_cache()


# 8 ------------------------------------------------------------------------------------------------
def test_story_8_cache_loss_and_clean_restore(home, monkeypatch):
    import shutil

    from src.ui.app import create_app

    conn = connect()
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    conn.execute("INSERT INTO technical_plan (cik, strategy_id, analysis_id, ticker, cutoff, plan_status, "
                 "max_acceptable_price, plan_json) VALUES (?, 'VALUE_INVESTING', 1, 'DECK', '2026-01-15', "
                 "'ENTER_INITIAL', 120.0, '{}')", (DECK,))
    conn.execute("INSERT INTO portfolio_trade (position_id, cik, ticker, trade_type, trade_date, shares, price_usd, "
                 "fx_eurusd, commission_usd, created_at) SELECT id, cik, ticker, 'BUY', '2026-01-20', 10, 100, 1.1, 0, "
                 "'2026-01-20' FROM portfolio_position")
    conn.commit()
    tables = ["portfolio_position", "portfolio_trade", "analysis", "technical_plan", "watchlist_item"]
    before = _snapshot(conn, tables)
    conn.close()
    cache = home / "cache"
    (cache / "technical").mkdir(parents=True)
    (cache / "technical" / "DECK.parquet").write_bytes(b"x")
    shutil.rmtree(cache)                                                   # only SQLite survives
    client = TestClient(create_app())
    for url in ("/technical?ticker=DECK&strategy=value_investing", "/track-record", "/portfolio"):
        page = client.get(url)
        assert page.status_code == 200
    portfolio = client.get("/portfolio").text
    # Without quotes the position is shown at its trade price and says so: never a silent zero
    assert "DECK" in portfolio and "precio sin actualizar" in portfolio
    conn = connect()
    assert _snapshot(conn, tables) == before                               # history unchanged by the views
    conn.close()


# 2 ------------------------------------------------------------------------------------------------
def test_story_2_first_use_without_assistant_then_with_it(home):
    from src import state
    from src.deep import llm
    from src.ui.app import create_app

    conn = connect()
    user_settings.save(conn, {"deep_llm_mode": "none"})
    kinds = {t["kind"] for t in state.recommended_tasks(conn)}
    assert "run_fast" in kinds                                             # empty base: first steps only
    client = TestClient(create_app())
    for url in ("/", "/fast", "/deep", "/portfolio", "/macro", "/settings"):
        assert client.get(url).status_code == 200
    assert not list(llm.queue_dir().glob("*.request.json"))                # no unexpected requests
    mech = _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=False)
    conn.execute("UPDATE analysis SET mode='mechanical' WHERE id=?", (mech,))
    conn.commit()
    state.sync_pair_state(conn, DECK, "VALUE_INVESTING")
    conn.commit()
    page = client.get(f"/deep/{mech}").text
    assert "Revisar DEEP con LLM" not in page                              # assistant switched off
    user_settings.save(conn, {"deep_llm_mode": "skill"})
    # The assistant's analysis on the same accounts takes precedence; the mechanical one stays as history
    llm_id = conn.execute(
        "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, "
        "inputs_key, price) SELECT cik, fast_run_id, strategy_id, '2026-01-16', facts_as_of, 'done', 'llm', "
        "deep_config_version, 'k_llm', price FROM analysis WHERE id=?", (mech,)).lastrowid
    conn.commit()
    state.sync_pair_state(conn, DECK, "VALUE_INVESTING")
    conn.commit()
    from src.deep.current import current_analysis
    assert current_analysis(conn, DECK, "VALUE_INVESTING")["id"] == llm_id
    assert conn.execute("SELECT mode FROM analysis WHERE id=?", (mech,)).fetchone()[0] == "mechanical"
    conn.close()
