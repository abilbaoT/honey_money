"""Focused behavioral tests for Honey Money redesign contracts, bugfixes, queue hygiene, and app lifecycle."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src import db, state as st, user_settings
from src.deep import agent as deep_agent
from src.deep import llm as deep_llm
from src.deep import numbers as deep_numbers
from src.financials.facts import CompanyFacts, Fact
from src.monitoring.config import load as load_mon_cfg
from src.portfolio import store as pf_store
from src.screening.config.settings import settings
from src.ui.app import create_app


def _mk_fact(end: str, val: float, form: str = "10-Q", start: str = "") -> Fact:
    return Fact(
        end=end,
        val=val,
        filed=end,
        form=form,
        start=start or end,
        accn=f"acc-{end}",
        tag="TestTag",
    )


def _seed_basic_deep(
    conn: sqlite3.Connection,
    *,
    cik: str,
    ticker: str,
    name: str,
    strategy_id: str,
    analysis_id: int,
    fast_run_id: int,
    price: float,
    base_low: float,
    weighted_value: float,
    cutoff: str = "2026-12-01",
    with_technical: bool = False,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO company (cik, ticker, name, sic, industry) VALUES (?, ?, ?, '3140', 'NoDur')",
        (cik, ticker, name),
    )
    conn.execute(
        "INSERT OR IGNORE INTO fast_run (id, run_dir, run_name, strategy_id, strategy_version, data_cutoff) "
        "VALUES (?, ?, ?, ?, '2.2.0', ?)",
        (fast_run_id, f"r{fast_run_id}", f"{cutoff}_{strategy_id}", strategy_id, cutoff),
    )
    conn.execute(
        "INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, stage, mode, deep_config_version, inputs_key, price) "
        "VALUES (?, ?, ?, ?, ?, 'done', 'llm', '3.0.0', ?, ?)",
        (analysis_id, cik, strategy_id, fast_run_id, cutoff, f"k{analysis_id}", price),
    )
    conn.execute(
        "INSERT INTO scenario VALUES (?, 'bear', 0.25, 'fixed', ?, ?, ?, 0.05)",
        (analysis_id, base_low * 0.75, base_low * 0.80, base_low * 0.85),
    )
    conn.execute(
        "INSERT INTO scenario VALUES (?, 'base', 0.50, 'fixed', ?, ?, ?, 0.12)",
        (analysis_id, base_low, base_low * 1.10, base_low * 1.20),
    )
    conn.execute(
        "INSERT INTO scenario VALUES (?, 'bull', 0.25, 'fixed', ?, ?, ?, 0.17)",
        (analysis_id, base_low * 1.30, base_low * 1.40, base_low * 1.50),
    )
    conn.execute(
        "INSERT INTO result VALUES (?, 'numbers', ?)",
        (
            analysis_id,
            json.dumps({
                "base": {"revenue": 1000.0, "margin": 0.20, "shares": 10.0, "as_of": "2026-09-30", "price": price},
                "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
                "scenarios": {
                    "bear": {"probability": 0.25, "revenue_growth": 0.02, "fcf_margin": 0.15},
                    "base": {"probability": 0.50, "revenue_growth": 0.08, "fcf_margin": 0.20},
                    "bull": {"probability": 0.25, "revenue_growth": 0.14, "fcf_margin": 0.24},
                },
                "comparison": {"weighted_value": weighted_value},
                "weighted_return": 0.12,
            }),
        ),
    )
    if with_technical:
        plan_obj = {
            "plan_status": "ENTER_INITIAL",
            "plan_label": "Entrada inicial disponible",
            "max_acceptable_price": min(base_low, weighted_value),
            "allow_average_down": True,
            "allow_pyramiding": False,
            "tranches": [],
            "material_warnings": [],
        }
        prof_obj = {
            "analysis_date": cutoff,
            "current_price": {"close": price, "date": cutoff},
            "regime": {"value": "UPTREND"},
            "extension": {"extension_status": "NORMAL"},
            "volatility": {"atr_pct": 0.02},
            "nearest_support_zones": [],
        }
        conn.execute(
            "INSERT INTO technical_plan (cik, strategy_id, ticker, analysis_id, analysis_mode, cutoff, config_version, "
            "price, max_acceptable_price, plan_status, regime, extension, technical_reliability, allow_average_down, "
            "allow_pyramiding, thesis_state, alert_level, macro_alert_level, profile_json, plan_json, explain_json, created_at) "
            "VALUES (?, ?, ?, ?, 'llm', ?, '1.1.0', ?, ?, 'ENTER_INITIAL', 'UPTREND', 'NORMAL', 'HIGH', 1, 0, 'intacta', 0, 0, ?, ?, NULL, ?)",
            (cik, strategy_id, ticker, analysis_id, cutoff, price, min(base_low, weighted_value), json.dumps(prof_obj), json.dumps(plan_obj), cutoff),
        )


def test_config_retention_and_codex_effort():
    mcfg = load_mon_cfg()
    assert int(mcfg["triggers"]["freshness"]["retention_days"]) == 45

    acfg = deep_agent.load()
    assert int(acfg["max_rounds"]) >= 15  # a full DEEP with validation retries needs about 12 rounds
    assert int(acfg["max_zero_retries"]) == 2
    codex_args = acfg["agents"]["codex"]["args"]
    assert any("model_reasoning_effort" in str(a) and "medium" in str(a) for a in codex_args)


def test_annual_capex_proration_fallback_and_quarterly_untouched():
    q_dates = ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"]
    rev = [_mk_fact(d, 250_000_000.0) for d in q_dates]
    ocf = [_mk_fact(d, 80_000_000.0) for d in q_dates]
    sbc = [_mk_fact(d, 10_000_000.0) for d in q_dates]

    # Case 1: full quarterly capex present -> NO fallback
    cap_full = [_mk_fact(d, 5_000_000.0) for d in q_dates]
    cf_full = CompanyFacts(
        cik="0001111111", standard="US-GAAP", currency="USD", filer_category="large",
        latest_period_end="2026-09-30", fiscal_years=["2025-12-31"],
        quarters={"revenue": rev, "operating_cash_flow": ocf, "capex": cap_full, "stock_based_compensation": sbc},
        annual={"capex": {"2025-12-31": _mk_fact("2025-12-31", 20_000_000.0, form="10-K")}},
        instants={},
    )
    rows_full, meta_full = deep_numbers._fcf_sbc_with_meta(cf_full)
    assert meta_full is None
    assert len(rows_full) == 4
    assert sum(v for _, v in rows_full) == pytest.approx(260_000_000.0)

    # Case 2: HRMY-like missing 2026 quarterly capex -> prorates 10-K capex / 4
    cap_partial = [_mk_fact("2025-12-31", 4_000_000.0)]
    cf_miss = CompanyFacts(
        cik="0001802665", standard="US-GAAP", currency="USD", filer_category="large",
        latest_period_end="2026-09-30", fiscal_years=["2025-12-31"],
        quarters={"revenue": rev, "operating_cash_flow": ocf, "capex": cap_partial, "stock_based_compensation": sbc},
        annual={"capex": {"2025-12-31": _mk_fact("2025-12-31", 4_000_000.0, form="10-K")}},
        instants={},
    )
    rows_miss, meta_miss = deep_numbers._fcf_sbc_with_meta(cf_miss)
    assert meta_miss is not None
    assert meta_miss["quarters_prorated"] == 3
    assert meta_miss["annual_capex"] == pytest.approx(4_000_000.0)
    # 4 * (80 - 10) = 280M minus (4M actual Q4 + 3 * 1M prorated) = 273M
    assert sum(v for _, v in rows_miss) == pytest.approx(273_000_000.0)
    b, sigs = deep_numbers.base(
        cf_miss, 35.0, 10_000_000.0, 0.0,
        {"items": [], "after_tax": 0.0, "tax_rate": 0.21},
        share_change=0.0, tax=0.21,
    )
    assert b.margin == pytest.approx(0.273)
    assert any(s.name == "fcf_after_sbc_margin_ttm" and "prorrateado del último 10-K" in s.detail for s in sigs)

    # Case 3: stale 10-K older than 540 days -> does NOT fabricate fallback
    cf_stale = CompanyFacts(
        cik="0001802666", standard="US-GAAP", currency="USD", filer_category="large",
        latest_period_end="2026-09-30", fiscal_years=["2023-12-31"],
        quarters={"revenue": rev, "operating_cash_flow": ocf, "capex": cap_partial, "stock_based_compensation": sbc},
        annual={"capex": {"2023-12-31": _mk_fact("2023-12-31", 4_000_000.0, form="10-K")}},
        instants={},
    )
    rows_stale, meta_stale = deep_numbers._fcf_sbc_with_meta(cf_stale)
    assert meta_stale is None
    assert len(rows_stale) == 1
    # Case 4: DOCS-like gaps inside the fiscal year the latest 10-K covers -> also prorated
    cap_in_year = [_mk_fact("2026-09-30", 3_000_000.0), _mk_fact("2026-06-30", 3_000_000.0)]
    cf_in_year = CompanyFacts(
        cik="0001516513", standard="US-GAAP", currency="USD", filer_category="large",
        latest_period_end="2026-09-30", fiscal_years=["2026-03-31"],
        quarters={"revenue": rev, "operating_cash_flow": ocf, "capex": cap_in_year, "stock_based_compensation": sbc},
        annual={"capex": {"2026-03-31": _mk_fact("2026-03-31", 8_000_000.0, form="10-K")}},
        instants={},
    )
    rows_in_year, meta_in_year = deep_numbers._fcf_sbc_with_meta(cf_in_year)
    assert meta_in_year["quarters_prorated"] == 2
    # 280M minus (3M + 3M actual + 2 * 2M prorated) = 270M
    assert sum(v for _, v in rows_in_year) == pytest.approx(270_000_000.0)
    assert deep_numbers.has_starting_point(cf_in_year)

    # Without 12 months of FCF − SBC there is no starting point: DEEP must skip valuation instead of crashing
    assert deep_numbers.has_starting_point(cf_full)
    assert not deep_numbers.has_starting_point(cf_stale)


def test_cancel_only_prunes_new_requests_from_the_cancelled_worker(tmp_path, monkeypatch):
    import json
    from src import db
    from src.ui import jobs
    from src.deep import llm

    path = tmp_path / "isolated.db"
    db.connect(path).close()
    monkeypatch.setattr(jobs, "db_path", lambda: path)
    monkeypatch.setattr(jobs, "connect", lambda: db.connect(path))
    monkeypatch.setattr(llm, "queue_dir", lambda: tmp_path)
    job = jobs.Job("1", "deep", "A", "A", "deep", _worker_pid=123, _pre_queue_reqs={"old.request.json"})
    for key, pid in (("old", 123), ("own", 123), ("other", 456)):
        (tmp_path / f"{key}.request.json").write_text(json.dumps({"pid": pid}))
        (tmp_path / f"{key}.response.json").write_text("{}")
    jobs.JobManager()._cleanup_queue_files(job, drop_new_requests=True)
    assert {p.name for p in tmp_path.glob("*.json")} == {
        f"{key}.{kind}.json" for key in ("old", "other") for kind in ("request", "response")}


def test_prune_orphan_queue_files_and_agent_retry(tmp_path: Path, monkeypatch):
    q = tmp_path / "deep" / "queue"
    q.mkdir(parents=True)
    monkeypatch.setattr(deep_llm, "queue_dir", lambda: q)

    conn = db.connect(tmp_path / "federales.db")
    conn.execute(
        "INSERT INTO llm_call (key, stage, backend, provider, model, created_at, response) "
        "VALUES ('cached_k', 'thesis:AAA', 'queue', 'openai', 'codex', '2026-12-01T00:00:00Z', '{}')"
    )
    conn.commit()

    # Orphan response (no request), cached pair, pending pair to keep, cancelled request to drop
    (q / "orphan.response.json").write_text("{}", encoding="utf-8")
    (q / "cached_k.request.json").write_text(json.dumps({"key": "cached_k"}), encoding="utf-8")
    (q / "cached_k.response.json").write_text("{}", encoding="utf-8")
    (q / "keep_me.request.json").write_text(json.dumps({"key": "keep_me"}), encoding="utf-8")
    (q / "drop_me.request.json").write_text(json.dumps({"key": "drop_me"}), encoding="utf-8")

    stats = deep_llm.prune_orphan_queue_files(conn=conn, drop_request_names={"drop_me.request.json"})
    conn.close()
    assert stats["removed_responses"] == 2
    assert stats["removed_requests"] == 2
    assert (q / "keep_me.request.json").is_file()
    assert not (q / "orphan.response.json").exists()
    assert not (q / "cached_k.request.json").exists()
    assert not (q / "drop_me.request.json").exists()

    # Agent retries on transient 0-answer pass before succeeding
    monkeypatch.setattr(deep_llm, "is_llm_enabled", lambda conn=None: True)
    monkeypatch.setattr(deep_agent, "load", lambda: {"max_rounds": 6, "max_zero_retries": 2})
    answers_seq = iter([0, 1])
    pending_left = {"open": True}
    calls = {"steps": 0, "answer_queue": 0}

    def fake_step():
        calls["steps"] += 1
        deep_llm.requested.get().update(fake_unanswered())

    def fake_unanswered():
        return ["x"] if pending_left["open"] else []

    def fake_answer_queue(echo, *, requests):
        assert requests == {"x"}
        calls["answer_queue"] += 1
        n = next(answers_seq, 0)
        if n > 0:
            pending_left["open"] = False
        return n

    monkeypatch.setattr(deep_agent, "unanswered", fake_unanswered)
    monkeypatch.setattr(deep_agent, "answer_queue", fake_answer_queue)
    deep_agent.run_until_answered(fake_step, echo=lambda _: None)
    assert calls["answer_queue"] == 2
    assert calls["steps"] == 3


def test_heartbeat_and_shutdown_endpoints(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    # Default test mode: simulated safe shutdown
    client_sim = TestClient(create_app())
    hb = client_sim.post("/api/heartbeat")
    assert hb.status_code == 200 and hb.json().get("ok") is True
    sd = client_sim.post("/api/shutdown")
    assert sd.status_code == 200 and sd.json().get("simulated") is True

    # Explicit shutdown callback invoked when enabled
    fired = threading.Event()
    client_live = TestClient(create_app(shutdown_enabled=True, shutdown_callback=fired.set))
    sd_live = client_live.post("/api/shutdown")
    assert sd_live.status_code == 200 and sd_live.json().get("ok") is True
    assert fired.wait(timeout=2.0)


def test_settings_form_accepts_unchanged_tranches_when_saving_cash(tmp_path, monkeypatch):
    from src.ui.data import load_user_settings_view

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")
    client = TestClient(create_app())
    groups = load_user_settings_view()["groups"]
    form = {row["key"]: row["shown"] for rows in groups.values() for row in rows}
    form["cash_eur"] = "123"
    response = client.post("/settings/user", data=form, follow_redirects=False)
    assert response.status_code == 303 and "err=" not in response.headers["location"]
    assert user_settings.stored() == {"cash_eur": 123.0}


def test_settings_restore_validation_and_backup_copy(tmp_path: Path, monkeypatch):
    from src.portfolio.config import load as portfolio_config

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")

    live_path = tmp_path / "federales.db"
    c_live = db.connect(live_path)
    c_live.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000001', 'OLD', 'Old Co', '3140', 'NoDur')")
    user_settings.save(c_live, {"trades.default_commission_eur": 1.25})
    c_live.commit()
    c_live.close()

    client = TestClient(create_app())

    # 1. Rejects non-SQLite bytes
    r_bad = client.post(
        "/settings/restore",
        files={"backup_file": ("notadb.txt", b"hello world not sqlite" * 10, "application/octet-stream")},
        follow_redirects=False,
    )
    assert r_bad.status_code == 303 and "err=" in r_bad.headers["location"]

    # 2. Rejects valid SQLite missing required core tables
    empty_sqlite = tmp_path / "empty_other.db"
    sc = sqlite3.connect(empty_sqlite)
    sc.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY)")
    sc.commit()
    sc.close()
    r_missing = client.post(
        "/settings/restore",
        files={"backup_file": ("other.db", empty_sqlite.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )
    assert r_missing.status_code == 303 and "err=" in r_missing.headers["location"]

    # 3. Restores valid backup and preserves safety .pre_restore_*.bak copy
    good_bak = tmp_path / "good_backup.db"
    c_bak = db.connect(good_bak)
    c_bak.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000002', 'REST', 'Restored Co', '3140', 'NoDur')")
    user_settings.save(c_bak, {"trades.default_commission_eur": 2.50})
    c_bak.commit()
    c_bak.close()
    assert portfolio_config()["trades"]["default_commission_eur"] == 1.25

    r_ok = client.post(
        "/settings/restore",
        files={"backup_file": ("honey_money_2026-12-07.db", good_bak.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303 and "msg=" in r_ok.headers["location"]
    assert portfolio_config()["trades"]["default_commission_eur"] == 2.50
    baks = list(tmp_path.glob("*.pre_restore_*.bak"))
    assert len(baks) == 1

    c_after = db.connect(live_path)
    tickers = {r[0] for r in c_after.execute("SELECT ticker FROM company").fetchall()}
    c_after.close()
    assert "REST" in tickers and "OLD" not in tickers


def test_restore_upgrades_old_backups_and_never_replaces_the_live_db_with_one_it_cannot_open(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")

    live_path = tmp_path / "federales.db"
    c_live = db.connect(live_path)
    c_live.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000001', 'LIVE', 'Live', '', '')")
    c_live.commit()
    c_live.close()
    client = TestClient(create_app())

    def live_tickers():
        c = sqlite3.connect(live_path)
        try:
            return {r[0] for r in c.execute("SELECT ticker FROM company")}
        finally:
            c.close()

    def post(path: Path):
        return client.post(
            "/settings/restore",
            files={"backup_file": ("copy.db", path.read_bytes(), "application/octet-stream")},
            follow_redirects=False,
        ).headers["location"]

    # While a task is running nothing is restored.
    import os

    busy = sqlite3.connect(live_path)
    busy.execute(
        "INSERT INTO background_task (id, action, scope_key, label, status, pid, started_at) "
        "VALUES ('busy', 'update_full', 'global:update', 'Update', 'running', ?, '2026-12-17T10:00:00+00:00')",
        (os.getpid(),),
    )
    busy.commit()
    any_copy = tmp_path / "any.db"
    db.connect(any_copy).close()
    assert "err=" in post(any_copy) and live_tickers() == {"LIVE"}
    busy.execute("DELETE FROM background_task WHERE id = 'busy'")
    busy.commit()
    busy.close()

    # A backup written by a newer version is refused before touching anything.
    newer = tmp_path / "newer.db"
    db.connect(newer).close()
    raw = sqlite3.connect(newer)
    raw.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    raw.commit()
    raw.close()
    assert "err=" in post(newer) and live_tickers() == {"LIVE"}

    # A backup whose upgrade fails leaves the live database as it was (and no restore copy is made).
    def failing_migrate(conn):
        raise db.SchemaError("Migration 13 failed and was rolled back")

    good = tmp_path / "good.db"
    c_good = db.connect(good)
    c_good.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000002', 'BAK', 'Bak', '', '')")
    c_good.commit()
    c_good.close()
    monkeypatch.setattr("src.db.migrate", failing_migrate)
    assert "err=" in post(good) and live_tickers() == {"LIVE"}
    assert not list(tmp_path.glob("*.pre_restore_*.bak"))
    monkeypatch.undo()
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")

    # A schema-10 backup (an older installation) is upgraded and restored with its rows.
    old = tmp_path / "old.db"
    raw = sqlite3.connect(old)
    for n, script in enumerate(db.MIGRATIONS[:10], start=1):
        raw.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    raw.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000003', 'OLDV', 'Old', '', '')")
    raw.commit()
    raw.close()
    location = post(old)
    assert "msg=" in location, location
    assert live_tickers() == {"OLDV"}
    c_after = db.connect(live_path)
    try:
        assert c_after.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    finally:
        c_after.close()
    safety = list(tmp_path.glob("*.pre_restore_*.bak"))
    assert len(safety) == 1
    c_safe = sqlite3.connect(safety[0])
    try:
        assert {r[0] for r in c_safe.execute("SELECT ticker FROM company")} == {"LIVE"}
    finally:
        c_safe.close()


def test_task_center_releases_reused_pids_and_always_lists_running_tasks(tmp_path: Path, monkeypatch):
    import os
    import subprocess
    import sys
    from src.ui import jobs

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = db.connect(tmp_path / "federales.db")
    other = subprocess.Popen(
        ["cmd", "/c", "ping -n 30 127.0.0.1 >NUL"] if os.name == "nt" else ["sleep", "30"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        assert jobs._pid_alive(os.getpid()) is True            # this Python process
        assert jobs._pid_alive(other.pid) is False             # alive, but not one of our tasks
        conn.execute(
            "INSERT INTO background_task (id, action, scope_key, label, status, pid, started_at) "
            "VALUES ('reused', 'update_full', 'global:update', 'Update', 'running', ?, '2026-01-01T00:00:00+00:00')",
            (other.pid,),
        )
        conn.execute(
            "INSERT INTO background_task (id, action, scope_key, label, status, pid, started_at) "
            "VALUES ('oldlive', 'macro', 'action:macro', 'Macro', 'running', ?, '2025-01-01T00:00:00+00:00')",
            (os.getpid(),),
        )
        for i in range(30):                                     # newer finished tasks fill the page
            conn.execute(
                "INSERT INTO background_task (id, action, scope_key, label, status, started_at) "
                "VALUES (?, 'fast_run', 'action:fast', 'FAST', 'done', ?)",
                (f"d{i}", f"2026-12-{i % 28 + 1:02d}T10:00:00+00:00"),
            )
        conn.commit()
        jm = jobs.JobManager()
        assert jm.running_count() == 1
        status = conn.execute("SELECT status FROM background_task WHERE id = 'reused'").fetchone()[0]
        assert status == "error"
        listed = jm.list_jobs()
        assert len(listed) == 25 and any(j["id"] == "oldlive" for j in listed)
        assert "action:macro" in jm.active_scopes()
    finally:
        other.kill()
        conn.close()


def test_a_former_ticker_on_the_users_records_still_opens_the_company(tmp_path: Path, monkeypatch):
    from src.portfolio import market

    monkeypatch.setattr(market, "_latest_universe_index", lambda: ({}, {}))
    conn = db.connect(tmp_path / "federales.db")
    try:
        st.ensure_company(conn, "0000910521", "DECK", "Deckers")
        conn.execute(
            "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at) "
            "VALUES ('0000910521', 'DECK', 'EXTERNAL', 'open', '2026-11-01')"
        )
        st.ensure_company(conn, "0000910521", "DCKX", "Deckers")       # the issuer changes symbol
        conn.commit()
        assert market.resolve_us_company(conn, "DECK")["cik"] == "0000910521"
        assert market.resolve_us_company(conn, "dckx")["ticker"] == "DCKX"
        with pytest.raises(ValueError):
            market.resolve_us_company(conn, "ZZZZ")
    finally:
        conn.close()


def test_technical_chart_reads_the_cache_the_engine_writes(tmp_path: Path, monkeypatch):
    custom = tmp_path / "elsewhere"
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(settings, "CACHE_DIR", custom)
    from src.technical.fetch import cache_dir

    rows = ["datetime,open,high,low,close,volume"] + [
        f"2026-11-{d:02d},10,11,9,10.5,1000" for d in range(2, 28)
    ]
    (cache_dir() / "BRK-B_daily.csv").write_text("\n".join(rows), encoding="utf-8")
    from src.ui.data import load_technical_chart_data

    chart = load_technical_chart_data("BRK.B", cutoff="2026-12-01")
    assert len(chart["candles"]) == 26 and chart["sma20"]
    assert load_technical_chart_data("NOPE")["candles"] == []


def test_watchlist_duplicate_guard_above_max_price_and_two_stage_tasks(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")

    cdir = tmp_path / "cache" / "portfolio"
    cdir.mkdir(parents=True)
    pd.DataFrame([("2026-12-01", 100.0, 100.0, 0.0, 0.0)], columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(cdir / "DECK_market.csv", index=False)
    pd.DataFrame([("2026-12-01", 150.0, 150.0, 0.0, 0.0)], columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(cdir / "PRIC_market.csv", index=False)
    pd.DataFrame([("2026-12-01", 1.10)], columns=["date", "rate"]).to_csv(cdir / "fx_EURUSD.csv", index=False)

    conn = db.connect(tmp_path / "federales.db")
    # DECK: in range (price 100 <= max 120) under two strategies; open in VALUE_INVESTING
    _seed_basic_deep(conn, cik="0000910521", ticker="DECK", name="Deckers", strategy_id="VALUE_INVESTING", analysis_id=1, fast_run_id=1, price=100.0, base_low=120.0, weighted_value=125.0, with_technical=True)
    _seed_basic_deep(conn, cik="0000910521", ticker="DECK", name="Deckers", strategy_id="MID_LARGE_COMPOUNDER", analysis_id=2, fast_run_id=2, price=100.0, base_low=120.0, weighted_value=125.0, with_technical=False)
    # PRIC: over max acceptable price (price 150 > max 110), NO technical -> 2-stage Watchlist allowed, no technical nag!
    _seed_basic_deep(conn, cik="0000910599", ticker="PRIC", name="Pricey Co", strategy_id="VALUE_INVESTING", analysis_id=3, fast_run_id=1, price=150.0, base_low=110.0, weighted_value=112.0, with_technical=False)
    conn.execute(
        "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) "
        "VALUES ('0000910521', 'DECK', 'Deckers', 'VALUE_INVESTING', 'open', '2026-12-01')"
    )
    # Insert macro snapshot with tension alert to verify renamed volatility task
    conn.execute(
        "INSERT INTO macro_snapshot (cutoff, macro_config_version, alert_level, alert_label, payload_json, created_at) "
        "VALUES ('2026-12-01', '1.0.0', 2, 'Tensión', '{}', '2026-12-01T00:00:00Z')"
    )
    conn.commit()
    st.sync_all_states(conn)

    # Duplicate exact (cik, strategy_id) already open in portfolio is rejected
    with pytest.raises(ValueError):
        pf_store.add_to_watchlist(conn, "DECK", "VALUE_INVESTING")

    # Different strategy on same cik IS allowed and annotated as in_portfolio_other_strategy
    pf_store.add_to_watchlist(conn, "DECK", "MID_LARGE_COMPOUNDER")
    # PRIC (2 stages only, no technical) IS allowed in Watchlist
    pf_store.add_to_watchlist(conn, "PRIC", "VALUE_INVESTING")

    from src.ui import data as ui_data
    wl = ui_data.load_watchlist_view()["watchlist"]
    by_key = {(x["ticker"], x["strategy_id"]): x for x in wl["active"]}
    other_pos = by_key[("DECK", "MID_LARGE_COMPOUNDER")]["in_portfolio_other_strategy"]
    assert other_pos and other_pos["strategy_id"] == "VALUE_INVESTING"
    assert by_key[("PRIC", "VALUE_INVESTING")]["above_max_price"] is True

    # recommended_tasks: skips run_technical nag for PRIC (150 > 110 * 1.05), renames macro volatility task
    tasks = st.recommended_tasks(conn)
    assert not any(t.get("kind") == "run_technical" and t.get("ticker") == "PRIC" for t in tasks)
    macro_wl = [t for t in tasks if t.get("kind") == "review_watchlist"]
    assert macro_wl and "Volatilidad alta" in macro_wl[0]["title"]
    conn.close()

    client = TestClient(create_app())
    wl_html = client.get("/watchlist").text
    assert "En Cartera" in wl_html
    assert "PRIC" in wl_html
    # Pasar a Cartera hidden for PRIC above max price
    assert "/portfolio?prefill=PRIC" not in wl_html

    # Server-side guard blocks buying a new studied position above DEEP max acceptable price
    r_buy = client.post(
        "/portfolio/trade",
        data={
            "ticker": "PRIC", "trade_type": "BUY", "trade_date": "2026-12-01",
            "shares": "5", "price_usd": "150.0", "strategy_id": "VALUE_INVESTING", "fx_eurusd": "1.10",
        },
        follow_redirects=False,
    )
    assert r_buy.status_code == 303 and "err=" in r_buy.headers["location"]

    # /deep/{id} renders inside Vista 360° (HTTP 200)
    r_d = client.get("/deep/1")
    assert r_d.status_code == 200 and "Seguimiento" in r_d.text

    # /technical?ticker=MISSING shows specific empty message even though DECK has a plan
    r_tm = client.get("/technical?ticker=ANF")
    assert r_tm.status_code == 200 and "ANF" in r_tm.text and "no tiene plan de análisis técnico guardado todavía" in r_tm.text


def test_deep_diff_single_notice_and_spanish_colors(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")

    conn = db.connect(tmp_path / "federales.db")
    _seed_basic_deep(conn, cik="0000910521", ticker="DECK", name="Deckers", strategy_id="VALUE_INVESTING", analysis_id=10, fast_run_id=1, price=100.0, base_low=120.0, weighted_value=125.0, cutoff="2026-11-01")
    _seed_basic_deep(conn, cik="0000910521", ticker="DECK", name="Deckers", strategy_id="VALUE_INVESTING", analysis_id=11, fast_run_id=1, price=101.0, base_low=120.0, weighted_value=125.0, cutoff="2026-12-01")
    from src.deep import reconcile as REC
    diff_obj = REC.compute_diff(conn, 10, 11)
    diff_obj["material_changes"] = []
    diff_obj["checklist"]["changed_signals"] = [{"label": "Deuda", "from": "green", "to": "amber", "severity": "critical"}]
    conn.execute(
        "INSERT INTO analysis_reconciliation (cik, strategy_id, prev_analysis_id, new_analysis_id, cutoff, diff_json, status, created_at, updated_at) "
        "VALUES ('0000910521', 'VALUE_INVESTING', 10, 11, '2026-12-01', ?, 'python_only', '2026-12-01', '2026-12-01')",
        (json.dumps(diff_obj),),
    )
    conn.commit()
    conn.close()

    client = TestClient(create_app())
    html = client.get("/deep/11/diff").text
    assert html.count("Sin cambios materiales") == 1
    assert "Verde" in html and "Ámbar" in html


def test_weekly_review_dismiss_deep_read_news_filter_and_liquidity(tmp_path: Path, monkeypatch):
    from datetime import date as _date
    from src.monitoring.news import is_relevant_company_news

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")

    # 1. Company news relevance filter blocks generic Yahoo/Finnhub syndication noise
    assert is_relevant_company_news("Zacks Industry Outlook Highlights Dell and Apple", "", "AAPL", "Apple Inc.") is True
    assert is_relevant_company_news("Bitcoin rises to $46.5k after encryption fears spark crypto crash", "", "AAPL", "Apple Inc.") is False
    assert is_relevant_company_news("The Best 3 ETFs to Buy for 2027 That Don't Lean on AI Stocks", "", "AAPL", "Apple Inc.") is False
    assert is_relevant_company_news("Google Should Be the Winner in AI Agents. Meta’s Muse Is Winning Instead", "", "AAPL", "Apple Inc.") is False
    assert is_relevant_company_news("Google Should Be the Winner in AI Agents. Meta’s Muse Is Winning Instead", "", "META", "Meta Platforms, Inc.") is True
    assert is_relevant_company_news("HOKA sales surge drives Deckers Outdoor quarter", "", "DECK", "Deckers Outdoor Corp") is True

    today = _date.today().isoformat()
    conn = db.connect(tmp_path / "federales.db")
    _seed_basic_deep(
        conn, cik="0000320193", ticker="AAPL", name="Apple Inc.", strategy_id="VALUE_INVESTING",
        analysis_id=50, fast_run_id=1, price=200.0, base_low=240.0, weighted_value=250.0, cutoff=today, with_technical=True,
    )
    conn.execute("UPDATE analysis SET updated_at=? WHERE id=50", (f"{today}T09:00:00+00:00",))
    # Seed 1 already-resolved alert and 1 active context alert detected today
    conn.execute(
        "INSERT INTO monitoring_event (id, cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, detail, status, recommends_deep, decided_at) "
        "VALUES (101, '0000320193', 'VALUE_INVESTING', 'AAPL', 'insider_sale_ceo_cfo', 'trigger', 'sec', ?, ?, 'k101', 'AAPL resuelto previo', 'det', 'resolved', 1, ?)",
        (today, f"{today}T08:00:00+00:00", f"{today}T08:30:00+00:00"),
    )
    conn.execute(
        "INSERT INTO monitoring_event (id, cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, detail, status, recommends_deep) "
        "VALUES (102, '0000320193', 'VALUE_INVESTING', 'AAPL', 'sec_8k_context', 'context', 'sec', ?, ?, 'k102', 'AAPL 8-K informativo', 'det', 'unread', 0)",
        (today, f"{today}T09:00:00+00:00"),
    )
    user_settings.save(conn, {"cash_eur": 5000.0})
    conn.commit()
    conn.close()

    client = TestClient(create_app())

    # 2. Home shows unread recent DEEP, then clears automatically upon opening /deep/50
    home_before = client.get("/").text
    assert "Análisis DEEP listos para leer" in home_before and "/deep/50" in home_before
    assert client.get("/deep/50").status_code == 200
    home_after = client.get("/").text
    assert "Análisis DEEP listos para leer" not in home_after

    # 3. Hiding alert 102 keeps BOTH 101 (resolved) and 102 (dismissed) in closed drawer
    r_hide = client.post("/monitoring/events/102/status", data={"status": "dismissed", "return_to": "/?tab=revision"}, follow_redirects=False)
    assert r_hide.status_code == 303
    rev_after_hide = client.get("/?tab=revision").text
    assert "AAPL resuelto previo" in rev_after_hide and "AAPL 8-K informativo" in rev_after_hide
    assert "Avisos resueltos u ocultados en este periodo (2)" in rev_after_hide

    # 4. Marking weekly review clears all alerts detected prior to the review timestamp
    r_mark = client.post("/monitoring/weekly-reviewed", data={"return_to": "/?tab=revision"}, follow_redirects=False)
    assert r_mark.status_code == 303
    rev_after_mark = client.get("/?tab=revision").text
    assert "Sin novedades relevantes ni disparadores" in rev_after_mark
    assert "AAPL 8-K informativo" not in rev_after_mark

    # 5. /allocate excludes EXTERNAL from strategy selector
    alloc_html = client.get("/allocate?amount=1000").text
    assert 'value="EXTERNAL"' not in alloc_html

    # 6. Portfolio trade with cash_source=liquidity updates cash_eur cleanly (and new_money leaves it intact)
    r_buy_new = client.post(
        "/portfolio/trade",
        data={
            "ticker": "AAPL|VALUE_INVESTING", "trade_type": "BUY", "trade_date": today,
            "shares": "5", "price_usd": "200.0", "fx_eurusd": "1.0", "commission_usd": "0",
            "cash_source": "new_money", "price_confirmed": "1",
        },
        follow_redirects=False,
    )
    assert r_buy_new.status_code == 303 and "err=" not in r_buy_new.headers["location"]
    assert user_settings.value("cash_eur") == pytest.approx(5000.0)

    r_buy_liq = client.post(
        "/portfolio/trade",
        data={
            "ticker": "AAPL|VALUE_INVESTING", "trade_type": "BUY", "trade_date": today,
            "shares": "5", "price_usd": "200.0", "fx_eurusd": "1.0", "commission_usd": "0",
            "cash_source": "liquidity", "price_confirmed": "1",
        },
        follow_redirects=False,
    )
    assert r_buy_liq.status_code == 303 and "err=" not in r_buy_liq.headers["location"]
    assert user_settings.value("cash_eur") == pytest.approx(4000.0)

    # 7. Vista 360º Seguimiento has 3 unified blocks (no bear/base/bull noise), Summary keeps graphic timeline & no Notes UI
    seg_html = client.get("/company/AAPL?strategy=VALUE_INVESTING&tab=seguimiento").text
    assert "Criterios de salida de" in seg_html
    assert "Reglas de invalidación" in seg_html
    assert "Semáforo de hitos de confirmación" in seg_html
    assert "Línea temporal de cambios" not in seg_html

    res_html = client.get("/company/AAPL?strategy=VALUE_INVESTING&tab=resumen").text
    assert "hm-timeline" in res_html
    assert "Línea temporal completa" in res_html
    assert "Añadir nota</h3>" not in res_html
    # Technical tab appears before Tracking tab, and Journal tab is removed
    assert res_html.index("tab=tecnico") < res_html.index("tab=seguimiento")
    assert "tab=diario" not in res_html

    # 8. Diario global search placeholder, tabs (Noticias/Calendario/Diario) & Macro LLM-only button
    n_html = client.get("/journal").text
    assert "Noticias, calendario y diario" in n_html
    assert n_html.index("/journal?tab=noticias") < n_html.index("/journal?tab=calendario") < n_html.index("/journal?tab=diario")
    j_html = client.get("/journal?tab=diario").text
    assert "Buscar ticker o nombre" in j_html
    assert "Filtrar ticker" not in j_html
    m_html = client.get("/macro").text
    assert "Termómetro interno" not in m_html
    assert "Actualizar Macro y seguidas" not in m_html
    tr_html = client.get("/track-record?tab=forward").text
    assert tr_html.count("Calibración de proyecciones DEEP") == 1

    # 9. Voiding a liquidity-funded trade restores cash_eur accurately
    conn_v = db.connect()
    try:
        liq_tr = conn_v.execute(
            "SELECT id, cash_delta_eur FROM portfolio_trade WHERE voided_at IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert liq_tr is not None and float(liq_tr["cash_delta_eur"]) == pytest.approx(-1000.0)
        tid_to_void = int(liq_tr["id"])
    finally:
        conn_v.close()
    r_void = client.post(f"/portfolio/trade/{tid_to_void}/void", follow_redirects=False)
    assert r_void.status_code == 303 and "err=" not in r_void.headers["location"]
    assert user_settings.value("cash_eur") == pytest.approx(5000.0)

    # 10. Tolerant company search: unknown ticker redirects cleanly (no raw JSON 404), name search works
    r_miss = client.get("/company/search?q=ZZZZZ", follow_redirects=False)
    assert r_miss.status_code == 303 and "err=" in r_miss.headers["location"]
    r_direct_miss = client.get("/company/ZZZZZ", follow_redirects=False)
    assert r_direct_miss.status_code == 303 and "err=" in r_direct_miss.headers["location"]
    r_name = client.get("/company/search?q=Apple", follow_redirects=False)
    assert r_name.status_code == 303 and "/company/AAPL" in r_name.headers["location"]

    # 11. Dinero nuevo tab inside Cartera accepts arbitrary amounts (1255, 0) cleanly
    alloc_1255 = client.get("/portfolio?tab=dinero-nuevo&amount=1255&currency=USD")
    assert alloc_1255.status_code == 200 and 'value="1255.0"' in alloc_1255.text
    alloc_zero = client.get("/portfolio?tab=dinero-nuevo&amount=0&currency=EUR")
    assert alloc_zero.status_code == 200 and 'value="0.0"' in alloc_zero.text

    # 12. Legacy absolute path & relative runs/... path resolution in db.resolve_path & FastRun
    run_dir = tmp_path / "runs" / "2026-12-07_value-investing"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "company_scores.json").write_text(
        json.dumps({"data_cutoff": "2026-12-07", "strategy_id": "VALUE_INVESTING", "strategy_version": "2.2.0", "companies": []}),
        encoding="utf-8",
    )
    assert db.resolve_path("runs/2026-12-07_value-investing") == run_dir
    assert db.resolve_path(r"C:\old_folder\federales\data\runs\2026-12-07_value-investing") == run_dir
    from src.deep.fast_reader import read_fast_run
    fr = read_fast_run("runs/2026-12-07_value-investing")
    assert fr.strategy_id == "VALUE_INVESTING"

    # 13. Watchlist eligible_options excludes open portfolio (cik, strategy_id) pairs
    from src.ui import data as ui_data
    wl_v = ui_data.load_watchlist_view()
    assert not any(
        e["ticker"] == "AAPL" and e["strategy_id"] == "VALUE_INVESTING"
        for e in wl_v["eligible_options"]
    )


def test_portable_restore_preview_rollback_and_old_copies(tmp_path, monkeypatch):
    import io
    import zipfile
    from src.screening.config.settings import settings
    from src.ui.app import create_app
    from fastapi.testclient import TestClient
    from src import db

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    client = TestClient(create_app())
    db.connect().close()
    draft = tmp_path / "lab/sample.json"
    draft.parent.mkdir(exist_ok=True)
    draft.write_text('{"slug":"sample","strategy":{},"deep_profile":{}}', encoding="utf-8")
    (draft.parent / "secret.log").write_text("private", encoding="utf-8")
    response = client.get("/settings/portable")
    assert response.status_code == 200
    files = {"backup_file": ("backup.zip", response.content)}
    info = client.post("/settings/preview", files=files).json()
    assert "lab/sample.json" in info["files"] and "lab/secret.log" not in info["files"]
    draft.write_text('{"slug":"sample","strategy":{},"deep_profile":{},"local":true}', encoding="utf-8")
    conn = db.connect()
    conn.execute("INSERT INTO company(cik,ticker) VALUES ('0000000001','LIVE')")
    conn.commit()
    conn.close()
    from src import recovery
    with monkeypatch.context() as mp:
        def fail(*args):
            raise OSError("disk unavailable")
        mp.setattr(recovery, "_install_database", fail)
        assert "err=" in client.post("/settings/restore", files=files, follow_redirects=False).headers["location"]
    assert "local" in draft.read_text()
    conn = db.connect()
    assert conn.execute("SELECT ticker FROM company").fetchone()[0] == "LIVE"
    conn.close()
    assert "msg=" in client.post("/settings/restore", files=files, follow_redirects=False).headers["location"]
    assert "local" not in draft.read_text()
    assert (draft.parent / "secret.log").exists()
    previous = next(tmp_path.glob("*.pre_restore_*.zip"))
    assert previous.name in client.get("/settings").text
    client.post("/settings/delete-backup", data={"name": previous.name})
    assert not previous.exists()
    client.post("/settings/delete-backup", data={"name": "federales.db"})
    assert db.db_path().exists()

    for name in ("../escape.json", "C:/bad.json", "lab/SAMPLE.json", "lab/aux.json", "lab/linked.json"):
        stream = io.BytesIO(response.content)
        with zipfile.ZipFile(stream, "a") as z:
            entry = zipfile.ZipInfo(name)
            if "linked" in name:
                entry.external_attr = 0o120777 << 16
            z.writestr(entry, "{}")
        assert client.post("/settings/preview", files={"backup_file": ("bad.zip", stream.getvalue())}).status_code == 400


def test_class_rename_and_reused_symbol_are_not_interchangeable(tmp_path, monkeypatch):
    from src.portfolio import market
    from src.screening.config.settings import settings
    import json
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    u = tmp_path / "universe"
    u.mkdir()
    with db.connect(tmp_path / "federales.db") as conn:
        for i, groups in enumerate((("OLD", "A B", "REUSE"), ("NEW", "A B", "THIRD", "REUSE")), 1):
            issuers = [{"cik": str(j).zfill(10), "symbol": syms.split()[0], "classes_included": syms.split()}
                       for j, syms in enumerate(groups, 1)]
            (u / f"universe_snapshot_2026-01-0{i}.json").write_text(json.dumps({"canonical_issuers": issuers}))
        st.ensure_company(conn, "0000000002", "A", "Dual class")
        assert market.resolve_us_company(conn, "B")["ticker"] == "B"
        assert conn.execute("SELECT ticker FROM company WHERE cik='0000000002'").fetchone()[0] == "A"
        market.sync_symbols(conn, "2026-01-02")
        assert market.quote_symbol(conn, "0000000001", "OLD", "2026-01-01") == "OLD"
        assert market.quote_symbol(conn, "0000000001", "OLD", "2026-01-02") == "NEW"
        assert market.quote_symbol(conn, "0000000002", "B", "2026-01-02") == "B"
        assert market.quote_symbol(conn, "0000000002", "OTHER", "2026-01-02") is None
        assert market.quote_symbol(conn, "0000000003", "REUSE", "2026-01-02") is None
        with pytest.raises(ValueError):
            market.resolve_us_company(conn, "REUSE")
        monkeypatch.setattr(market, "_latest_universe_index", lambda: ({}, {}))
        assert market.resolve_us_company(conn, "B")["ticker"] == "B"
        assert market.resolve_us_company(conn, "2")["ticker"] == "A"
    conn.close()


def test_restore_refuses_missing_history_and_broken_quality_rules(tmp_path, monkeypatch):
    from src import recovery
    from src.screening.config.settings import settings

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    for sql in ("DROP TABLE journal_note",
                "INSERT INTO data_quality_proposal(ticker,cik,type,concept,tag,status) "
                "VALUES ('X','1','add_tag','missing','us-gaap:Unknown','accepted')"):
        path = tmp_path / ("lost.db" if sql.startswith("DROP") else "quality.db")
        conn = db.connect(path)
        conn.execute(sql)
        conn.commit()
        conn.close()
        with pytest.raises(ValueError):
            recovery.preview(path.read_bytes())
