"""Step 3 RED/GREEN tests: reading interruption (invalid JSON), identity change superseding,
late response isolation, two strategies on one issuer, duplicate resume, newer-accounts failure,
and display language preservation."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import MappingProxyType

import pytest

from src import db, i18n, state
from src.deep import current, llm, permission as P, read, run as deep_run
from src.deep.fast_reader import FastCompanyResult, FastRun
from src.financials.facts import CompanyFacts, Fact


CIK = "0009990002"
TICKER = "RSME"


def _make_cf(end_date: str = "2026-09-30") -> CompanyFacts:
    from datetime import date, timedelta
    d = date.fromisoformat(end_date)
    ends = [(d - timedelta(days=91 * i)).isoformat() for i in range(8)]
    return CompanyFacts(
        cik=CIK,
        standard="us-gaap",
        currency="USD",
        filer_category="DOMESTIC_SEC_FILER",
        latest_period_end=ends[0],
        fiscal_years=[],
        quarters={
            "revenue": [Fact(1e9, e) for e in ends],
            "operating_cash_flow": [Fact(2e8, e) for e in ends],
            "capex": [Fact(2e7, e) for e in ends],
            "stock_based_compensation": [Fact(1e7, e) for e in ends],
            "income_tax_expense": [Fact(2.5e7, e) for e in ends],
            "pretax_income": [Fact(1e8, e) for e in ends],
        },
    )


def _make_fast_run(run_dir: Path, sid: str, version: str = "2.2.2") -> FastRun:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"code_commit": "test", "companyfacts_zip": {}}), encoding="utf-8")
    (run_dir / "universe.json").write_text(json.dumps({"companies": []}), encoding="utf-8")
    scores = {
        "data_cutoff": "2026-12-18",
        "strategy_id": sid,
        "strategy_version": version,
        "companies": [
            {
                "cik": CIK,
                "ticker": TICKER,
                "name": "Resume Corp",
                "sic": "7372",
                "classification": {"industry": "Business Equipment", "business_model": "software"},
                "quality": {"score": 85.0, "quality_before_penalties": 85.0, "covered": True, "pillars": {}, "penalties": []},
                "valuation": {"score": 85.0},
                "selection": {"combined": 85.0, "rank": 1, "selected": True, "gate": "auto", "reason": "auto"},
            }
        ],
    }
    (run_dir / "company_scores.json").write_text(json.dumps(scores), encoding="utf-8")
    return FastRun(str(run_dir))


def _setup_env(tmp_path, monkeypatch, sid: str = "VALUE_INVESTING"):
    from src.screening.config.settings import settings
    data_dir = tmp_path / "data"
    (data_dir / "deep" / "queue").mkdir(parents=True)
    monkeypatch.setattr(settings, "DATA_DIR", data_dir)
    monkeypatch.setattr(settings, "CACHE_DIR", data_dir / "cache")
    monkeypatch.setattr(llm, "backend", lambda conn=None: "skill")
    conn = db.connect(data_dir / "federales.db")
    conn.execute("INSERT OR IGNORE INTO company (cik, ticker, name) VALUES (?, ?, 'Resume Corp')", (CIK, TICKER))
    run_dir = data_dir / "runs" / f"2026-12-18_{sid.lower()}"
    fast = _make_fast_run(run_dir, sid)
    comp = fast.get(CIK)
    doc_path = data_dir / "doc_mda.txt"
    doc_path.write_text("Item 7 MD&A\nNet revenues grew 18.0% to $1,000 million in 2025.", encoding="utf-8")
    conn.execute(
        "INSERT OR IGNORE INTO document (id, cik, form, accession, section, items, filed_at, period_end, url, text_path, text_sha256, tokens) "
        "VALUES ('0009990002-26-000001:7', ?, '10-K', '0009990002-26-000001', '7', '', '2026-02-20', '2025-12-31', 'u', ?, 'sha1', 20)",
        (CIK, str(doc_path)),
    )
    conn.commit()
    run_id = deep_run._register(conn, fast, [comp])
    # Stub heavy external loaders
    from src.financials import store as fin_store
    from src.deep import capital, stated
    monkeypatch.setattr(fin_store, "load", lambda cik, cutoff: _make_cf())
    monkeypatch.setattr(capital, "raw_facts", lambda cik: {})
    monkeypatch.setattr(stated, "fiscal_years", lambda cik, cutoff: {2025: "2025-12-31"})
    monkeypatch.setattr(deep_run, "collect", lambda c, cik, cut, on, missing=None: ["0009990002-26-000001:7"])
    monkeypatch.setattr(deep_run, "_market", lambda cik, tk, cut, cf: None)
    monkeypatch.setattr(deep_run, "_signals", lambda *a, **kw: [])
    return conn, fast, run_id, comp, data_dir


def test_invalid_json_in_reading_keeps_attempt_safe_and_resumes_cleanly(tmp_path, monkeypatch):
    conn, fast, run_id, comp, data_dir = _setup_env(tmp_path, monkeypatch)
    # 1. Start analysis -> pauses in reading with 1 request in queue
    st1 = deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={})
    assert st1 == "reading"
    reqs = list(llm.queue_dir().glob("*.request.json"))
    assert len(reqs) == 1
    req = reqs[0]
    resp = req.with_name(req.name.replace(".request.json", ".response.json"))

    # 2. Deliver corrupt JSON -> must NOT publish or advance, must clean bad response and stay paused
    resp.write_text("{not valid json!!!", encoding="utf-8")
    st2 = deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={})
    assert st2 == "reading"
    assert not resp.exists()
    assert conn.execute("SELECT COUNT(*) FROM analysis WHERE cik=?", (CIK,)).fetchone()[0] == 1

    # 3. Duplicate resume while waiting -> idempotent (still 1 analysis, still 1 request)
    st3 = deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={})
    assert st3 == "reading"
    assert conn.execute("SELECT COUNT(*) FROM analysis WHERE cik=?", (CIK,)).fetchone()[0] == 1
    assert len(list(llm.queue_dir().glob("*.request.json"))) == 1

    # 4. Deliver structurally invalid JSON object (missing 'facts' list) -> recorded as failure without publishing facts
    resp.write_text(json.dumps({"wrong_shape": 123}), encoding="utf-8")
    st4 = deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={})
    assert st4 == "error"
    aid = conn.execute("SELECT id FROM analysis WHERE cik=?", (CIK,)).fetchone()["id"]
    assert conn.execute("SELECT 1 FROM result WHERE analysis_id=? AND name='failure'", (aid,)).fetchone() is not None
    assert conn.execute("SELECT COUNT(*) FROM fact WHERE verified=1").fetchone()[0] == 0

    # 5. Re-launching retries the same attempt, clears failure, and succeeds when valid JSON arrives
    st5 = deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={})
    assert st5 == "reading"
    assert conn.execute("SELECT 1 FROM result WHERE analysis_id=? AND name='failure'", (aid,)).fetchone() is None
    req2 = list(llm.queue_dir().glob("*.request.json"))[0]
    resp2 = req2.with_name(req2.name.replace(".request.json", ".response.json"))
    resp2.write_text(json.dumps({
        "facts": [{"topic": "results", "type": "fact", "statement": "Ingresos crecieron 18.0 %.",
                   "quote": "Net revenues grew 18.0% to $1,000 million in 2025."}],
        "data": [],
    }), encoding="utf-8")
    # Next pass picks up the valid reading and advances past reading
    st6 = deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={})
    assert st6 != "reading" and st6 != "error"
    assert conn.execute("SELECT COUNT(*) FROM fact WHERE verified=1").fetchone()[0] == 1


def test_identity_change_supersedes_only_affected_attempt_preserves_other_strategy_and_blocks_late_response(tmp_path, monkeypatch):
    conn, fast_v, run_id_v, comp_v, data_dir = _setup_env(tmp_path, monkeypatch, sid="VALUE_INVESTING")

    # Add a prior finished sheet (#1) and an open monitoring trigger (must NOT close when unfinished attempt supersedes)
    conn.execute(
        "INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, inputs_key, price) "
        "VALUES (1, ?, ?, 'VALUE_INVESTING', '2026-12-01', '2026-06-30', 'done', 'llm', '3.6.3', 'old_done', 90.0)",
        (CIK, run_id_v),
    )
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (1, 'thesis', '{\"summary\":\"ok\"}', 1, '[]')")
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (1, 'antithesis', '{\"premortem\":\"ok\"}', 1, '[]')")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1, 'numbers', '{\"comparison\":{\"weighted_value\":110}}')")
    conn.execute(
        "INSERT INTO monitoring_event (cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, payload_json, recommends_deep, status) "
        "VALUES (?, 'VALUE_INVESTING', ?, 'sec_8k_material', 'trigger', 'sec', '2026-12-10', '2026-12-10', 'ev1', '8-K 4.02', ?, 1, 'unread')",
        (CIK, TICKER, json.dumps({"strategies": ["VALUE_INVESTING"]})),
    )
    conn.commit()

    # Also start an unfinished attempt for a SECOND strategy (MID_LARGE_COMPOUNDER) on the same CIK
    run_dir_c = data_dir / "runs" / "2026-12-18_mid_large"
    fast_c = _make_fast_run(run_dir_c, "MID_LARGE_COMPOUNDER", version="4.2.4")
    comp_c = fast_c.get(CIK)
    run_id_c = deep_run._register(conn, fast_c, [comp_c])

    # 1. Start VALUE_INVESTING in ES -> pauses in reading (attempt A)
    with i18n.language_context("es"):
        assert deep_run.analyse(conn, fast_v, run_id_v, comp_v, online=False, industry_rows={}) == "reading"
        assert deep_run.analyse(conn, fast_c, run_id_c, comp_c, online=False, industry_rows={}) == "reading"

    a_es = conn.execute(
        "SELECT id, inputs_key, stage FROM analysis WHERE cik=? AND strategy_id='VALUE_INVESTING' AND stage!='done'",
        (CIK,),
    ).fetchone()
    a_comp = conn.execute(
        "SELECT id, inputs_key, stage FROM analysis WHERE cik=? AND strategy_id='MID_LARGE_COMPOUNDER' AND stage!='done'",
        (CIK,),
    ).fetchone()
    assert a_es is not None and a_comp is not None
    reqs_before = {p.name: p for p in llm.queue_dir().glob("*.request.json")}
    assert len(reqs_before) >= 1

    # Changing display language preserves the already-finished sheet (#1)
    with i18n.language_context("en"):
        cur_en = current.current_analysis(conn, CIK, "VALUE_INVESTING")
        assert cur_en is not None and int(cur_en["id"]) == 1
        assert P.evaluate(conn, 1)["blocks_entry"] is False

    # 2. Now launch VALUE_INVESTING in EN -> identity changes -> old ES unfinished attempt marked superseded!
    with i18n.language_context("en"):
        assert deep_run.analyse(conn, fast_v, run_id_v, comp_v, online=False, industry_rows={}) == "reading"

    new_row = conn.execute(
        "SELECT a.id, a.stage, a.inputs_key FROM analysis a "
        "WHERE a.cik=? AND a.strategy_id='VALUE_INVESTING' AND a.stage!='done' "
        "AND NOT EXISTS (SELECT 1 FROM result s WHERE s.analysis_id=a.id AND s.name='superseded')",
        (CIK,),
    ).fetchone()
    assert new_row is not None and int(new_row["id"]) != int(a_es["id"])
    sup_meta = json.loads(
        conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='superseded'", (a_es["id"],)).fetchone()["content"]
    )
    assert sup_meta["superseded_by"] == int(new_row["id"]) and sup_meta["previous_stage"] == "reading"

    # Second strategy's unfinished attempt was NOT touched!
    comp_after = conn.execute("SELECT stage FROM analysis WHERE id=?", (a_comp["id"],)).fetchone()
    assert comp_after["stage"] == "reading"

    # Superseded attempt is excluded from in_progress_analyses and state._resolve_in_progress_analysis_row
    in_prog = current.in_progress_analyses(conn)
    assert all(int(x["id"]) != int(a_es["id"]) for x in in_prog)
    assert any(int(x["id"]) == int(new_row["id"]) for x in in_prog)
    assert any(int(x["id"]) == int(a_comp["id"]) for x in in_prog)

    # Open alert was NOT closed without support
    trig = conn.execute("SELECT status FROM monitoring_event WHERE dedup_key='ev1'").fetchone()
    assert trig["status"] == "unread"

    # Prior finished sheet (#1) is preserved and NOT blocked by superseded attempt (even if old attempt had failure)
    conn.execute("INSERT OR REPLACE INTO result (analysis_id, name, content) VALUES (?, 'failure', '{\"stage\":\"reading\"}')", (a_es["id"],))
    conn.commit()
    assert P.evaluate(conn, 1)["blocks_entry"] is False

    # 3. Late response arriving for the old ES request key must NOT publish into the new EN attempt!
    for req_name, req_path in reqs_before.items():
        if req_path.exists():
            resp_path = req_path.with_name(req_name.replace(".request.json", ".response.json"))
            resp_path.write_text(json.dumps({
                "facts": [{"topic": "results", "type": "fact", "statement": "Tardío 18.0 %.",
                           "quote": "Net revenues grew 18.0% to $1,000 million in 2025."}],
                "data": [],
            }), encoding="utf-8")
    with i18n.language_context("en"):
        st_en = deep_run.analyse(conn, fast_v, run_id_v, comp_v, online=False, industry_rows={})
    # EN attempt still waits for its OWN EN reading request; late ES response did not satisfy EN!
    assert st_en == "reading"
    # No EN verified facts were published by the late ES response
    en_ver = read.reading_version(deep_run.strategy_profile("VALUE_INVESTING"))
    with i18n.language_context("en"):
        en_ver = read.reading_version(deep_run.strategy_profile("VALUE_INVESTING"))
    assert conn.execute("SELECT COUNT(*) FROM fact WHERE questionnaire_version=? AND verified=1", (en_ver,)).fetchone()[0] == 0

    # 4. A genuine active failure on newer accounts (NOT superseded) STILL blocks old finished sheet #1
    conn.execute("INSERT OR REPLACE INTO result (analysis_id, name, content) VALUES (?, 'failure', '{\"stage\":\"reading\"}')", (new_row["id"],))
    conn.commit()
    p_blocked = P.evaluate(conn, 1)
    assert p_blocked["status"] == "retry_incomplete" and p_blocked["blocks_entry"] is True


def test_profile_or_version_change_supersedes_unfinished_attempt_preserving_read_facts(tmp_path, monkeypatch):
    """When profile/version changes while an attempt is unfinished, only that attempt is marked superseded,
    linked to its successor, and previously verified reading facts are preserved."""
    conn, fast_v, run_id_v, comp_v, data_dir = _setup_env(tmp_path, monkeypatch, sid="VALUE_INVESTING")
    prof1 = deep_run.strategy_profile("VALUE_INVESTING")
    prof2 = json.loads(json.dumps(prof1))
    prof2["version"] = "9.9.9-test"
    prof2.setdefault("scenarios", {})["discount_rate"] = 0.11

    monkeypatch.setattr(deep_run, "strategy_profile", lambda sid: prof1)
    assert deep_run.analyse(conn, fast_v, run_id_v, comp_v, online=False, industry_rows={}) == "reading"
    aid1 = conn.execute("SELECT id FROM analysis WHERE cik=? AND stage!='done'", (CIK,)).fetchone()["id"]
    # Simulate a verified fact already stored from reading
    conn.execute(
        "INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
        "VALUES ('0009990002-26-000001:7', ?, 0, 'results', 'fact', 'Ingresos +18.0 %', 'Net revenues grew 18.0%', 1)",
        (read.reading_version(prof1),),
    )
    conn.commit()

    # Now switch profile version -> identity changes -> aid1 marked superseded, aid2 created, facts kept
    monkeypatch.setattr(deep_run, "strategy_profile", lambda sid: prof2)
    assert deep_run.analyse(conn, fast_v, run_id_v, comp_v, online=False, industry_rows={}) == "reading"
    rows = conn.execute("SELECT id, stage, inputs_key FROM analysis WHERE cik=? ORDER BY id", (CIK,)).fetchall()
    assert len(rows) == 2
    assert rows[0]["id"] == aid1 and rows[1]["stage"] == "reading" and rows[1]["inputs_key"] != rows[0]["inputs_key"]
    sup = json.loads(conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='superseded'", (aid1,)).fetchone()["content"])
    assert sup["superseded_by"] == rows[1]["id"] and sup["previous_stage"] == "reading"
    # Previously verified fact is still intact
    assert conn.execute("SELECT COUNT(*) FROM fact WHERE verified=1").fetchone()[0] == 1
    # State resolver sees only aid2, never aid1
    in_prog_row = state._resolve_in_progress_analysis_row(conn, CIK, "VALUE_INVESTING", None)
    assert in_prog_row is not None and int(in_prog_row["id"]) == int(rows[1]["id"])
