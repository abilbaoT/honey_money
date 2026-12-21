"""Behavior tests for Finnhub context news (never triggers review) and unified calendar."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient

from src.db import connect
from src.monitoring.calendar import list_calendar_events, sync_calendar
from src.monitoring.news import grouped_recent_news, sync_company_news
from src.screening.config.settings import settings
from src.ui.app import create_app


def _seed_companies(conn):
    for cik, tk, name in [
        ("0001056288", "FHI", "Federated Hermes"),
        ("0001018840", "ANF", "Abercrombie & Fitch"),
        ("0000910521", "DECK", "Deckers Outdoor"),
    ]:
        conn.execute("INSERT INTO company (cik, ticker, name) VALUES (?,?,?)", (cik, tk, name))
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, data_cutoff) VALUES (1, 'r1', 'VALUE_INVESTING', '2026-11-22')")
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, inputs_key) VALUES (10, '0000910521', 1, 'VALUE_INVESTING', '2026-11-22', 'done', 'k10')")
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, inputs_key) VALUES (11, '0001018840', 1, 'VALUE_INVESTING', '2026-11-22', 'done', 'k11')")
    conn.execute(
        "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, deadline, source) "
        "VALUES (10, '0000910521', 'confirm', 'revenue_ttm', '>=', 5700000000, 1, 'Guía ingresos FY27', '2026-11-22', '2026-12-10', 'python')"
    )
    # FHI in Portfolio; ANF & DECK in Watchlist
    conn.execute("INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) VALUES ('0001056288', 'FHI', 'Federated Hermes', 'VALUE_INVESTING', 'open', '2026-01-10')")
    conn.execute("INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) VALUES ('0001018840', 'ANF', 'Abercrombie & Fitch', 'VALUE_INVESTING', 'active', '2026-01-10')")
    conn.execute("INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) VALUES ('0000910521', 'DECK', 'Deckers Outdoor', 'VALUE_INVESTING', 'active', '2026-01-10')")
    conn.commit()


def test_news_context_only_grouped_and_deduplicated(tmp_path: Path):
    conn = connect(tmp_path / "n.db")
    _seed_companies(conn)

    # Timestamp 1795910400 = 2026-11-29 UTC
    sample_news = {
        "FHI": [
            {"datetime": 1795910400, "source": "Reuters", "headline": "Federated Hermes expands money market funds", "summary": "Summary A", "url": "https://ex.com/1"},
            {"datetime": 1795910400, "source": "Reuters", "headline": "Federated Hermes expands money market funds", "summary": "Dup", "url": "https://ex.com/1"},
            {"datetime": 1795824000, "source": "Yahoo", "headline": "FHI quarterly AUM update", "summary": "Summary B", "url": "https://ex.com/2"},
        ],
        "DECK": [
            {"datetime": 1795910400, "source": "WSJ", "headline": "Hoka holiday demand remains firm", "summary": "Summary C", "url": "https://ex.com/3"},
        ],
    }

    r1 = sync_company_news(conn, "2026-11-30", online=False, news_fetcher=lambda tk, s, e, onl: sample_news.get(tk, []))
    assert r1["articles_added"] == 3  # duplicate headline skipped!

    # Second run adds 0 duplicates
    r2 = sync_company_news(conn, "2026-11-30", online=False, news_fetcher=lambda tk, s, e, onl: sample_news.get(tk, []))
    assert r2["articles_added"] == 0

    # CRITICAL METHODOLOGICAL RULE: News NEVER creates a monitoring_event trigger!
    assert conn.execute("SELECT COUNT(*) FROM monitoring_event").fetchone()[0] == 0

    groups = grouped_recent_news(conn, as_of="2026-11-30", days=14)
    assert len(groups) == 2
    assert groups[0]["ticker"] == "FHI"  # Portfolio prioritized
    assert groups[0]["total_count"] == 2
    conn.close()


def test_calendar_identifies_each_same_day_milestone_by_strategy_and_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    with connect(tmp_path / "federales.db") as conn:
        _seed_companies(conn)
        conn.executemany(
            "INSERT INTO calendar_event (cik, ticker, strategy_id, event_type, event_date, status, "
            "source, title, detail, dedup_key, updated_at) VALUES "
            "('0000910521', 'DECK', ?, 'milestone', '2026-12-10', 'confirmed', "
            "'deep_rule', 'Hito DEEP', ?, ?, '2026-11-30')",
            [
                ("VALUE_INVESTING", "Alcanzar la guía de ingresos", "ms:10:1"),
                ("VALUE_INVESTING", "Alcanzar la guía de BPA", "ms:10:2"),
                ("MID_LARGE_COMPOUNDER", "Alcanzar la guía de ingresos", "ms:12:3"),
            ],
        )
    with TestClient(create_app()) as client:
        response = client.get("/api/calendar/events", params={"start": "2026-12-01", "end": "2026-12-31"})
    assert response.status_code == 200
    events = response.json()
    assert len({event["title"] for event in events}) == len(events) == 3
    assert {event["extendedProps"]["strategy_label"] for event in events} == {"Value Investing", "Compounders"}
    assert {event["url"].rsplit("=", 1)[-1] for event in events} == {"VALUE_INVESTING", "MID_LARGE_COMPOUNDER"}


def test_unified_calendar_hierarchy_and_clean_dividends(tmp_path: Path):
    conn = connect(tmp_path / "c.db")
    _seed_companies(conn)

    # Market dividend histories: FHI active quarterly payer; ANF stopped in 2020; DECK never paid
    mkt = {
        "FHI": pd.DataFrame([
            {"date": "2026-02-06", "close": 50.0, "adj_close": 50.0, "dividends": 0.34, "splits": 0.0},
            {"date": "2026-05-08", "close": 52.0, "adj_close": 52.0, "dividends": 0.38, "splits": 0.0},
            {"date": "2026-08-07", "close": 55.0, "adj_close": 55.0, "dividends": 0.38, "splits": 0.0},
            {"date": "2026-11-06", "close": 57.0, "adj_close": 57.0, "dividends": 0.38, "splits": 0.0},
        ]),
        "ANF": pd.DataFrame([
            {"date": "2020-03-05", "close": 15.0, "adj_close": 15.0, "dividends": 0.20, "splits": 0.0},
            {"date": "2026-11-29", "close": 137.0, "adj_close": 137.0, "dividends": 0.0, "splits": 0.0},
        ]),
        "DECK": pd.DataFrame([
            {"date": "2026-11-29", "close": 78.0, "adj_close": 78.0, "dividends": 0.0, "splits": 0.0},
        ]),
    }

    # Finnhub has FHI confirmed (amc within 45d); ANF missing from Finnhub -> Yahoo fallback; DECK missing from both -> SEC cadence!
    fh_map = {
        "FHI": [{"symbol": "FHI", "date": "2026-12-20", "hour": "amc", "quarter": 4, "year": 2026}],
    }
    yahoo_map = {
        "FHI": {"earnings_dates": ["2026-12-20"], "ex_div": "2026-11-06", "pay_div": "2026-11-13"},
        # ANF has stale 2020 ex-div from Yahoo (must be ignored!) + future Yahoo earnings
        "ANF": {"earnings_dates": ["2027-01-15"], "ex_div": "2020-03-05", "pay_div": "2020-03-16"},
        "DECK": {"earnings_dates": [], "ex_div": None, "pay_div": None},
    }
    filings_map = {   # keyed by CIK, as sync_calendar looks them up
        "0000910521": [
            {"form": "8-K", "items": "2.02,9.01", "filingDate": "2026-07-23"},
            {"form": "8-K", "items": "2.02,9.01", "filingDate": "2026-10-22"},
        ],
    }

    res = sync_calendar(
        conn, "2026-11-30", market_data=mkt, online=False,
        finnhub_fetcher=lambda *_: fh_map,
        yahoo_fetcher=lambda tk, onl: yahoo_map.get(tk, {}),
        filings_map=filings_map,
    )
    assert res["companies"] == 3

    evs = list_calendar_events(conn, "2026-11-30", "2027-03-01")
    by_tk_type = {(e["ticker"], e["event_type"]): e for e in evs}

    # 1. Earnings hierarchy + confirmed vs estimated
    assert by_tk_type[("FHI", "earnings")]["status"] == "confirmed"
    assert by_tk_type[("FHI", "earnings")]["source"] == "finnhub"
    assert by_tk_type[("ANF", "earnings")]["status"] == "estimated"
    assert by_tk_type[("ANF", "earnings")]["source"] == "yahoo"
    assert by_tk_type[("DECK", "earnings")]["status"] == "estimated"
    assert by_tk_type[("DECK", "earnings")]["source"] == "sec_cadence"

    # 2. Clean dividend rule: FHI projected (+91d from 2026-11-06 -> 2027-02-05, pay +7d -> 2027-02-12), ANF & DECK have ZERO dividend events
    assert ("FHI", "ex_dividend") in by_tk_type
    assert by_tk_type[("FHI", "ex_dividend")]["status"] == "estimated"
    assert ("FHI", "dividend_pay") in by_tk_type
    assert ("ANF", "ex_dividend") not in by_tk_type
    assert ("DECK", "ex_dividend") not in by_tk_type

    # 3. DEEP milestone included for DECK
    assert ("DECK", "milestone") in by_tk_type
    assert by_tk_type[("DECK", "milestone")]["event_date"] == "2026-12-10"
    assert by_tk_type[("DECK", "milestone")]["status"] == "confirmed"

    # 4. Scope filter works
    pf_only = list_calendar_events(conn, "2026-11-30", "2027-03-01", scope="portfolio")
    assert {e["ticker"] for e in pf_only} == {"FHI"}

    # A provider outage must not silently cancel a known earnings pause.
    sync_calendar(conn, "2026-12-16", market_data=mkt, online=False, finnhub_fetcher=lambda *_: {},
                  yahoo_fetcher=lambda *_: {}, filings_map={})
    upcoming = list_calendar_events(conn, "2026-12-16", "2026-12-21", event_type="earnings")
    assert [(e["ticker"], e["event_date"]) for e in upcoming] == [("FHI", "2026-12-20")]
    conn.close()
