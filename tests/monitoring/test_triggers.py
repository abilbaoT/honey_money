"""Behavior tests for the deterministic Phase 4 monitoring trigger engine (zero network, zero LLM)."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from src.db import connect
from src.monitoring.triggers import (
    evaluate_triggers,
    get_last_weekly_review,
    mark_weekly_reviewed,
    record_event,
    resolve_triggers_for_analysis,
    update_event_status,
)


def _seed_tracked(conn, cik="0000910521", ticker="DECK", strategy="VALUE_INVESTING",
                  deep_cutoff="2026-01-15", in_portfolio=True, in_watchlist=False,
                  deep_price=100.0):
    conn.execute(
        "INSERT OR REPLACE INTO company (cik, ticker, name, sic, industry) VALUES (?,?,?,?,?)",
        (cik, ticker, f"{ticker} Corp", "3140", "NoDur"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1, 'r1', ?, '2.2.0', ?)",
        (strategy, deep_cutoff),
    )
    conn.execute(
        "INSERT INTO analysis (cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) "
        "VALUES (?, 1, ?, 'done', '3.0.0', ?, ?)",
        (cik, deep_cutoff, f"k_{cik}_{deep_cutoff}", deep_price),
    )
    aid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO result (analysis_id, name, content) VALUES (?, 'numbers', ?)",
        (aid, json.dumps({
            "base": {"revenue": 1e9, "margin": 0.20, "shares": 1e7, "price": deep_price, "as_of": "2025-12-31"},
            "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
            "scenarios": {
                "bear": {"revenue_growth": 0.02, "fcf_margin": 0.16, "range": {"mid": 80.0}},
                "base": {"revenue_growth": 0.08, "fcf_margin": 0.20, "range": {"mid": 120.0}},
                "bull": {"revenue_growth": 0.14, "fcf_margin": 0.24, "range": {"mid": 160.0}},
            },
            "weighted_return": 0.12,
        })),
    )
    conn.execute(
        "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) "
        "VALUES (?, 'bull', 0.25, 140.0, 160.0, 180.0, 0.18)",
        (aid,),
    )
    if in_portfolio:
        conn.execute(
            "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) VALUES (?,?,?,?,'open',?)",
            (cik, ticker, f"{ticker} Corp", strategy, deep_cutoff),
        )
    if in_watchlist:
        conn.execute(
            "INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) VALUES (?,?,?,?,'active',?)",
            (cik, ticker, f"{ticker} Corp", strategy, deep_cutoff),
        )
    conn.commit()
    return aid


def _mk_series(prices_by_date):
    rows = [{"date": d, "close": p, "adj_close": p, "dividends": 0.0, "splits": 0.0} for d, p in prices_by_date]
    return pd.DataFrame(rows)


def _form4_xml(owner, title, is_officer, is_director, code, shares, price, post_shares,
               tx_date="2026-04-10", aff_10b5=False, footnote_10b5=False, tranches=1):
    fn_xml = '<footnotes><footnote id="F1">Sale pursuant to a Rule 10b5-1 trading plan.</footnote></footnotes>' if footnote_10b5 else ""
    fn_ref = '<footnoteId id="F1"/>' if footnote_10b5 else ""
    per_sh = shares / tranches
    txs = []
    rem = post_shares + shares
    for _ in range(tranches):
        rem -= per_sh
        txs.append(f"""
        <nonDerivativeTransaction>
          <transactionDate><value>{tx_date}</value></transactionDate>
          <transactionCoding><transactionCode>{code}</transactionCode>{fn_ref}</transactionCoding>
          <transactionAmounts>
            <transactionShares><value>{per_sh}</value></transactionShares>
            <transactionPricePerShare><value>{price}</value></transactionPricePerShare>
          </transactionAmounts>
          <postTransactionAmounts>
            <sharesOwnedFollowingTransaction><value>{rem}</value></sharesOwnedFollowingTransaction>
          </postTransactionAmounts>
          <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>""")
    return f"""<?xml version="1.0"?>
    <ownershipDocument>
      <aff10b5One>{'1' if aff_10b5 else '0'}</aff10b5One>
      <reportingOwner>
        <reportingOwnerId><rptOwnerCik>000111</rptOwnerCik><rptOwnerName>{owner}</rptOwnerName></reportingOwnerId>
        <reportingOwnerRelationship>
          <isDirector>{'1' if is_director else '0'}</isDirector>
          <isOfficer>{'1' if is_officer else '0'}</isOfficer>
          <officerTitle>{title}</officerTitle>
        </reportingOwnerRelationship>
      </reportingOwner>
      <nonDerivativeTable>{''.join(txs)}</nonDerivativeTable>
      {fn_xml}
    </ownershipDocument>""".encode("utf-8")


def test_results_8k_leadership_13d_and_dedup(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    aid = _seed_tracked(conn, deep_cutoff="2026-01-15", in_portfolio=True)

    filings_data = [
        {"form": "10-K", "filingDate": "2026-03-10", "reportDate": "2025-12-31", "accessionNumber": "0001-26-000010", "primaryDocument": "k.htm", "items": ""},
        {"form": "8-K", "filingDate": "2026-03-15", "reportDate": "", "accessionNumber": "0001-26-000011", "primaryDocument": "e1.htm", "items": "4.02,9.01"},
        {"form": "8-K", "filingDate": "2026-03-18", "reportDate": "", "accessionNumber": "0001-26-000012", "primaryDocument": "e2.htm", "items": "5.02"},
        {"form": "8-K", "filingDate": "2026-03-20", "reportDate": "", "accessionNumber": "0001-26-000013", "primaryDocument": "e3.htm", "items": "5.02"},
        {"form": "SC 13D", "filingDate": "2026-03-22", "reportDate": "", "accessionNumber": "0001-26-000014", "primaryDocument": "d13.htm", "items": ""},
    ]

    def fake_body(cik, row, online):
        if row["accessionNumber"] == "0001-26-000012":
            return "Item 5.02. The Board accepted the resignation of Jane Doe as Chief Executive Officer effective immediately."
        return "Item 5.02. The Board appointed John Smith as a non-executive director to replace a retiring director."

    mkt = {
        "DECK": _mk_series([("2026-01-15", 100.0), ("2026-03-25", 102.0)]),
        "SPY": _mk_series([("2026-01-15", 500.0), ("2026-03-25", 505.0)]),
    }
    res1 = evaluate_triggers(
        conn, "2026-03-25", mkt, online=False,
        filings_fetcher=lambda cik, onl, cut: filings_data,
        body_fetcher=fake_body,
    )
    assert res1["new_events"] == 5

    rows = [dict(r) for r in conn.execute("SELECT * FROM monitoring_event ORDER BY event_type, id").fetchall()]
    by_type = {r["event_type"]: r for r in rows}
    assert by_type["new_10k"]["recommends_deep"] == 1
    assert by_type["sec_8k_critical"]["recommends_deep"] == 1
    assert by_type["sec_8k_leadership"]["recommends_deep"] == 1   # CEO resignation
    assert by_type["sec_8k_context"]["recommends_deep"] == 0      # routine director appointment -> context only!
    assert by_type["sec_13d"]["recommends_deep"] == 1

    # Dismiss one event and re-run -> idempotent, must NOT duplicate or un-dismiss
    update_event_status(conn, by_type["sec_13d"]["id"], "dismissed")
    res2 = evaluate_triggers(
        conn, "2026-03-25", mkt, online=False,
        filings_fetcher=lambda cik, onl, cut: filings_data,
        body_fetcher=fake_body,
    )
    assert res2["new_events"] == 0
    assert conn.execute("SELECT status FROM monitoring_event WHERE id=?", (by_type["sec_13d"]["id"],)).fetchone()[0] == "dismissed"

    # Resolving triggers after a new DEEP analysis marks remaining active triggers resolved
    n_res = resolve_triggers_for_analysis(conn, "0000910521", "VALUE_INVESTING", aid, "2026-03-25")
    assert n_res == 3  # new_10k, sec_8k_critical, sec_8k_leadership (sec_13d was dismissed)
    conn.close()


def test_two_new_10q_and_one_10q_context(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_tracked(conn, deep_cutoff="2026-01-15", in_portfolio=True)
    mkt = {"DECK": _mk_series([("2026-01-15", 100.0), ("2026-06-01", 100.0)]),
           "SPY": _mk_series([("2026-01-15", 500.0), ("2026-06-01", 500.0)])}

    # 1 new 10-Q -> context only (no trigger)
    q1 = [{"form": "10-Q", "filingDate": "2026-02-20", "reportDate": "2026-01-31", "accessionNumber": "0001-26-000101", "primaryDocument": "q1.htm", "items": ""}]
    evaluate_triggers(conn, "2026-03-01", mkt, online=False, filings_fetcher=lambda *_: q1)
    evs = [dict(r) for r in conn.execute("SELECT event_type, recommends_deep FROM monitoring_event").fetchall()]
    assert evs == [{"event_type": "new_10q_context", "recommends_deep": 0}]

    # 2 new 10-Qs -> recommends_deep = 1
    q2 = q1 + [{"form": "10-Q", "filingDate": "2026-05-20", "reportDate": "2026-04-30", "accessionNumber": "0001-26-000102", "primaryDocument": "q2.htm", "items": ""}]
    evaluate_triggers(conn, "2026-06-01", mkt, online=False, filings_fetcher=lambda *_: q2)
    tr = conn.execute("SELECT event_type, recommends_deep FROM monitoring_event WHERE event_type='two_new_10q'").fetchone()
    assert tr is not None and tr["recommends_deep"] == 1
    conn.close()


def test_insiders_form4_thresholds_and_10b5_exclusion(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_tracked(conn, deep_cutoff="2026-01-15", in_portfolio=True)
    mkt = {"DECK": _mk_series([("2026-01-15", 100.0), ("2026-04-15", 100.0)]),
           "SPY": _mk_series([("2026-01-15", 500.0), ("2026-04-15", 500.0)])}

    f4_rows = [
        {"form": "4", "filingDate": "2026-04-10", "accessionNumber": "acc-ceo-big", "primaryDocument": "f1.xml"},
        {"form": "4", "filingDate": "2026-04-11", "accessionNumber": "acc-cfo-small", "primaryDocument": "f2.xml"},
        {"form": "4", "filingDate": "2026-04-12", "accessionNumber": "acc-ceo-plan", "primaryDocument": "f3.xml"},
        {"form": "4", "filingDate": "2026-04-13", "accessionNumber": "acc-dir-big", "primaryDocument": "f4.xml"},
        {"form": "4", "filingDate": "2026-04-14", "accessionNumber": "acc-dir-buy", "primaryDocument": "f5.xml"},
    ]
    xml_map = {
        # CEO discretionary sale: 20% of stake, $500k across 4 tranches -> TRIGGER!
        "acc-ceo-big": _form4_xml("Alice CEO", "Chief Executive Officer", True, True, "S", 5000, 100.0, 20000, tx_date="2026-04-10", tranches=4),
        # CFO discretionary sale: 3% of stake, $300k -> context only (below 10% threshold)
        "acc-cfo-small": _form4_xml("Bob CFO", "EVP &amp; CFO", True, False, "S", 3000, 100.0, 97000, tx_date="2026-04-11"),
        # Planned 10b5-1 sale of $10M -> IGNORED!
        "acc-ceo-plan": _form4_xml("Carol CEO", "CEO", True, True, "S", 100000, 100.0, 100000, tx_date="2026-04-12", aff_10b5=True),
        # Non-executive Director selling $2M (50%) -> context only!
        "acc-dir-big": _form4_xml("Dan Director", "Director", False, True, "S", 20000, 100.0, 20000, tx_date="2026-04-13"),
        # Open-market buy $500k -> positive context!
        "acc-dir-buy": _form4_xml("Eve Buyer", "Director", False, True, "P", 5000, 100.0, 15000, tx_date="2026-04-14"),
    }
    # Give distinct owner CIKs so they don't collapse into one owner_id
    for idx, k in enumerate(xml_map):
        xml_map[k] = xml_map[k].replace(b"000111", f"00011{idx}".encode())

    evaluate_triggers(
        conn, "2026-04-15", mkt, online=False,
        filings_fetcher=lambda *_: f4_rows,
        form4_fetcher=lambda cik, r, onl: xml_map.get(r["accessionNumber"]),
    )
    rows = [dict(r) for r in conn.execute("SELECT event_type, severity, recommends_deep, title FROM monitoring_event").fetchall()]
    types = {r["event_type"]: (r["severity"], r["recommends_deep"]) for r in rows}
    assert types["insider_sale_ceo_cfo"] == ("trigger", 1)
    assert types["insider_sale_context"] == ("context", 0)
    assert types["insider_sale_director"] == ("context", 0)
    assert types["insider_buy"] == ("positive", 0)
    # 10b5-1 planned sale must NOT appear
    assert all("Carol" not in r["title"] for r in rows)
    assert "insider_sale_cluster" not in types        # CEO + CFO sold $800k together: below the group threshold
    conn.close()


def test_insider_cluster_folds_the_individual_alerts_of_its_members(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_tracked(conn, deep_cutoff="2026-01-15", in_portfolio=True)
    mkt = {"DECK": _mk_series([("2026-01-15", 100.0), ("2026-04-15", 100.0)]),
           "SPY": _mk_series([("2026-01-15", 500.0), ("2026-04-15", 500.0)])}
    f4_rows = [
        {"form": "4", "filingDate": "2026-04-10", "accessionNumber": "acc-ceo", "primaryDocument": "f1.xml"},
        {"form": "4", "filingDate": "2026-04-11", "accessionNumber": "acc-cfo", "primaryDocument": "f2.xml"},
    ]
    xml_map = {
        # CEO sells $1M (20 % of the stake: above the individual threshold), CFO $300k: $1.3M as a group
        "acc-ceo": _form4_xml("Alice CEO", "Chief Executive Officer", True, True, "S", 10000, 100.0, 40000, tx_date="2026-04-10"),
        "acc-cfo": _form4_xml("Bob CFO", "EVP &amp; CFO", True, False, "S", 3000, 100.0, 97000, tx_date="2026-04-11"),
    }
    for idx, k in enumerate(xml_map):
        xml_map[k] = xml_map[k].replace(b"000111", f"00011{idx}".encode())
    # An individual alert for the same sale left by an earlier run must disappear too
    record_event(conn, {"cik": "0000910521", "ticker": "DECK", "event_type": "insider_sale_ceo_cfo", "severity": "trigger",
                        "source": "insiders", "event_date": "2026-04-10", "dedup_key": "old-individual",
                        "title": "t", "payload": {"owner": "Alice CEO"}, "recommends_deep": True})
    evaluate_triggers(conn, "2026-04-15", mkt, online=False, filings_fetcher=lambda *_: f4_rows,
                      form4_fetcher=lambda cik, r, onl: xml_map.get(r["accessionNumber"]))
    rows = [dict(r) for r in conn.execute("SELECT event_type, recommends_deep, detail FROM monitoring_event").fetchall()]
    assert [r["event_type"] for r in rows] == ["insider_sale_cluster"]    # one alert for the same sales
    assert rows[0]["recommends_deep"] == 1
    assert "Alice CEO" in rows[0]["detail"] and "umbral individual" in rows[0]["detail"]
    conn.close()


def test_orderly_leadership_handover_is_context_only(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_tracked(conn, deep_cutoff="2026-01-15", in_portfolio=True)
    mkt = {"DECK": _mk_series([("2026-01-15", 100.0), ("2026-03-25", 100.0)]),
           "SPY": _mk_series([("2026-01-15", 500.0), ("2026-03-25", 500.0)])}
    rows = [{"form": "8-K", "filingDate": "2026-03-18", "reportDate": "", "accessionNumber": "0001-26-000012",
             "primaryDocument": "e2.htm", "items": "5.02"}]
    body = ("Item 5.02. Jane Doe will retire as Chief Executive Officer and will remain as executive chair "
            "during a transition period under the succession plan; John Smith will succeed her.")
    evaluate_triggers(conn, "2026-03-25", mkt, online=False, filings_fetcher=lambda *_: rows,
                      body_fetcher=lambda *_: body)
    ev = dict(conn.execute("SELECT event_type, recommends_deep, title FROM monitoring_event").fetchone())
    assert ev["event_type"] == "sec_8k_context" and ev["recommends_deep"] == 0
    assert "relevo ordenado" in ev["title"]
    conn.close()


def test_relative_drawdown_vs_spy_and_freshness(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    # Portfolio company with DEEP from 2025-05-01 (> 180d old on 2026-04-15) and -25% vs SPY
    _seed_tracked(conn, cik="0000910521", ticker="DECK", deep_cutoff="2025-05-01", in_portfolio=True)
    # Watchlist company with DEEP from 2025-09-01 (226d old: < 365d -> NOT stale!) and tracks SPY closely
    _seed_tracked(conn, cik="0001056288", ticker="FHI", deep_cutoff="2025-09-01", in_portfolio=False, in_watchlist=True)

    mkt = {
        "DECK": _mk_series([("2025-05-01", 100.0), ("2026-03-16", 90.0), ("2026-04-15", 72.0)]),
        "FHI": _mk_series([("2025-09-01", 50.0), ("2026-03-16", 55.0), ("2026-04-15", 52.0)]),
        "SPY": _mk_series([("2025-05-01", 500.0), ("2025-09-01", 520.0), ("2026-03-16", 550.0), ("2026-04-15", 545.0)]),
    }
    evaluate_triggers(conn, "2026-04-15", mkt, online=False, filings_fetcher=lambda *_: [])

    deck_types = {r["event_type"] for r in conn.execute("SELECT event_type FROM monitoring_event WHERE ticker='DECK' AND recommends_deep=1")}
    fhi_types = {r["event_type"] for r in conn.execute("SELECT event_type FROM monitoring_event WHERE ticker='FHI' AND recommends_deep=1")}

    assert "relative_drop_since_deep" in deck_types
    assert "relative_drop_30d" in deck_types
    assert "deep_stale_portfolio" in deck_types
    assert fhi_types == set()

    # Weekly review mark helper
    assert get_last_weekly_review(conn) is None
    ts = mark_weekly_reviewed(conn, "2026-04-15T10:00:00+00:00")
    assert get_last_weekly_review(conn) == ts
    conn.close()


def test_fast_deterioration_and_overextension_exit_monitoring(tmp_path: Path, monkeypatch):
    import pandas as pd
    from src.screening.config.settings import settings

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    # Two independent reports for CMP2 after entry.
    r_val = tmp_path / "runs" / "2026-12-05_value-investing"
    r_ml_prev = tmp_path / "runs" / "2026-10-05_mid-large"
    r_ml = tmp_path / "runs" / "2026-12-05_mid-large"
    r_val.mkdir(parents=True)
    r_ml_prev.mkdir(parents=True)
    r_ml.mkdir(parents=True)

    (r_val / "company_scores.json").write_text(json.dumps({
        "data_cutoff": "2026-12-05", "strategy_id": "VALUE_INVESTING",
        "companies": [{"cik": "0000000001", "ticker": "VAL1", "quality": {"score": 78.0},
                       "valuation": {"score": 60.0, "profitable_score": 55.0},
                       "selection": {"combined": 71.2}}],
    }), encoding="utf-8")
    (r_ml_prev / "company_scores.json").write_text(json.dumps({
        "data_cutoff": "2026-10-05", "strategy_id": "MID_LARGE_COMPOUNDER",
        "companies": [
            {"cik": "0000000002", "ticker": "CMP1", "quality": {"score": 82.0},
             "valuation": {"score": 32.0, "profitable_score": 30.0}, "selection": {"combined": 75.0}},
            {"cik": "0000000003", "ticker": "CMP2", "quality": {"score": 56.0},
             "valuation": {"score": 65.0, "profitable_score": 60.0}, "selection": {"combined": 57.0}},
        ],
    }), encoding="utf-8")
    (r_ml_prev / "filter.json").write_text(json.dumps({
        "companies": [
            {"cik": "0000000002", "ticker": "CMP1", "passed": True},
            {"cik": "0000000003", "ticker": "CMP2", "passed": True,
             "publication": {"period_end": "2026-06-30", "filed": "2026-08-01", "form": "10-Q", "accn": "q2"}},
        ]
    }), encoding="utf-8")
    (r_ml / "company_scores.json").write_text(json.dumps({
        "data_cutoff": "2026-12-05", "strategy_id": "MID_LARGE_COMPOUNDER",
        "companies": [
            {"cik": "0000000002", "ticker": "CMP1", "quality": {"score": 82.0},
             "valuation": {"score": 30.0, "profitable_score": 28.0}, "selection": {"combined": 74.0}},
            {"cik": "0000000003", "ticker": "CMP2", "quality": {"score": 52.0},
             "valuation": {"score": 65.0, "profitable_score": 60.0}, "selection": {"combined": 54.0}},
        ],
    }), encoding="utf-8")
    (r_ml / "filter.json").write_text(json.dumps({
        "companies": [
            {"cik": "0000000002", "ticker": "CMP1", "passed": True},
            {"cik": "0000000003", "ticker": "CMP2", "passed": True,
             "publication": {"period_end": "2026-09-30", "filed": "2026-11-01", "form": "10-Q", "accn": "q3"}},
        ]
    }), encoding="utf-8")

    conn = connect(tmp_path / "t.db")
    _seed_tracked(conn, cik="0000000001", ticker="VAL1", strategy="VALUE_INVESTING", deep_cutoff="2026-10-01", in_portfolio=True)
    _seed_tracked(conn, cik="0000000002", ticker="CMP1", strategy="MID_LARGE_COMPOUNDER", deep_cutoff="2026-10-01", in_portfolio=True)
    _seed_tracked(conn, cik="0000000003", ticker="CMP2", strategy="MID_LARGE_COMPOUNDER", deep_cutoff="2026-07-01", in_portfolio=True)
    from src import state as _st
    _st.import_fast_run_to_db(conn, r_val)
    _st.import_fast_run_to_db(conn, r_ml_prev)
    _st.import_fast_run_to_db(conn, r_ml)

    # 60 weeks of Fridays: CMP1 rallies to 200 then breaks below its 50-week SMA (~150) at 130
    fris = pd.date_range("2025-10-10", periods=60, freq="W-FRI")
    cmp1_px = [150.0] * 55 + [190.0, 180.0, 160.0, 140.0, 130.0]
    cmp1_df = pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in fris], "close": cmp1_px, "adj_close": cmp1_px})
    flat_df = pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in fris], "close": [100.0] * 60, "adj_close": [100.0] * 60})
    mkt = {"VAL1": flat_df, "CMP1": cmp1_df, "CMP2": flat_df, "SPY": flat_df}

    evaluate_triggers(conn, "2026-12-04", mkt, online=False, filings_fetcher=lambda *_: [])
    assert not conn.execute(
        "SELECT ticker FROM monitoring_event WHERE event_type IN ('overextension_watch', 'fast_deterioration') "
        "AND event_date > '2026-12-04'"
    ).fetchall()
    assert not conn.execute(
        "SELECT ticker FROM monitoring_event WHERE ticker='CMP2' AND event_type='fast_deterioration'"
    ).fetchall()
    evaluate_triggers(conn, "2026-12-05", mkt, online=False, filings_fetcher=lambda *_: [])
    ev_by_tk = {}
    for r in conn.execute("SELECT ticker, event_type, severity, recommends_deep FROM monitoring_event").fetchall():
        ev_by_tk.setdefault(r["ticker"], set()).add((r["event_type"], r["severity"]))

    assert ("fast_deterioration", "trigger") in ev_by_tk.get("VAL1", set())
    assert ("overextension_watch", "context") in ev_by_tk.get("CMP1", set())
    assert ("fast_deterioration", "trigger") not in ev_by_tk.get("CMP1", set())
    assert ("fast_deterioration", "trigger") in ev_by_tk.get("CMP2", set())
    assert ("overextension_exit", "trigger") not in ev_by_tk.get("CMP1", set())
    monkeypatch.setattr("src.monitoring.triggers._technical_exit_snapshot", lambda *_: {
        "status": "TREND_BROKEN", "structural_support_level": 140, "signals": ["Pérdida de soporte"],
    })
    evaluate_triggers(conn, "2026-12-05", mkt, online=False, filings_fetcher=lambda *_: [])
    assert conn.execute(
        "SELECT COUNT(*) FROM monitoring_event WHERE ticker='CMP1' AND event_type='overextension_exit'"
    ).fetchone()[0] == 1

    conn.execute("UPDATE fast_company_result SET vprof=NULL WHERE ticker='CMP1'")
    conn.execute(
        "UPDATE fast_company_result SET passed_filter=0, failure_type='DATA_QUALITY', "
        "failure_reasons='beneficio operativo sin dato' WHERE ticker='CMP2'"
    )
    evaluate_triggers(conn, "2026-12-05", mkt, online=False, filings_fetcher=lambda *_: [])
    for ticker, kind in (("CMP1", "overextension_unavailable"), ("CMP2", "fast_data_unavailable")):
        event = conn.execute(
            "SELECT severity, recommends_deep FROM monitoring_event WHERE ticker=? AND event_type=?", (ticker, kind),
        ).fetchone()
        assert tuple(event) == ("context", 0)
    conn.close()



@pytest.mark.parametrize("combined, triggers", [(75.0, False), (74.9, True), (79.0, False)])
def test_value_exit_fires_exactly_below_the_configured_combined_score(tmp_path: Path, monkeypatch, combined, triggers):
    """value_investing exit rule: combined < exit_monitoring.combined_below (75) and nothing else."""
    import pandas as pd
    from src.screening.config.settings import settings
    from src import state as _st

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    run = tmp_path / "runs" / "2026-12-05_value-investing"
    run.mkdir(parents=True)
    (run / "company_scores.json").write_text(json.dumps({
        "data_cutoff": "2026-12-05", "strategy_id": "VALUE_INVESTING",
        "companies": [{"cik": "0000000001", "ticker": "VAL1", "quality": {"score": 78.0},
                       "valuation": {"score": 60.0, "profitable_score": 55.0}, "selection": {"combined": combined}}],
    }), encoding="utf-8")
    conn = connect(tmp_path / "t.db")
    _seed_tracked(conn, cik="0000000001", ticker="VAL1", strategy="VALUE_INVESTING", deep_cutoff="2026-10-01", in_portfolio=True)
    _st.import_fast_run_to_db(conn, run)
    fris = pd.date_range("2025-10-10", periods=60, freq="W-FRI")
    flat = pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in fris], "close": [100.0] * 60, "adj_close": [100.0] * 60})
    evaluate_triggers(conn, "2026-12-05", {"VAL1": flat, "SPY": flat}, online=False, filings_fetcher=lambda *_: [])
    fired = conn.execute("SELECT COUNT(*) FROM monitoring_event WHERE ticker='VAL1' AND event_type='fast_deterioration'"
                         ).fetchone()[0] > 0
    assert fired is triggers
    conn.close()


def test_compounders_option_a_persistence_and_sharp_quality_drop():
    from src.monitoring.triggers import evaluate_deterioration_state
    from src.strategy import load as load_strategy

    ml_cfg = load_strategy("mid-large")
    # 1st S2 dip (57 < 60, drop -13 pts < 18): watch (amber), NOT exit
    h1 = [
        {"data_cutoff": "2026-12-05", "passed_filter": 1, "quality": 57.0, "combined": 58.0,
         "period_end": "2026-09-30", "form": "10-Q", "filed": "2026-11-05", "accn": "q3"},
        {"data_cutoff": "2026-09-05", "passed_filter": 1, "quality": 70.0, "combined": 72.0},
    ]
    r1 = evaluate_deterioration_state(ml_cfg, h1, entry_quality=70.0)
    assert r1["status"] == "watch"
    assert r1["color"] == "amber"
    assert r1["s2_streak"] == 1

    # A different filing period, not another run of the same quarter.
    h2 = [
        {"data_cutoff": "2027-03-05", "passed_filter": 1, "quality": 56.0, "combined": 57.0,
         "period_end": "2026-12-31", "form": "10-K", "filed": "2027-02-20", "accn": "fy"},
        *h1,
    ]
    r2 = evaluate_deterioration_state(ml_cfg, h2, entry_quality=70.0)
    assert r2["status"] == "exit"
    assert r2["color"] == "red"
    assert r2["s2_streak"] == 2

    # Sharp quality crash >= 18 pts from entry (80 -> 61, even while >= 60!) -> immediate exit
    h3 = [{"data_cutoff": "2026-12-05", "passed_filter": 1, "quality": 61.0, "combined": 68.0}]
    r3 = evaluate_deterioration_state(ml_cfg, h3, entry_quality=80.0)
    assert r3["status"] == "exit"
    assert r3["color"] == "red"
    assert r3["delta_quality"] == pytest.approx(-19.0)


def test_compounders_need_independent_post_entry_periods():
    from src.monitoring.triggers import evaluate_deterioration_state
    from src.strategy import load

    cfg = load("mid-large")
    q3 = dict(data_cutoff="2026-12-05", period_end="2026-09-30", form="10-Q",
              filed="2026-11-05", accn="3", quality=59, strategy_version="1")
    repeat = dict(q3, data_cutoff="2026-12-08")
    amend = dict(repeat, form="10-Q/A", filed="2026-12-07", accn="3a")
    fy = dict(q3, data_cutoff="2027-03-02", period_end="2026-12-31", form="10-K",
              filed="2027-03-01", accn="4")

    def check(*events, entry="2026-09-01"):
        result = evaluate_deterioration_state(cfg, events, entry_quality=70, entry_date=entry)
        return result["s2_streak"], result["status"]

    assert check(repeat, q3) == (1, "watch")
    assert check(amend, q3) == (1, "watch")
    assert check(fy, amend, q3) == (2, "exit")
    assert check(fy, dict(amend, quality=60), q3) == (1, "watch")
    assert check(fy, dict(repeat, quality=None), q3) == (2, "exit")
    assert check(fy, q3, entry="2026-11-06") == (1, "watch")
    assert check(fy, dict(q3, strategy_version="0")) == (1, "watch")
    assert check(fy, dict(q3, period_end="2026-06-30")) == (1, "watch")
    assert check(fy, dict(q3, passed_filter=False, failure_type="ECONOMIC", quality=None)) == (2, "exit")
    assert check(fy, dict(q3, passed_filter=False, failure_type="DATA_QUALITY")) == (1, "watch")
    assert check(fy, dict(q3, data_cutoff=fy["data_cutoff"], filed=fy["filed"])) == (2, "exit")
    assert check(fy, dict(fy, form="10-Q")) == (1, "watch")
    assert check(dict(fy, filed="2027-03-03"), q3)[1] != "exit"
    assert check(dict(fy, quality=None), q3)[0] == 0
    assert check(fy, dict(q3, cik="another")) == (1, "watch")
    assert check(fy, dict(q3, accn=fy["accn"])) == (1, "watch")
    assert check(fy, dict(q3, quality=60.01)) == (1, "watch")
    assert check(fy, dict(q3, quality=59.99)) == (2, "exit")
    assert check(fy, dict(q3, quality=60)) == (1, "watch")


def test_missing_entry_quality_cannot_be_supplied_by_a_later_score(tmp_path):
    from src.monitoring.triggers import entry_quality_for_target

    conn = connect(tmp_path / "entry.db")
    conn.execute("INSERT INTO company(cik,ticker,name) VALUES ('1','T','Test')")
    conn.execute("INSERT INTO fast_run(id,run_dir,strategy_id,strategy_version,data_cutoff) "
                 "VALUES (1,'cut','MID_LARGE_COMPOUNDER','1','2026-10-09')")
    conn.execute("INSERT INTO fast_company_result(fast_run_id,cik,ticker,name,quality) "
                 "VALUES (1,'1','T','Test',80)")
    assert entry_quality_for_target(conn, "1", "MID_LARGE_COMPOUNDER", "2026-10-08") is None
    assert entry_quality_for_target(conn, "1", "MID_LARGE_COMPOUNDER", "2026-10-09") == 80
    conn.close()


def test_small_cap_option_a_agile_cross_confirmation_and_survival_guard():
    from src.monitoring.triggers import evaluate_deterioration_state
    from src.strategy import load as load_strategy

    sc_cfg = load_strategy("small")
    healthy_hist = [{"data_cutoff": "2026-12-05", "passed_filter": 1, "quality": 74.0, "combined": 79.0}]

    # 1. Only demand weakens, margin/cash intact -> watch (amber), no exit
    r_one = evaluate_deterioration_state(
        sc_cfg, healthy_hist, agile_metrics={"pace_now": 0.03, "delta_gm_entry": 0.01, "wc_bloat": 0.02}
    )
    assert r_one["status"] == "watch"
    assert r_one["color"] == "amber"

    # 2. Demand AND margin/cash break simultaneously -> immediate agile exit (red)
    r_both = evaluate_deterioration_state(
        sc_cfg, healthy_hist, agile_metrics={"pace_now": 0.03, "delta_gm_entry": -0.03, "wc_bloat": 0.02}
    )
    assert r_both["status"] == "exit"
    assert r_both["color"] == "red"
    assert "doble confirmación ágil" in (r_both["reason"] or "")

    # 3. Survival guard (runway < 18m or dilution > 8%) -> immediate exit (red)
    r_surv = evaluate_deterioration_state(
        sc_cfg, healthy_hist, agile_metrics={"pace_now": 0.25, "cash_runway_m": 14.0}
    )
    assert r_surv["status"] == "exit"
    assert r_surv["color"] == "red"
    assert "solvencia" in (r_surv["reason"] or "")


def test_technical_tranche_expiry_alert_fires_beyond_14d_and_respects_gates(tmp_path):
    from src.monitoring.triggers import _check_technical_entry_levels

    conn = connect(tmp_path / "exp.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000910521','DECK','Deckers')")
    run_id = conn.execute(
        "INSERT INTO fast_run (run_dir, strategy_id, strategy_version, data_cutoff) "
        "VALUES ('r1','MID_LARGE_COMPOUNDER','4.2.2','2026-06-01')"
    ).lastrowid
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key, price) "
        "VALUES (1,'0000910521',?,'MID_LARGE_COMPOUNDER','2026-06-01','2026-03-31','done','llm','k1',100.0)",
        (run_id,),
    )
    conn.execute(
        "INSERT INTO review (analysis_id, cutoff, reviewed_at, thesis_state, alert_level, alert_cause, mode) "
        "VALUES (1,'2026-06-01','2026-06-01T10:00:00Z','intacta',0,NULL,'llm')"
    )
    plan_json = json.dumps({
        "plan_status": "ENTER_INITIAL",
        "price_valuation_alignment": {"attractive_range": {"low": 80.0, "high": 95.0}},
        "tranches": [
            {"id": "TRAMO_1_INICIAL", "type": "INITIAL", "status": "AVAILABLE", "allocation_pct_of_target": 0.50,
             "zone": {"lower_bound": 98.0, "upper_bound": 102.0}, "expiry_weeks": None, "expiry_date": None},
            {"id": "TRAMO_2_SOPORTE", "type": "PULLBACK", "status": "PENDING", "allocation_pct_of_target": 0.50,
             "zone": {"lower_bound": 88.0, "upper_bound": 92.0}, "expiry_weeks": 4, "expiry_date": "2026-06-29"},
        ],
    })
    conn.execute(
        "INSERT INTO technical_plan (id, cik, strategy_id, analysis_id, ticker, cutoff, plan_status, max_acceptable_price, plan_json) "
        "VALUES (10,'0000910521','MID_LARGE_COMPOUNDER',1,'DECK','2026-06-01','ENTER_INITIAL',120.0,?)",
        (plan_json,),
    )
    # User already holds an open position (Tranche 1 filled)
    conn.execute(
        "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) "
        "VALUES ('0000910521','DECK','Deckers','MID_LARGE_COMPOUNDER','open','2026-06-02')"
    )
    conn.commit()

    # 1. Before expiry (day 20, > technical_max_days=14!) and price outside support -> no expiry alert yet
    evs_before = _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 108.0, "2026-06-21")
    assert evs_before == []

    # 2. Before expiry (day 20) and price hits Support 1 -> zone alert still works past 14d with expiry note!
    evs_zone = _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 90.0, "2026-06-21")
    assert len(evs_zone) == 1
    assert evs_zone[0]["event_type"] == "technical_entry_level_hit"
    assert "2026-06-29" in evs_zone[0]["detail"]

    # 3. On expiry date (day 28, well past technical_max_days=14) with price 108 (< max 120) -> expiry alert fires!
    evs_exp = _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 108.0, "2026-06-29")
    assert len(evs_exp) == 1
    assert evs_exp[0]["event_type"] == "technical_tranche_expired"
    assert evs_exp[0]["dedup_key"] == "tech_exp:0000910521:MID_LARGE_COMPOUNDER:10:TRAMO_2_SOPORTE"
    assert evs_exp[0]["payload"]["expiry_date"] == "2026-06-29"

    # 4. On expiry date but price is ABOVE DEEP ceiling (125 > 120) -> suppressed
    assert _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 125.0, "2026-06-29") == []

    # 5. After 14-day grace window (2026-07-15 > 2026-06-29 + 14d) -> suppressed
    assert _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 108.0, "2026-07-15") == []

    # A newly scheduled release takes precedence over an old plan, even at expiry.
    conn.execute(
        "INSERT INTO calendar_event(cik,ticker,event_type,event_date,title,dedup_key,updated_at) "
        "VALUES ('0000910521','DECK','earnings','2026-07-01','Results','release','2026-06-25')"
    )
    assert _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 108.0, "2026-06-29") == []
    conn.execute("DELETE FROM calendar_event")
    conn.execute("UPDATE technical_plan SET max_acceptable_price=NULL")
    assert _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 108.0, "2026-06-29") == []
    conn.execute("UPDATE technical_plan SET max_acceptable_price=120")

    # 6. Thesis deterioration (alert_level=2) -> suppressed even on expiry date
    conn.execute(
        "INSERT INTO review (analysis_id, cutoff, reviewed_at, thesis_state, alert_level, alert_cause, mode) "
        "VALUES (1,'2026-06-28','2026-06-28T10:00:00Z','debilitada',2,'fundamental','llm')"
    )
    conn.commit()
    assert _check_technical_entry_levels(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", 1, 108.0, "2026-06-29") == []


# --- One company under two strategies, read failures, 30-day windows and repeated updates ---

def _seed_pair(conn, sid, deep_cutoff, cik="0000910521", ticker="DECK", in_portfolio=False):
    conn.execute("INSERT OR REPLACE INTO company (cik, ticker, name, sic, industry) VALUES (?,?,?,?,?)",
                 (cik, ticker, f"{ticker} Corp", "3140", "NoDur"))
    fr = conn.execute("INSERT INTO fast_run (run_dir, strategy_id, strategy_version, data_cutoff) VALUES (?,?,?,?)",
                      (f"r_{sid}_{deep_cutoff}_{cik}", sid, "1.0.0", deep_cutoff)).lastrowid
    aid = conn.execute(
        "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, "
        "inputs_key, price) VALUES (?,?,?,?,?,'done','llm','3.6.5',?,100.0)",
        (cik, fr, sid, deep_cutoff, deep_cutoff, f"k_{sid}_{deep_cutoff}_{cik}")).lastrowid
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (?, 'numbers', ?)", (aid, json.dumps({
        "base": {"revenue": 1e9, "margin": 0.2, "shares": 1e7, "price": 100.0, "as_of": "2025-12-31"},
        "policy": {"discount_rate": 0.09, "terminal_growth": 0.025}, "weighted_return": 0.12})))
    table, col = ("portfolio_position", "opened_at") if in_portfolio else ("watchlist_item", "added_at")
    status = "open" if in_portfolio else "active"
    conn.execute(f"INSERT INTO {table} (cik, ticker, name, strategy_id, status, {col}) VALUES (?,?,?,?,?,?)",
                 (cik, ticker, ticker, sid, status, deep_cutoff))
    conn.commit()
    return aid


_MKT_MARCH = {"DECK": _mk_series([("2026-01-15", 100.0), ("2026-03-25", 101.0)]),
              "SPY": _mk_series([("2026-01-15", 500.0), ("2026-03-25", 505.0)])}
_CRITICAL_8K = [{"form": "8-K", "filingDate": "2026-03-15", "reportDate": "", "accessionNumber": "0001-26-000011",
                 "primaryDocument": "e1.htm", "items": "4.02"}]


def _llm_triggers(conn, sid):
    from src.deep.current import has_pending_llm_trigger, pending_llm_triggers, pending_llm_triggers_map

    rows = pending_llm_triggers(conn, "0000910521", sid)
    assert bool(rows) == has_pending_llm_trigger(pending_llm_triggers_map(conn), "0000910521", sid)
    return rows


def test_shared_8k_stays_open_for_each_strategy_until_its_own_review(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    a_value = _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    a_comp = _seed_pair(conn, "MID_LARGE_COMPOUNDER", "2026-01-15")
    evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False,
                      filings_fetcher=lambda *a: _CRITICAL_8K, body_fetcher=lambda *a: "")
    ev = conn.execute("SELECT strategy_id, payload_json FROM monitoring_event WHERE event_type='sec_8k_critical'").fetchall()
    assert len(ev) == 1 and ev[0]["strategy_id"] == ""
    assert json.loads(ev[0]["payload_json"])["strategies"] == ["MID_LARGE_COMPOUNDER", "VALUE_INVESTING"]
    assert _llm_triggers(conn, "VALUE_INVESTING") and _llm_triggers(conn, "MID_LARGE_COMPOUNDER")

    assert resolve_triggers_for_analysis(conn, "0000910521", "VALUE_INVESTING", a_value, "2026-03-26") == 1
    assert not _llm_triggers(conn, "VALUE_INVESTING")
    assert _llm_triggers(conn, "MID_LARGE_COMPOUNDER")
    # Detected again by the next update: Value stays closed
    evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False,
                      filings_fetcher=lambda *a: _CRITICAL_8K, body_fetcher=lambda *a: "")
    assert not _llm_triggers(conn, "VALUE_INVESTING")

    resolve_triggers_for_analysis(conn, "0000910521", "MID_LARGE_COMPOUNDER", a_comp, "2026-03-27")
    row = conn.execute("SELECT status, resolved_by_analysis_id FROM monitoring_event WHERE event_type='sec_8k_critical'").fetchone()
    assert (row["status"], row["resolved_by_analysis_id"]) == ("resolved", a_comp)
    # Reopened by the user: pending again for both strategies
    update_event_status(conn, conn.execute("SELECT id FROM monitoring_event").fetchone()[0], "unread")
    assert _llm_triggers(conn, "VALUE_INVESTING") and _llm_triggers(conn, "MID_LARGE_COMPOUNDER")


def test_event_already_read_by_a_later_deep_does_not_ask_that_strategy_for_review(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    _seed_pair(conn, "MID_LARGE_COMPOUNDER", "2026-03-20")  # its DEEP came after the 8-K
    evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False,
                      filings_fetcher=lambda *a: _CRITICAL_8K, body_fetcher=lambda *a: "")
    row = conn.execute("SELECT strategy_id, recommends_deep FROM monitoring_event WHERE event_type='sec_8k_critical'").fetchone()
    assert (row["strategy_id"], row["recommends_deep"]) == ("VALUE_INVESTING", 1)
    assert not _llm_triggers(conn, "MID_LARGE_COMPOUNDER")


def test_legacy_shared_event_closes_after_every_analysed_strategy(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    a_value = _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    a_comp = _seed_pair(conn, "MID_LARGE_COMPOUNDER", "2026-01-15")
    record_event(conn, {"cik": "0000910521", "strategy_id": "", "ticker": "DECK", "event_type": "sec_13d",
                        "severity": "trigger", "source": "sec", "event_date": "2026-03-10", "dedup_key": "old13d",
                        "title": "DECK 13D", "payload": {}, "recommends_deep": True})
    resolve_triggers_for_analysis(conn, "0000910521", "VALUE_INVESTING", a_value, "2026-03-26")
    assert conn.execute("SELECT status FROM monitoring_event").fetchone()[0] == "unread"
    resolve_triggers_for_analysis(conn, "0000910521", "MID_LARGE_COMPOUNDER", a_comp, "2026-03-26")
    assert conn.execute("SELECT status FROM monitoring_event").fetchone()[0] == "resolved"


def test_insider_sales_count_only_inside_one_30_day_window(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-01", in_portfolio=True)
    rows = [
        {"form": "4", "filingDate": "2026-02-03", "accessionNumber": "0001-26-000101", "primaryDocument": "f1.xml", "items": ""},
        {"form": "4", "filingDate": "2026-03-06", "accessionNumber": "0001-26-000102", "primaryDocument": "f2.xml", "items": ""},
        {"form": "4", "filingDate": "2026-03-20", "accessionNumber": "0001-26-000103", "primaryDocument": "f3.xml", "items": ""},
    ]
    # 3 M$ sales by the CEO (1 % of the stake each, under the 5 M$ absolute): Feb 1 and Mar 5 are 32 days apart
    xmls = {
        "0001-26-000101": _form4_xml("Jane CEO", "Chief Executive Officer", True, False, "S", 30000, 100.0, 3_000_000, tx_date="2026-02-01"),
        "0001-26-000102": _form4_xml("Jane CEO", "Chief Executive Officer", True, False, "S", 30000, 100.0, 2_970_000, tx_date="2026-03-05"),
        "0001-26-000103": _form4_xml("Jane CEO", "Chief Executive Officer", True, False, "S", 30000, 100.0, 2_940_000, tx_date="2026-03-18"),
    }
    mkt = {"DECK": _mk_series([("2026-01-01", 100.0), ("2026-05-20", 101.0)]),
           "SPY": _mk_series([("2026-01-01", 500.0), ("2026-05-20", 505.0)])}

    def run(cut, filed):
        evaluate_triggers(conn, cut, mkt, online=False, filings_fetcher=lambda *a: [r for r in rows if r["filingDate"] in filed],
                          form4_fetcher=lambda cik, r, onl: xmls[r["accessionNumber"]])
        return conn.execute("SELECT event_type, event_date, title FROM monitoring_event WHERE source='insiders'").fetchall()

    # Two sales 32 days apart never add up, even when the run comes weeks later
    assert not [e for e in run("2026-04-20", {"2026-02-03", "2026-03-06"}) if e["event_type"] == "insider_sale_ceo_cfo"]
    # A third sale 13 days after the second: that window reaches 6 M$, found even after a 2-month gap
    evs = [e for e in run("2026-05-20", {"2026-02-03", "2026-03-06", "2026-03-20"}) if e["event_type"] == "insider_sale_ceo_cfo"]
    assert len(evs) == 1 and evs[0]["event_date"] == "2026-03-18" and "6 M$" in evs[0]["title"]


def test_unreadable_leadership_8k_is_pending_and_read_again(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    filings = [{"form": "8-K", "filingDate": "2026-03-18", "reportDate": "", "accessionNumber": "0001-26-000012",
                "primaryDocument": "e2.htm", "items": "5.02"},
               {"form": "10-Q", "filingDate": "2026-04-10", "reportDate": "2026-03-31", "accessionNumber": "0001-26-000020",
                "primaryDocument": "q.htm", "items": ""}]
    evaluate_triggers(conn, "2026-04-14", _MKT_MARCH, online=False, filings_fetcher=lambda *a: filings, body_fetcher=lambda *a: "")
    ev = conn.execute("SELECT event_type, recommends_deep, title FROM monitoring_event WHERE event_type LIKE 'sec_8k%'").fetchone()
    assert ev["event_type"] == "sec_8k_context" and not ev["recommends_deep"] and "pendiente de lectura" in ev["title"]
    # The watermark waits for the unread 8-K although a later 10-Q was indexed
    assert conn.execute("SELECT last_sec_filed_at FROM company_sync_state").fetchone()[0] == "2026-03-18"

    body = "Item 5.02. The Board accepted the resignation of Jane Doe as Chief Executive Officer effective immediately."
    evaluate_triggers(conn, "2026-04-20", _MKT_MARCH, online=False, filings_fetcher=lambda *a: filings, body_fetcher=lambda *a: body)
    evs = conn.execute("SELECT event_type FROM monitoring_event WHERE event_type LIKE 'sec_8k%'").fetchall()
    assert [e["event_type"] for e in evs] == ["sec_8k_leadership"]
    assert conn.execute("SELECT last_sec_filed_at FROM company_sync_state").fetchone()[0] == "2026-04-10"


def test_second_identical_update_has_no_further_effect(tmp_path: Path):
    conn = connect(tmp_path / "t.db")
    aid = _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    conn.execute("INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description) "
                 "VALUES (?, '0000910521', 'invalidation', 'revenue_yoy', '<', 0.0, 2, 'x')", (aid,))
    conn.commit()

    def snapshot():
        evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False,
                          filings_fetcher=lambda *a: _CRITICAL_8K, body_fetcher=lambda *a: "")
        return (conn.execute("SELECT COUNT(*) FROM rule_check").fetchone()[0],
                conn.execute("SELECT dedup_key, status, title FROM monitoring_event ORDER BY id").fetchall())

    first = snapshot()
    assert first[0] == 1 and len(first[1]) == 1
    second = snapshot()
    assert second[0] == first[0] and [tuple(r) for r in second[1]] == [tuple(r) for r in first[1]]


def test_a_new_deviation_level_replaces_the_unread_previous_one(tmp_path: Path, monkeypatch):
    from src.monitoring import triggers as TR

    conn = connect(tmp_path / "t.db")
    aid = _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    level = {"n": 2}

    def fake_check(conn_, a, cutoff, **kw):
        lv = level["n"]
        return {"assessment": {"thesis_level": lv, "alert_level": lv, "thesis_state": "weakened", "reason": f"nivel {lv}"},
                "rules_summary": {"inv_triggered": 1, "missed": 0}, "path_info": {"note": ""}, "heading": None,
                "has_new_filings": True, "latest_period": "2026-03-31", "new_critical_reds": []}

    monkeypatch.setattr(TR.TRK, "evaluate_deterministic", fake_check)
    run = lambda: evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False, filings_fetcher=lambda *a: [])
    run()
    level["n"] = 3
    run()
    rows = conn.execute("SELECT title, status FROM monitoring_event WHERE event_type='deep_check_deviation'").fetchall()
    assert [(r["status"], "nivel 3" in r["title"]) for r in rows] == [("unread", True)]
    # Once read, a later change is a new notice and the read one stays in the history
    conn.execute("UPDATE monitoring_event SET status='read'")
    level["n"] = 2
    run()
    assert sorted(r["status"] for r in conn.execute("SELECT status FROM monitoring_event")) == ["read", "unread"]
    assert aid


def test_the_app_can_write_while_the_update_reads_the_next_company(tmp_path: Path):
    import sqlite3

    conn = connect(tmp_path / "t.db")
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", in_portfolio=True)
    _seed_pair(conn, "VALUE_INVESTING", "2026-01-15", cik="0000000002", ticker="BBB")
    writes = []

    def filings(cik, onl, cut):
        if cik == "0000000002":  # meanwhile the web app marks something as read
            other = sqlite3.connect(tmp_path / "t.db", timeout=0.2)
            try:
                other.execute("INSERT INTO monitoring_meta (key, value, updated_at) VALUES ('probe', '1', 'now')")
                other.commit()
                writes.append("ok")
            finally:
                other.close()
        return _CRITICAL_8K if cik == "0000910521" else []

    evaluate_triggers(conn, "2026-03-25", _MKT_MARCH, online=False, filings_fetcher=filings, body_fetcher=lambda *a: "")
    assert writes == ["ok"]
