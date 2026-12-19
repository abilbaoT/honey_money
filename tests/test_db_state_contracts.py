"""Contract tests for SCHEMA_13 hard constraints, company_strategy_state and retention cleanup."""
from datetime import date, timedelta
import sqlite3

import pytest

from src.db import connect
from src.deep import config as deep_config
from src import state


def _seed_fast_and_company(conn, cik="0000123456", ticker="ACME", strategy_id="VALUE_INVESTING",
                           cutoff="2026-12-01", strat_ver="2.2.0", gate="auto"):
    state.ensure_company(conn, cik, ticker, f"{ticker} Corp", "3571", "Software")
    cur = conn.execute(
        "INSERT INTO fast_run (run_dir, run_name, strategy_id, strategy_key, strategy_version, data_cutoff, is_latest, is_control) "
        "VALUES (?, ?, ?, 'value-investing', ?, ?, 1, 0)",
        (f"/tmp/{cutoff}_{strategy_id}_{cik}", f"{cutoff}_{strategy_id}", strategy_id, strat_ver, cutoff),
    )
    run_id = cur.lastrowid
    conn.execute(
        "INSERT INTO fast_company_result (fast_run_id, cik, ticker, name, rank, passed_filter, gate, selected, quality, valuation, vprof, combined) "
        "VALUES (?, ?, ?, ?, 1, 1, ?, ?, 85.0, 90.0, 88.0, 88.0)",
        (run_id, cik, ticker, f"{ticker} Corp", gate, 1 if gate == "auto" else 0),
    )
    conn.commit()
    return run_id


def test_foreign_keys_enabled_and_closed_check_constraints(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

        # Foreign key rejection: analysis with non-existent CIK
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, mode) "
                "VALUES ('9999999999', 999, 'VALUE_INVESTING', '2026-12-01', 'done', 'llm')"
            )

        run_id = _seed_fast_and_company(conn)

        # Invalid stage rejected by CHECK
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, mode) "
                "VALUES ('0000123456', ?, 'VALUE_INVESTING', '2026-12-01', 'invented_stage', 'llm')",
                (run_id,),
            )

        # Empty or EXTERNAL strategy_id rejected by CHECK on analysis
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, mode) "
                "VALUES ('0000123456', ?, 'EXTERNAL', '2026-12-01', 'done', 'llm')",
                (run_id,),
            )

        # Invalid portfolio status rejected by CHECK
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at) "
                "VALUES ('0000123456', 'ACME', 'EXTERNAL', 'pending', '2026-12-01')"
            )
    finally:
        conn.close()


def test_one_open_portfolio_position_per_cik(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        state.ensure_company(conn, "0000123456", "ACME", "ACME Corp", is_external=True)
        conn.execute(
            "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at) "
            "VALUES ('0000123456', 'ACME', 'EXTERNAL', 'open', '2026-12-01')"
        )
        conn.commit()

        # Second open position for the same CIK must be rejected by SQLite
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at) "
                "VALUES ('0000123456', 'ACME', 'VALUE_INVESTING', 'open', '2026-12-02')"
            )

        # Closed positions can coexist with an open one
        conn.execute(
            "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at, closed_at) "
            "VALUES ('0000123456', 'ACME', 'EXTERNAL', 'closed', '2025-01-01', '2025-06-01')"
        )
        conn.commit()
    finally:
        conn.close()


def test_stage_order_enforced_by_database(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        # 1. Blocked in FAST -> cannot insert DEEP analysis
        blocked_run = _seed_fast_and_company(conn, cik="0000111111", ticker="BLK", gate="blocked")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, mode, inputs_key) "
                "VALUES ('0000111111', ?, 'VALUE_INVESTING', '2026-12-01', 'collect', 'llm', 'k1')",
                (blocked_run,),
            )

        # 2. Eligible in FAST -> can start DEEP, but while unfinished cannot create Technical or active Watchlist
        ok_run = _seed_fast_and_company(conn, cik="0000222222", ticker="GOOD", gate="auto")
        cur = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key) "
            "VALUES ('0000222222', ?, 'VALUE_INVESTING', '2026-12-01', '2026-09-30', 'reading', 'llm', 'k1')",
            (ok_run,),
        )
        aid = cur.lastrowid
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO technical_plan (cik, strategy_id, ticker, analysis_id, cutoff, plan_status) "
                "VALUES ('0000222222', 'VALUE_INVESTING', 'GOOD', ?, '2026-12-01', 'ENTER_INITIAL')",
                (aid,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO watchlist_item (cik, ticker, strategy_id, status, added_at) "
                "VALUES ('0000222222', 'GOOD', 'VALUE_INVESTING', 'active', '2026-12-01')"
            )

        # 3. Once DEEP finishes, both Watchlist and Technical are allowed for that exact (cik, strategy_id)
        conn.execute("UPDATE analysis SET stage = 'done' WHERE id = ?", (aid,))
        conn.commit()

        # Wrong strategy still rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO watchlist_item (cik, ticker, strategy_id, status, added_at) "
                "VALUES ('0000222222', 'GOOD', 'MID_LARGE_COMPOUNDER', 'active', '2026-12-01')"
            )

        conn.execute(
            "INSERT INTO watchlist_item (cik, ticker, strategy_id, status, added_at) "
            "VALUES ('0000222222', 'GOOD', 'VALUE_INVESTING', 'active', '2026-12-01')"
        )
        conn.execute(
            "INSERT INTO technical_plan (cik, strategy_id, ticker, analysis_id, cutoff, plan_status) "
            "VALUES ('0000222222', 'VALUE_INVESTING', 'GOOD', ?, '2026-12-01', 'ENTER_INITIAL')",
            (aid,),
        )
        conn.commit()
    finally:
        conn.close()


def test_background_task_lock_prevents_concurrent_same_pair(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        state.ensure_company(conn, "0000123456", "ACME", "ACME Corp")
        conn.execute(
            "INSERT INTO background_task (id, action, scope_key, cik, strategy_id, ticker, label, status, started_at) "
            "VALUES ('t1', 'deep_single', 'pair:0000123456:VALUE_INVESTING', '0000123456', 'VALUE_INVESTING', 'ACME', 'DEEP ACME', 'running', '2026-12-06T10:00:00')"
        )
        conn.commit()

        # Second running task on the exact same scope_key is rejected by SQLite
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO background_task (id, action, scope_key, cik, strategy_id, ticker, label, status, started_at) "
                "VALUES ('t2', 'technical', 'pair:0000123456:VALUE_INVESTING', '0000123456', 'VALUE_INVESTING', 'ACME', 'Tech ACME', 'running', '2026-12-06T10:01:00')"
            )

        # Once finished, a new task on the same scope_key is accepted
        conn.execute("UPDATE background_task SET status = 'done', finished_at = '2026-12-06T10:05:00' WHERE id = 't1'")
        conn.execute(
            "INSERT INTO background_task (id, action, scope_key, cik, strategy_id, ticker, label, status, started_at) "
            "VALUES ('t2', 'technical', 'pair:0000123456:VALUE_INVESTING', '0000123456', 'VALUE_INVESTING', 'ACME', 'Tech ACME', 'running', '2026-12-06T10:06:00')"
        )
        conn.commit()
    finally:
        conn.close()


def test_unfinished_deep_never_advances_stage_and_version_bump_rule(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        assert state.version_outdated("4.2.0", "4.2.1") is False  # patch does not expire
        assert state.version_outdated("4.2.0", "4.3.0") is True   # minor expires
        assert state.version_outdated("3.9.9", "4.0.0") is True   # major expires

        run_id = _seed_fast_and_company(conn, cik="0000333333", ticker="STEP", cutoff="2026-12-01")
        st0 = state.sync_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06", commit=True)
        assert st0["stage"] == "fast_candidate"
        assert st0["is_investable"] == 0
        assert st0["needs_deep_review"] == 0

        # Start DEEP -> stage becomes deep_in_progress, NOT deep_done
        cur = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, inputs_key) "
            "VALUES ('0000333333', ?, 'VALUE_INVESTING', '2026-12-01', '2026-09-30', 'reading', 'llm', ?, 'k1')",
            (run_id, deep_config.load()["version"]),
        )
        aid = cur.lastrowid
        st1 = state.sync_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06", commit=True)
        assert st1["stage"] == "deep_in_progress"
        assert st1["current_analysis_id"] is None
        assert st1["in_progress_analysis_id"] == aid

        # Finish DEEP -> deep_done, can add to Watchlist or run Technical, NOT investable yet
        conn.execute("UPDATE analysis SET stage = 'done' WHERE id = ?", (aid,))
        conn.execute("INSERT INTO scenario VALUES (?,'base',0.5,'fixed',100,110,120,0.12)", (aid,))
        st2 = state.sync_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06", commit=True)
        assert st2["stage"] == "deep_done"
        assert st2["is_investable"] == 0
        assert st2["can_rerun_deep"] == 0  # cannot rerun freely!
        enriched2 = state.get_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06")
        assert enriched2["allowed_action"] == "run_technical"
        assert enriched2["can_add_watchlist"] is True

        # Add Technical -> technical_done & is_investable = 1
        conn.execute(
            "INSERT INTO technical_plan (cik, strategy_id, ticker, analysis_id, cutoff, config_version, plan_status) "
            "VALUES ('0000333333', 'VALUE_INVESTING', 'STEP', ?, '2026-12-05', ?, 'ENTER_INITIAL')",
            (aid, state.active_versions()["technical"]),
        )
        st3 = state.sync_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06", commit=True)
        assert st3["stage"] == "technical_done"
        assert st3["is_investable"] == 1
        enriched3 = state.get_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06")
        assert enriched3["allowed_action"] == "investable"

        # Starting a new unfinished DEEP does NOT downgrade technical_done
        conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, inputs_key) "
            "VALUES ('0000333333', ?, 'VALUE_INVESTING', '2026-12-06', '2026-09-30', 'collect', 'llm', '3.6.0', 'k2')",
            (run_id,),
        )
        st4 = state.sync_pair_state(conn, "0000333333", "VALUE_INVESTING", as_of="2026-12-06", commit=True)
        assert st4["stage"] == "technical_done"
        assert st4["current_analysis_id"] == aid
        assert st4["in_progress_analysis_id"] is not None
    finally:
        conn.close()


def test_retention_cleanup_preserves_tracked_and_llm_cache(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        # Tracked company (Watchlist) + untracked old candidate (> 45d) analysed twice: the superseded
        # analysis goes, the current one stays (its projections are the engine's track record).
        r_keep = _seed_fast_and_company(conn, cik="0000444444", ticker="KEEP", cutoff="2026-10-01")
        r_drop = _seed_fast_and_company(conn, cik="0000555555", ticker="DROP", cutoff="2026-10-01")
        a_keep = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key) "
            "VALUES ('0000444444', ?, 'VALUE_INVESTING', '2026-10-01', '2026-09-30', 'done', 'llm', 'k1')",
            (r_keep,),
        ).lastrowid
        a_drop = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key) "
            "VALUES ('0000555555', ?, 'VALUE_INVESTING', '2026-10-01', '2026-06-30', 'done', 'llm', 'k2')",
            (r_drop,),
        ).lastrowid
        a_current = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key) "
            "VALUES ('0000555555', ?, 'VALUE_INVESTING', '2026-10-01', '2026-09-30', 'done', 'llm', 'k3')",
            (r_drop,),
        ).lastrowid
        conn.execute(
            "INSERT INTO projection (analysis_id, scenario, year, period_end, growth, revenue) "
            "VALUES (?, 'base', 1, '2027-09-30', 0.1, 110.0)",
            (a_current,),
        )
        conn.execute(
            "INSERT INTO watchlist_item (cik, ticker, strategy_id, status, added_at) "
            "VALUES ('0000444444', 'KEEP', 'VALUE_INVESTING', 'active', '2026-10-02')"
        )
        conn.execute(
            "INSERT INTO llm_call (key, stage, backend, model, response) VALUES ('cache1', 'thesis', 'skill', 'm', '{}')"
        )
        conn.commit()

        res = state.cleanup_retention(conn, as_of="2026-12-06")
        assert a_drop in res["pruned_analyses"]
        assert a_keep not in res["pruned_analyses"] and a_current not in res["pruned_analyses"]
        assert conn.execute("SELECT 1 FROM analysis WHERE id = ?", (a_keep,)).fetchone() is not None
        assert conn.execute("SELECT 1 FROM analysis WHERE id = ?", (a_drop,)).fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM projection WHERE analysis_id = ?", (a_current,)).fetchone()[0] == 1
        assert conn.execute("SELECT 1 FROM llm_call WHERE key = 'cache1'").fetchone() is not None
        # A year later nothing else disappears: the current analysis still feeds /track-record.
        assert state.cleanup_retention(conn, as_of="2027-12-06")["pruned_analyses"] == []
        assert state.get_pair_state(conn, "0000555555", "VALUE_INVESTING", as_of="2027-12-06")["current_analysis_id"] == a_current
    finally:
        conn.close()


def test_retention_keeps_fast_cuts_holding_registry_selections(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        old = _seed_fast_and_company(conn, cik="0000666666", ticker="SEL", cutoff="2026-09-01")
        conn.execute("UPDATE fast_run SET is_latest = 0 WHERE id = ?", (old,))
        conn.execute(
            "INSERT INTO deep_selection (fast_run_id, cik, rank, quality, valuation, combined, reason) "
            "VALUES (?, '0000666666', 1, 85, 90, 88, 'auto')",
            (old,),
        )
        _seed_fast_and_company(conn, cik="0000777777", ticker="NEW", cutoff="2026-12-01")
        conn.commit()

        res = state.cleanup_retention(conn, as_of="2027-03-01")
        assert res["pruned_fast_company_results"] == 1          # the old untracked result row goes
        assert old not in res["pruned_fast_runs"]               # the cut and its selection stay
        assert conn.execute("SELECT COUNT(*) FROM deep_selection WHERE fast_run_id = ?", (old,)).fetchone()[0] == 1
    finally:
        conn.close()


def test_expired_deep_is_detected_at_read_time_without_a_resync(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        run_id = _seed_fast_and_company(conn, cik="0000888888", ticker="AGE", cutoff="2026-12-01")
        aid = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, inputs_key) "
            "VALUES ('0000888888', ?, 'VALUE_INVESTING', '2026-12-01', '2026-09-30', 'done', 'llm', ?, 'k1')",
            (run_id, state.active_versions()["deep"]),
        ).lastrowid
        conn.execute("INSERT INTO scenario VALUES (?,'base',0.5,'fixed',100,110,120,0.12)", (aid,))
        state.sync_pair_state(conn, "0000888888", "VALUE_INVESTING", as_of="2026-12-06", commit=True)
        max_days = state.freshness_config()["candidate_max_days"]

        fresh = state.get_pair_state(conn, "0000888888", "VALUE_INVESTING", as_of="2026-12-06")
        assert fresh["allowed_action"] == "run_technical" and fresh["needs_deep_review"] == 0

        # Same stored row, read once the candidate's DEEP has expired (no update has run since).
        later = (date(2026, 12, 1) + timedelta(days=max_days + 1)).isoformat()
        stale_read = state.get_pair_state(conn, "0000888888", "VALUE_INVESTING", as_of=later)
        assert stale_read["freshness"]["deep_expired"] is True
        assert stale_read["allowed_action"] == "review_deep"
        assert stale_read["needs_deep_review"] == 1 and stale_read["review_kind"] == "deep_required"
        assert [t["kind"] for t in state.recommended_tasks(conn, as_of=later) if t.get("ticker") == "AGE"] == ["review_deep"]

        # And it matches what a full resync on that date says.
        state.sync_pair_state(conn, "0000888888", "VALUE_INVESTING", as_of=later, commit=True)
        resynced = state.get_pair_state(conn, "0000888888", "VALUE_INVESTING", as_of=later)
        assert (resynced["allowed_action"], resynced["needs_deep_review"]) == ("review_deep", 1)
    finally:
        conn.close()


def test_failed_migration_rolls_back_and_keeps_a_pre_migration_copy(tmp_path, monkeypatch):
    from src import db as dbmod

    path = tmp_path / "federales.db"
    connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000001', 'OLD', 'Old', '', '')")
    raw.execute(f"PRAGMA user_version = {len(dbmod.MIGRATIONS) - 1}")
    raw.commit()
    broken = list(dbmod.MIGRATIONS[:-1]) + ["CREATE TABLE probe_ok (x); CREATE TABLE company (x);"]
    monkeypatch.setattr(dbmod, "MIGRATIONS", broken)
    with pytest.raises(dbmod.SchemaError, match=f"Migration {len(broken)} failed"):
        dbmod.migrate(raw)
    assert raw.in_transaction is False
    assert raw.execute("PRAGMA user_version").fetchone()[0] == len(broken) - 1
    assert raw.execute("SELECT 1 FROM sqlite_master WHERE name = 'probe_ok'").fetchone() is None
    raw.close()

    copy = tmp_path / f"federales.pre_migration_v{len(broken) - 1}.bak"
    bak = sqlite3.connect(copy)
    assert bak.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert bak.execute("SELECT ticker FROM company").fetchone()[0] == "OLD"
    bak.close()

    # connect() reports the same error and leaves no connection holding the file.
    dbmod.reset_migration_cache()
    with pytest.raises(dbmod.SchemaError):
        connect(path)
    path.rename(tmp_path / "moved.db")          # Windows refuses this while a handle stays open


def test_database_from_a_newer_version_is_refused(tmp_path):
    from src import db as dbmod

    path = tmp_path / "federales.db"
    connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {len(dbmod.MIGRATIONS) + 1}")
    raw.commit()
    raw.close()
    dbmod.reset_migration_cache()
    with pytest.raises(dbmod.SchemaError, match="newer"):
        connect(path)


def test_migration_from_an_old_schema_keeps_user_rows(tmp_path):
    """A schema-10 database (before constraints, state table and i18n codes) reaches the current one."""
    from src import db as dbmod

    path = tmp_path / "federales.db"
    raw = sqlite3.connect(path)
    for n, script in enumerate(dbmod.MIGRATIONS[:10], start=1):
        raw.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    raw.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000000002', 'ACME', 'Acme', '', '')")
    raw.execute("INSERT INTO fast_run (id, run_dir, strategy_id, data_cutoff) VALUES (1, 'runs/x', 'value', '2026-11-01')")
    raw.execute("INSERT INTO analysis (id, cik, fast_run_id, cutoff, stage) VALUES (1, '0000000002', 1, '2026-11-01', 'done')")
    raw.execute("INSERT INTO review (analysis_id, cik, cutoff, thesis_state) VALUES (1, '0000000002', '2026-12-01', 'intacta')")
    raw.execute(
        "INSERT INTO portfolio_position (cik, ticker, strategy_id, status, opened_at) "
        "VALUES ('0000000002', 'ACME', 'value', 'open', '2026-11-02')"
    )
    raw.execute("INSERT INTO llm_call (key, stage, response) VALUES ('k', 'thesis', '{}')")
    raw.commit()
    raw.close()

    dbmod.reset_migration_cache()
    conn = connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(dbmod.MIGRATIONS)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT strategy_id FROM fast_run").fetchone()[0] == "VALUE_INVESTING"
        assert conn.execute("SELECT strategy_id, stage FROM analysis").fetchone()[:] == ("VALUE_INVESTING", "done")
        assert conn.execute("SELECT thesis_state FROM review").fetchone()[0] == "intact"
        assert conn.execute("SELECT strategy_id, status FROM portfolio_position").fetchone()[:] == ("VALUE_INVESTING", "open")
        assert conn.execute("SELECT COUNT(*) FROM llm_call").fetchone()[0] == 1
        assert state.sync_all_states(conn) == 1
        assert conn.execute("SELECT stage FROM company_strategy_state").fetchone()[0] == "portfolio"
    finally:
        conn.close()
    assert (tmp_path / "federales.pre_migration_v10.bak").is_file()
    dbmod.reset_migration_cache()
    connect(path).close()                       # a second opening applies nothing more


def test_point_11_no_recommends_deep_without_deep_analysis(tmp_path):
    """A tracked company (e.g. external portfolio position) with zero DEEP analyses must never get recommends_deep=1."""
    from src.monitoring import triggers

    conn = connect(tmp_path / "t.db")
    try:
        state.ensure_company(conn, "0001326801", "META", "Meta Platforms", is_external=True)
        conn.execute(
            "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) "
            "VALUES ('0001326801', 'META', 'Meta Platforms', 'EXTERNAL', 'open', '2026-12-01')"
        )
        conn.commit()
        res = triggers.evaluate_triggers(conn, cutoff="2026-12-06", market_data={}, online=False)
        assert res["review_run_id"] is not None
        rows = conn.execute(
            "SELECT recommends_deep FROM monitoring_event WHERE cik = '0001326801'"
        ).fetchall()
        assert all(int(r["recommends_deep"]) == 0 for r in rows)
    finally:
        conn.close()


def test_point_36_no_average_down_or_pyramiding_above_max_price():
    """Above max acceptable price with NO_VALID_ENTRY, both allow_average_down and allow_pyramiding must be False."""
    from src.technical.planner import build_position_plan

    profile = {
        "ticker": "META",
        "as_of": "2026-12-06",
        "analysis_date": "2026-12-06",
        "current_price": {"close": 750.0, "date": "2026-12-06"},
        "regime": {"value": "UPTREND", "slope_sma200": 0.05},
        "extension": {"extension_status": "OVEREXTENDED", "dist_sma50_pct": 0.15, "dist_sma200_pct": 0.25},
        "volatility": {"atr14": 15.0, "atr14_pct": 0.02, "regime": "normal"},
        "nearest_support_zones": [{"lower_bound": 620.0, "upper_bound": 640.0, "center": 630.0, "strength": 2}],
        "zones_containing_price": [],
        "nearest_resistance_zones": [{"lower_bound": 780.0, "upper_bound": 800.0, "center": 790.0, "strength": 2}],
        "breakout_level": {"level": 780.0},
        "relative_strength": {"vs_spy_3m": 0.05},
        "market_sensitivity": {"beta_2y_weekly": 1.2},
        "technical_reliability": "high",
    }
    deep_ctx = {
        "analysis_id": 1,
        "analysis_date": "2026-12-01",
        "analysis_mode": "llm",
        "cik": "0001326801",
        "ticker": "META",
        "company_name": "Meta Platforms",
        "strategy_id": "MID_LARGE_COMPOUNDER",
        "deep_cutoff": "2026-12-01",
        "valuation": {
            "maximum_acceptable_price": 599.29,
            "attractive_price_range": {"low": 465.0, "high": 540.0},
            "current_fair_value_range": {"low": 500.0, "high": 650.0},
            "weighted_value": 580.0,
            "weighted_return": 0.12,
        },
        "review": {
            "thesis_state": "reforzada",
            "alert_level": 0,
            "alert_cause": "",
            "pending_deep_review": False,
            "pending_review_triggers": [],
        },
    }
    plan = build_position_plan(deep_ctx, profile, macro_contract={"alert_level": 0, "stressed_tranches": False})
    assert plan["plan_status"] == "NO_VALID_ENTRY"
    assert plan["allow_average_down"] is False
    assert plan["allow_pyramiding"] is False


def test_point_51_automatic_technical_entry_level_detection(tmp_path):
    """Price-only update detects automatically when price enters a proposed technical entry level."""
    import json
    from src.monitoring.triggers import _check_technical_entry_levels

    conn = connect(tmp_path / "t.db")
    try:
        run_id = _seed_fast_and_company(conn, cik="0000910521", ticker="DECK", cutoff="2026-12-01")
        aid = conn.execute(
            "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key, price) "
            "VALUES ('0000910521', ?, 'VALUE_INVESTING', '2026-12-01', '2026-09-30', 'done', 'llm', 'k1', 110.0)",
            (run_id,),
        ).lastrowid
        plan_json = json.dumps({
            "plan_status": "WAIT_FOR_PULLBACK",
            "price_valuation_alignment": {
                "maximum_acceptable_price": 120.0,
                "attractive_range": {"low": 90.0, "high": 100.0},
            },
            "tranches": [
                {"id": "Tramo 1", "status": "PENDING", "pct": 0.4, "zone": {"lower_bound": 96.0, "upper_bound": 102.0}},
            ],
        })
        conn.execute(
            "INSERT INTO technical_plan (cik, strategy_id, ticker, analysis_id, cutoff, plan_status, max_acceptable_price, plan_json) "
            "VALUES ('0000910521', 'VALUE_INVESTING', 'DECK', ?, '2026-12-01', 'WAIT_FOR_PULLBACK', 120.0, ?)",
            (aid, plan_json),
        )
        conn.commit()

        # Price above zone -> no events
        assert _check_technical_entry_levels(conn, "0000910521", "DECK", "VALUE_INVESTING", aid, 115.0, "2026-12-06") == []
        # Price enters tranche 1 zone (96-102) -> detected automatically!
        hits_t = _check_technical_entry_levels(conn, "0000910521", "DECK", "VALUE_INVESTING", aid, 99.0, "2026-12-06")
        assert len(hits_t) == 1
        assert hits_t[0]["event_type"] == "technical_entry_level_hit"
        assert "Tramo 1" in hits_t[0]["detail"]
        # Price enters attractive range (90-100) outside tranche 1 -> also detected!
        hits_a = _check_technical_entry_levels(conn, "0000910521", "DECK", "VALUE_INVESTING", aid, 92.0, "2026-12-06")
        assert len(hits_a) == 1
        assert "rango atractivo" in hits_a[0]["detail"]
    finally:
        conn.close()


def test_point_23_strategy_weights_user_setting_and_macro_override(tmp_path, monkeypatch):
    from src import user_settings
    from src.macro import config as macro_cfg
    from src.screening.config.settings import settings

    db_file = tmp_path / "federales.db"
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(user_settings, "db_path", lambda: db_file)
    conn = connect(db_file)
    try:
        # Invalid sum rejected
        with pytest.raises(ValueError):
            user_settings.validate("allocation.base_weights", "50 / 50 / 10")

        # Valid split persists to SQLite and overrides macro.config.load()
        parsed = user_settings.validate("allocation.base_weights", "50 / 30 / 20")
        user_settings.save(conn, {"allocation.base_weights": parsed})
        loaded = macro_cfg.load()
        assert loaded["allocation"]["base_weights"]["VALUE_INVESTING"] == pytest.approx(0.50)
        assert loaded["allocation"]["base_weights"]["MID_LARGE_COMPOUNDER"] == pytest.approx(0.30)
        assert loaded["allocation"]["base_weights"]["SMALL_CAP_ASYMMETRY"] == pytest.approx(0.20)
    finally:
        conn.close()
        user_settings.clear_caches()


def test_point_6_small_cap_alias_and_point_54_reconcile_guard():
    from src.deep import reconcile as REC
    from src.strategy import load

    s1 = load("small")
    s2 = load("small_cap")
    s3 = load("small-cap")
    assert s1["strategy_id"] == s2["strategy_id"] == s3["strategy_id"] == "SMALL_CAP_ASYMMETRY"

    assert REC.needs_llm_reconciliation({"material_changes": []}) is False
    assert REC.needs_llm_reconciliation({"material_changes": ["Valor ponderado: +18%"]}) is True


def test_group_2_job_manager_conflict_lock_and_cancel(tmp_path, monkeypatch):
    import sys
    from src.screening.config.settings import settings
    from src.ui.jobs import JobManager, TaskConflictError

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    connect(tmp_path / "federales.db").close()

    # Launch a short sleep subprocess under a real scope_key, verify duplicate raises TaskConflictError, then cancel
    jm = JobManager()
    orig_popen = __import__("subprocess").Popen

    def _sleep_popen(cmd, **kw):
        return orig_popen([sys.executable, "-c", "import time; time.sleep(15)"], **kw)

    monkeypatch.setattr("src.ui.jobs.subprocess.Popen", _sleep_popen)
    job = jm.start(
        action="technical",
        label="Técnico (ACME)",
        cli_args=["technical", "--ticker", "ACME"],
        scope_key="pair:0000123456:VALUE_INVESTING",
        ticker="ACME",
    )
    try:
        assert "pair:0000123456:VALUE_INVESTING" in jm.active_scopes()
        with pytest.raises(TaskConflictError):
            jm.start(
                action="deep_single",
                label="DEEP (ACME)",
                cli_args=["deep"],
                scope_key="pair:0000123456:VALUE_INVESTING",
                ticker="ACME",
            )
    finally:
        assert jm.cancel(job.id) is True

    after = jm.get_job(job.id)
    assert after is not None and after["status"] == "cancelled"
    assert "pair:0000123456:VALUE_INVESTING" not in jm.active_scopes()


def test_paths_are_stored_relative_to_data_and_survive_a_folder_move(tmp_path, monkeypatch):
    """Absolute paths written before SCHEMA_15 (old project folder) become relative to data/, and a
    document text is read again after the project moves to another folder."""
    from src import db
    from src.deep import collect
    from src.screening.config.settings import settings

    path = tmp_path / "t.db"
    old = sqlite3.connect(path)
    for n, script in enumerate(db.MIGRATIONS[:14], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    old.execute("INSERT INTO fast_run (run_dir, strategy_id) VALUES (?, 'VALUE_INVESTING')",
                (r"C:\old\federales\data\runs\2026-12-07_value-investing",))
    old.execute("INSERT INTO fast_run (run_dir, strategy_id) VALUES (?, 'VALUE_INVESTING')", (r"C:\tmp\scratch_run",))
    old.execute("INSERT INTO document (id, cik, text_path) VALUES ('acc:1', '1', ?)",
                (r"C:\old\federales\data\cache\deep\text\acc_1.txt",))
    old.commit()
    old.close()

    new_data = tmp_path / "honey_money" / "data"
    (new_data / "cache" / "deep" / "text").mkdir(parents=True)
    (new_data / "cache" / "deep" / "text" / "acc_1.txt").write_text("texto del 10-K", encoding="utf-8")
    monkeypatch.setattr(settings, "DATA_DIR", new_data)

    conn = connect(path)
    try:
        runs = [r["run_dir"] for r in conn.execute("SELECT run_dir FROM fast_run ORDER BY id")]
        assert runs == ["runs/2026-12-07_value-investing", r"C:\tmp\scratch_run"]
        assert conn.execute("SELECT text_path FROM document").fetchone()[0] == "cache/deep/text/acc_1.txt"
        assert collect.text_of(conn, "acc:1") == "texto del 10-K"
        assert db.stored_path(new_data / "runs" / "2026-12-07_value-investing") == runs[0]
        assert db.resolve_path(runs[0]) == new_data / "runs" / "2026-12-07_value-investing"
        assert db.stored_path(tmp_path / "outside") == str((tmp_path / "outside").resolve())
    finally:
        conn.close()


def test_a_new_rule_never_inherits_the_checks_of_a_deleted_one(tmp_path):
    conn = connect(tmp_path / "t.db")
    try:
        rid = conn.execute("INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods) "
                           "VALUES (1, '1', 'invalidation', 'gross_margin', '<', 0.3, 2)").lastrowid
        conn.execute("INSERT INTO rule_check (rule_id, checked_at, cutoff, status, last_values) "
                     "VALUES (?, '2026-12-01T00:00:00', '2026-12-01', 'TRIGGERED', '[]')", (rid,))
        conn.execute("DELETE FROM rule WHERE analysis_id = 1")        # what redoing the rules of an analysis does
        new_id = conn.execute("INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods) "
                              "VALUES (1, '1', 'invalidation', 'revenue_yoy', '<', 0.0, 2)").lastrowid
        assert new_id == rid                                         # SQLite reuses the id of the deleted row
        assert conn.execute("SELECT COUNT(*) FROM rule_check WHERE rule_id = ?", (new_id,)).fetchone()[0] == 0
    finally:
        conn.close()


def test_first_exclusions_are_searchable_but_never_become_candidates(tmp_path):
    import json
    from src import db, state

    run = tmp_path / "2026-12-18_small"
    run.mkdir()
    (run / "company_scores.json").write_text(json.dumps({
        "strategy_id": "SMALL_CAP_ASYMMETRY", "data_cutoff": "2026-12-18", "companies": [],
    }))
    (run / "filter.json").write_text(json.dumps({"companies": [
        {"ticker": "TEST", "cik": "1", "passed": False, "failure_type": "ECONOMIC",
         "reasons": ["spike", "dilution"], "inflection": True},
    ]}))
    conn = db.connect(tmp_path / "sample.db")
    rid = state.import_fast_run_to_db(conn, run)
    saved = conn.execute("SELECT exclusions_json FROM fast_run WHERE id=?", (rid,)).fetchone()
    assert json.loads(saved[0]) == [["TEST", "0000000001", "ECONOMIC", "spike", True]]
    assert conn.execute("SELECT COUNT(*) FROM fast_company_result").fetchone()[0] == 0
    conn.close()
