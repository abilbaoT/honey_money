"""Behavior tests for Block D: single mode decision point, prevalence rule, mode switching,
mechanical base-rate scenarios, and UI visibility of LLM vs mechanical analyses & reviews."""
from __future__ import annotations

import json
import sqlite3

import pytest

from src import db, user_settings
from src.deep import current, llm, numbers as N, reconcile as REC, run as deep_run, valuation as V
from src.deep.signals import Signal
from src.monitoring.triggers import record_event
from src.portfolio import metrics as pf_metrics
from src.technical import bridge as tech_bridge, planner as tech_planner


def _seed_pair(conn: sqlite3.Connection, cik: str = "0000000001", ticker: str = "ACME",
               strategy_id: str = "VALUE_INVESTING", run_dir: str = "runs/2026-11-22_value") -> int:
    db.upsert(conn, "company", {"cik": cik, "ticker": ticker, "name": f"{ticker} Corp", "sic": "3571", "industry": "Tech"}, ["cik"])
    db.upsert(conn, "fast_run", {
        "run_dir": run_dir, "strategy_id": strategy_id, "strategy_version": "2.2.0",
        "data_cutoff": "2026-11-22", "code_commit": "abc", "companyfacts_modified": "",
        "imported_at": "2026-11-22T00:00:00Z",
    }, ["run_dir"])
    conn.commit()
    return int(conn.execute("SELECT id FROM fast_run WHERE run_dir=?", (run_dir,)).fetchone()["id"])


def _insert_analysis(
    conn: sqlite3.Connection,
    cik: str,
    run_id: int,
    strategy_id: str,
    cutoff: str,
    facts_as_of: str,
    mode: str,
    stage: str = "done",
    key: str = "k1",
    price: float = 100.0,
) -> int:
    conn.execute(
        "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
        "deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cik, run_id, strategy_id, cutoff, facts_as_of, stage, mode, "3.6.0", key, "abc", price, cutoff, cutoff),
    )
    conn.commit()
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


# ---------------------------------------------------------------------------
# 1. Single mode decision point & cache/queue isolation
# ---------------------------------------------------------------------------

def test_single_mode_decision_priority_and_no_cache_leak(tmp_path, monkeypatch):
    path = tmp_path / "federales.db"
    q = tmp_path / "queue"
    monkeypatch.setattr(user_settings, "db_path", lambda: path)
    monkeypatch.setattr(llm, "queue_dir", lambda: q)
    conn = db.connect(path)

    # Env wins over config default, user_setting wins over env
    monkeypatch.setenv("DEEP_LLM_BACKEND", "none")
    assert llm.backend(conn) == "none"
    assert llm.mode(conn) == "mechanical"
    assert llm.is_llm_enabled(conn) is False

    user_settings.save(conn, {"deep_llm_mode": "skill"})
    assert llm.backend(conn) == "skill"
    assert llm.mode(conn) == "llm"
    assert llm.is_llm_enabled(conn) is True

    # Seed a cached LLM response in llm_call
    key = llm._key("thesis:ACME", "sys", "usr")
    llm._store(conn, key, "thesis:ACME", "skill", "agent", "skill", 10, 10, None, {"headline": "cached"})
    assert llm.ask(conn, "thesis:ACME", "sys", "usr")[1] == {"headline": "cached"}

    # Switch to mechanical: ask() MUST raise Unavailable even when llm_call has a cached hit
    user_settings.save(conn, {"deep_llm_mode": "none"})
    with pytest.raises(llm.Unavailable):
        llm.ask(conn, "thesis:ACME", "sys", "usr")
    assert not q.exists()
    conn.close()


def test_reconcile_degrades_to_python_only_in_mechanical_mode(tmp_path, monkeypatch):
    path = tmp_path / "federales.db"
    monkeypatch.setattr(user_settings, "db_path", lambda: path)
    conn = db.connect(path)
    user_settings.save(conn, {"deep_llm_mode": "none"})
    rid = _seed_pair(conn)
    a1 = _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2026-08-01", "2026-06-30", "llm", key="k1")
    a2 = _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2026-11-22", "2026-09-30", "llm", key="k2")

    res = REC.reconcile(conn, a2, prev_analysis_id=a1, run_llm=True)
    assert res is not None
    assert res["status"] == "python_only"
    assert res["prev_analysis_id"] == a1
    conn.close()


# ---------------------------------------------------------------------------
# 2. Prevalence rule: newer financial results win; on same results, LLM wins
# ---------------------------------------------------------------------------

def test_prevalence_rule_newer_results_and_same_results_tiebreak(tmp_path):
    conn = db.connect(tmp_path / "prev.db")
    rid = _seed_pair(conn)

    # 1. Start with mechanical on 2026-09-30 results -> mechanical is current
    a_mech1 = _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2026-11-22", "2026-09-30", "mechanical", key="m1")
    assert current.current_analysis(conn, "0000000001", "VALUE_INVESTING")["id"] == a_mech1

    # 2. Run LLM on the same 2026-09-30 results -> LLM wins over mechanical
    a_llm1 = _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2026-11-22", "2026-09-30", "llm", key="l1")
    assert current.current_analysis(conn, "0000000001", "VALUE_INVESTING")["id"] == a_llm1

    # 3. Mechanical run on later cutoff but SAME financial results (2026-09-30) -> LLM still wins!
    _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2026-12-06", "2026-09-30", "mechanical", key="m2")
    assert current.current_analysis(conn, "0000000001", "VALUE_INVESTING")["id"] == a_llm1

    # 4. New quarter published (2026-12-31) analyzed in mechanical mode -> mechanical supersedes stale LLM!
    a_mech_new = _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2027-02-15", "2026-12-31", "mechanical", key="m3")
    cur = current.current_analysis(conn, "0000000001", "VALUE_INVESTING")
    assert cur["id"] == a_mech_new and cur["mode"] == "mechanical"
    sup = current.superseded_llm_analysis(conn, cur)
    assert sup is not None and sup["id"] == a_llm1

    # 5. User re-enables LLM and analyzes the 2026-12-31 results -> LLM takes back prevalence!
    a_llm2 = _insert_analysis(conn, "0000000001", rid, "VALUE_INVESTING", "2027-02-16", "2026-12-31", "llm", key="l2")
    cur2 = current.current_analysis(conn, "0000000001", "VALUE_INVESTING")
    assert cur2["id"] == a_llm2 and cur2["mode"] == "llm"
    # Reconcile compares LLM #2 against LLM #1, skipping intermediate mechanical rows
    assert current.previous_analysis_id(conn, "0000000001", "VALUE_INVESTING", a_llm2, mode="llm") == a_llm1
    conn.close()


# ---------------------------------------------------------------------------
# 3. Mode switching: paused LLM analyses & non-invalidating config changes
# ---------------------------------------------------------------------------

def test_mode_switch_pauses_in_progress_llm_analysis_and_resume_does_not_downgrade(tmp_path, monkeypatch):
    path = tmp_path / "federales.db"
    monkeypatch.setattr(user_settings, "db_path", lambda: path)
    monkeypatch.setattr(db, "db_path", lambda: path)
    conn = db.connect(path)
    rid = _seed_pair(conn, cik="0000000002", ticker="DECK", strategy_id="MID_LARGE_COMPOUNDER", run_dir="runs/2026-12-05_mid")
    # Existing finished LLM analysis + unfinished LLM analysis started in reading stage
    _insert_analysis(conn, "0000000002", rid, "MID_LARGE_COMPOUNDER", "2026-11-22", "2026-09-30", "llm", stage="done", key="done1")
    _insert_analysis(conn, "0000000002", rid, "MID_LARGE_COMPOUNDER", "2026-12-05", "2026-09-30", "llm", stage="reading", key="wip1")
    record_event(conn, {"cik": "0000000002", "strategy_id": "MID_LARGE_COMPOUNDER", "ticker": "DECK",
                        "event_type": "sec_8k_critical", "severity": "trigger", "source": "sec", "event_date": "2026-12-04",
                        "dedup_key": "critical", "title": "Relevo CEO", "recommends_deep": True})

    # Switch to mechanical mode
    user_settings.save(conn, {"deep_llm_mode": "none"})
    wip = current.in_progress_analyses(conn)
    assert len(wip) == 1
    assert wip[0]["stage"] == "reading"
    assert wip[0]["paused_needs_llm"] is True
    conn.close()

    # Running resume() in mechanical mode must NOT create a mechanical row or overwrite the LLM one
    res = deep_run.resume(online=False)
    assert res == {"DECK": "paused-needs-llm"}
    conn2 = db.connect(path)
    assert conn2.execute("SELECT COUNT(*) FROM analysis WHERE mode='mechanical'").fetchone()[0] == 0
    user_settings.save(conn2, {"deep_llm_mode": "skill"})
    assert not current.in_progress_analyses(conn2)[0]["paused_needs_llm"]
    assert current.current_analysis(conn2, "0000000002", "MID_LARGE_COMPOUNDER")["inputs_key"] == "done1"
    assert len(current.pending_llm_triggers(conn2, "0000000002", "MID_LARGE_COMPOUNDER")) == 1
    conn2.close()


def test_facts_as_of_ignores_later_results_and_publications(tmp_path):
    conn = db.connect(tmp_path / "facts.db")
    for key, period, filed in [("a", "2025-12-31", "2026-02-01"), ("b", "2026-03-31", "2026-05-01"),
                               ("c", "2026-06-30", "2026-04-01")]:
        conn.execute("INSERT INTO document(id,cik,form,filed_at,period_end) VALUES (?, '1', '10-Q', ?, ?)",
                     (key, filed, period))
    assert deep_run._facts_as_of(conn, None, ["a", "b", "c"], "2026-04-01") == "2025-12-31"
    assert deep_run._facts_as_of(conn, None, ["a", "b", "c"], "2026-05-01") == "2026-03-31"


def test_inputs_key_ignores_non_economic_sections_and_prompts_in_mechanical_mode(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "ik.db")
    profile = {
        "strategy_id": "VALUE_INVESTING", "version": "1.5.0",
        "scenarios": {"discount_rate": 0.09}, "checklist": {"tests": {}}, "strengths": [],
        "framing": {"headline": "v1"},
    }
    base_cfg = deep_run.load()
    k_mech_1 = deep_run._inputs_key(conn, 1, "2026-11-22", [], profile, no_llm=True, facts_as_of="2026-09-30")

    # Change non-economic sections (llm, tracking, writing) and framing -> mechanical key MUST NOT change
    cfg_mut = json.loads(json.dumps(base_cfg))
    cfg_mut["llm"]["default_backend"] = "none"
    cfg_mut["tracking"]["alert_levels"]["0"] = "Cambiado"
    cfg_mut["writing"]["forbidden_words"].append("extra")
    prof_mut = {**profile, "framing": {"headline": "v2 cambiado"}}
    monkeypatch.setattr(deep_run, "load", lambda: cfg_mut)
    k_mech_2 = deep_run._inputs_key(conn, 1, "2026-11-22", [], prof_mut, no_llm=True, facts_as_of="2026-09-30")
    assert k_mech_1 == k_mech_2

    # Change economic facts_as_of -> mechanical key MUST change
    k_mech_3 = deep_run._inputs_key(conn, 1, "2026-11-22", [], prof_mut, no_llm=True, facts_as_of="2026-12-31")
    assert k_mech_3 != k_mech_1
    conn.close()


def test_pending_llm_triggers_separates_documentary_from_numeric_events(tmp_path):
    conn = db.connect(tmp_path / "tr.db")
    record_event(conn, {"cik": "0001", "strategy_id": "VALUE_INVESTING", "ticker": "X", "event_type": "new_10k",
                        "severity": "trigger", "source": "sec", "event_date": "2026-12-01", "dedup_key": "d1",
                        "title": "Nuevo 10-K", "recommends_deep": True})
    record_event(conn, {"cik": "0001", "strategy_id": "VALUE_INVESTING", "ticker": "X", "event_type": "sec_8k_critical",
                        "severity": "trigger", "source": "sec", "event_date": "2026-12-02", "dedup_key": "d2",
                        "title": "8-K relevo CEO", "recommends_deep": True})
    conn.commit()
    llm_only = current.pending_llm_triggers(conn, "0001", "VALUE_INVESTING")
    assert [e["event_type"] for e in llm_only] == ["sec_8k_critical"]
    conn.close()


# ---------------------------------------------------------------------------
# 4. Mechanical base-rate scenarios + Technical / Portfolio / UI integration
# ---------------------------------------------------------------------------

def test_mechanical_scenarios_feed_technical_and_portfolio_with_low_reliability(tmp_path):
    conn = db.connect(tmp_path / "mech.db")
    rid = _seed_pair(conn, cik="0000000009", ticker="MECH", strategy_id="VALUE_INVESTING", run_dir="runs/2026-11-22_v")
    aid = _insert_analysis(conn, "0000000009", rid, "VALUE_INVESTING", "2026-11-22", "2026-09-30", "mechanical", key="m1", price=100.0)

    b = V.Base(revenue=1e9, margin=0.18, net_debt=-1e8, shares=1e7, price=100.0, as_of="2026-09-30")
    pol = V.Policy(discount_rate=0.09, terminal_growth=0.025, explicit_years=5, fade_years=5)
    lim = {"growth": {"p25": 0.02, "p50": 0.07, "p75": 0.14, "n": 210, "bucket": "1.000-10.000 M$ | [0.05, 0.1)"}}
    sigs = [Signal("operating_margin_5y_std", 0.02, "2026-09-30", "estable")]

    sc = N.mechanical_scenarios(lim, b, pol)
    assert sc is not None
    assert sc["bear"]["revenue_growth"] <= sc["base"]["revenue_growth"] <= sc["bull"]["revenue_growth"]
    probs, pbasis = N.scenario_probabilities(sigs)
    res = N.compute(sc, b, pol, probabilities=probs, probability_basis=pbasis)
    res["source"] = "base_rates"
    res["reliability"] = "low"
    res["base"] = {"revenue": b.revenue, "margin": b.margin, "as_of": b.as_of, "shares": b.shares, "price": b.price}
    N.store(conn, aid, sc, res, pol)
    for k in ("bear", "base", "bull", "price"):
        if k in res["scenarios"]:
            res["scenarios"][k].pop("rows", None)
    db.upsert(conn, "result", {"analysis_id": aid, "name": "numbers", "content": res}, ["analysis_id", "name"])
    db.upsert(conn, "result", {"analysis_id": aid, "name": "basic", "content": deep_run.basic_sheet(sigs, {}, b, mech_res=res)}, ["analysis_id", "name"])
    conn.commit()

    # Technical bridge picks up the mechanical analysis and tags analysis_mode='mechanical'
    targets = tech_bridge.list_deep_targets(conn, "2026-12-05", only=["MECH"])
    assert len(targets) == 1 and targets[0]["mode"] == "mechanical"
    ctx = tech_bridge.load_deep_context(conn, aid, "2026-12-05")
    assert ctx["analysis_mode"] == "mechanical"
    assert ctx["valuation"]["maximum_acceptable_price"] > 0

    # Portfolio snapshot exposes ceiling, expected return and low_reliability=True
    snap = pf_metrics.deep_snapshot_for_pair(conn, "0000000009", "VALUE_INVESTING", 95.0, "2026-12-05")
    assert snap["has_deep"] is True
    assert snap["analysis_mode"] == "mechanical"
    assert snap["low_reliability"] is True
    assert snap["max_acceptable_price"] == ctx["valuation"]["maximum_acceptable_price"]
    assert snap["expected_return"] is not None
    conn.close()


def test_ui_distinguishes_llm_vs_mechanical_analyses_reviews_and_paused_queue(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.screening.config.settings import settings
    from src.ui.app import create_app

    path = tmp_path / "federales.db"
    q = tmp_path / "deep" / "queue"
    q.mkdir(parents=True)
    (q / "abc.request.json").write_text(json.dumps({"key": "abc", "stage": "thesis:DECK"}), encoding="utf-8")

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "db_path", lambda: path)
    monkeypatch.setattr(user_settings, "db_path", lambda: path)
    monkeypatch.setattr(llm, "queue_dir", lambda: q)

    conn = db.connect(path)
    rid = _seed_pair(conn, cik="0000000009", ticker="MECH", strategy_id="VALUE_INVESTING", run_dir=str(tmp_path / "runs" / "r1"))
    a_mech = _insert_analysis(conn, "0000000009", rid, "VALUE_INVESTING", "2026-11-22", "2026-09-30", "mechanical", key="m1", price=100.0)
    db.upsert(conn, "result", {"analysis_id": a_mech, "name": "basic", "content": {
        "mode": "mechanical", "reliability": "low", "risk_level": "bajo", "risk_color": "green",
        "reds": 0, "tests_total": 5, "tests_missing": 0, "dangers": [], "strengths": [], "strengths_met": 0,
        "price": 100.0, "no_growth_value_per_share": 90.0, "no_growth_margin_of_safety": -0.1,
        "reverse_dcf_growth": 0.05, "mechanical_valuation": {"max_acceptable_price": 115.0, "weighted_value": 120.0, "weighted_return": 0.12, "scenarios": {}},
    }}, ["analysis_id", "name"])
    conn.execute(
        "INSERT INTO review (analysis_id, cik, reviewed_at, cutoff, reason, thesis_state, alert_level, alert_label, "
        "alert_cause, price, price_as_of, implied_return, path_closest, path_detail, template, text, llm_key, mode, needs_llm_review) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (a_mech, "0000000009", "2026-12-06T00:00:00Z", "2026-12-06", "revisión mecánica", "intacta", 0, "Tesis intacta",
         "ninguna", 98.0, "2026-12-06", 0.13, "base", "{}", "nota", "Revisión mecánica (sin LLM)", None, "mechanical", 1),
    )
    user_settings.save(conn, {"deep_llm_mode": "none"})
    conn.close()

    client = TestClient(create_app())
    r_q = client.get("/jobs/queue")
    assert r_q.status_code == 200
    assert "Modo mecánico" in r_q.text and "en pausa" in r_q.text

    r_idx = client.get("/deep")
    assert r_idx.status_code == 200
    assert "MECH" in r_idx.text and "Mecánico" in r_idx.text

    r_det = client.get(f"/deep/{a_mech}")
    assert r_det.status_code == 200
    assert "Mecánico · fiabilidad baja" in r_det.text
    assert "Revisión pendiente: necesita LLM" in r_det.text

    r_macro = client.get("/macro")
    assert r_macro.status_code == 200
    assert "requiere LLM" in r_macro.text

