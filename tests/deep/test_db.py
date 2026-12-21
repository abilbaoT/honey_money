"""Schema migrations: a new database and one created before migrations reach the same schema, and no
data is lost on the way."""
import sqlite3

from src import db


def _tables(conn):
    return {r[0]: r[1] for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")}


def test_new_and_old_databases_reach_the_same_schema(tmp_path):
    new = db.connect(tmp_path / "new.db")
    assert new.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)

    old = sqlite3.connect(tmp_path / "old.db")            # the schema of the first DEEP version, without a version
    old.executescript(db.SCHEMA)
    old.execute("INSERT INTO analysis (id, cik, fast_run_id, cutoff, stage) VALUES (1, '0000000001', 1, '2026-11-22', 'done')")
    old.execute("INSERT INTO invalidation (id, analysis_id, cik, metric, operator, threshold, periods, description, created_at, "
                "status, last_checked, last_values) VALUES (7, 1, '0000000001', 'revenue_yoy', '<', 0.03, 2, 'd', '2026-11-22', "
                "'OK', '2026-11-23T10:00:00', '[]')")
    old.execute("INSERT INTO llm_call (key, stage, response) VALUES ('k', 'reading:x', '{}')")
    old.commit()
    old.close()
    migrated = db.connect(tmp_path / "old.db")
    assert migrated.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert set(_tables(migrated)) == set(_tables(new))
    rule = migrated.execute("SELECT * FROM rule").fetchone()
    assert (rule["id"], rule["kind"], rule["metric"]) == (7, "invalidation", "revenue_yoy")
    assert migrated.execute("SELECT status FROM rule_check WHERE rule_id=7").fetchone()[0] == "OK"
    assert migrated.execute("SELECT COUNT(*) FROM llm_call").fetchone()[0] == 1
    assert migrated.execute("SELECT stage FROM analysis WHERE id=1").fetchone()[0] == "done"
    db.connect(tmp_path / "old.db")                       # connecting again applies nothing
    assert migrated.execute("SELECT COUNT(*) FROM rule").fetchone()[0] == 1


def test_two_analyses_of_the_same_company_and_run_with_different_inputs(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('1', 'T1', 'Test 1')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, data_cutoff) VALUES (1, 'r1', 'VALUE_INVESTING', '2026-11-22')")
    for key in ("aaa", "bbb"):
        conn.execute("INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, inputs_key) VALUES ('1', 1, 'VALUE_INVESTING', '2026-11-22', 'done', ?)", (key,))
    assert conn.execute("SELECT COUNT(*) FROM analysis").fetchone()[0] == 2


def test_multistrategy_pair_preserved_in_technical_plan_and_queries(tmp_path):
    from src.deep.current import current_analyses
    from src.technical import bridge

    conn = db.connect(tmp_path / "multi.db")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521','DECK','Deckers','3140','Apparel')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1,'r1','MID_LARGE_COMPOUNDER','3.2.0','2026-11-22')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (2,'r2','VALUE_INVESTING','2.2.0','2026-11-22')")
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, price) VALUES (1,'0000910521',1,'MID_LARGE_COMPOUNDER','2026-11-22','done',77.94)")
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, stage, price) VALUES (2,'0000910521',2,'VALUE_INVESTING','2026-11-22','done',77.94)")
    db.upsert(conn, "technical_plan", {"cik": "0000910521", "strategy_id": "MID_LARGE_COMPOUNDER", "ticker": "DECK", "analysis_id": 1, "cutoff": "2026-11-28", "plan_status": "ENTER_INITIAL"}, ["cik", "strategy_id", "cutoff"])
    db.upsert(conn, "technical_plan", {"cik": "0000910521", "strategy_id": "VALUE_INVESTING", "ticker": "DECK", "analysis_id": 2, "cutoff": "2026-11-28", "plan_status": "WAIT_FOR_PULLBACK"}, ["cik", "strategy_id", "cutoff"])
    conn.commit()

    assert conn.execute("SELECT COUNT(*) FROM technical_plan").fetchone()[0] == 2
    curr = current_analyses(conn)
    assert {(r["cik"], r["strategy_id"]) for r in curr} == {
        ("0000910521", "MID_LARGE_COMPOUNDER"),
        ("0000910521", "VALUE_INVESTING"),
    }
    tgts = bridge.list_deep_targets(conn, "2026-11-28")
    assert len(tgts) == 2
    tgts_val = bridge.list_deep_targets(conn, "2026-11-28", strategy="value-investing")
    assert len(tgts_val) == 1 and tgts_val[0]["strategy_id"] == "VALUE_INVESTING"


def test_deep_gate_manual_10k_and_portfolio_watchlist_exception(tmp_path, monkeypatch):
    from types import MappingProxyType, SimpleNamespace
    from src.deep import run as deep_run
    from src.deep.fast_reader import FastCompanyResult

    conn = db.connect(tmp_path / "gate.db")
    fast = SimpleNamespace(run_dir=tmp_path / "r", strategy_id="VALUE_INVESTING", data_cutoff="2026-11-22")

    def _comp(cik, ticker, gate, combined, ten_k=None):
        return FastCompanyResult(
            cik=cik, ticker=ticker, name=ticker, quality=85.0, quality_before_penalties=85.0,
            pillars=MappingProxyType({}), penalties=(), valuation=85.0, combined=combined, rank=3,
            deep_selected=(gate == "auto"), gate=gate, selection_reason="test",
            classification=MappingProxyType({}), record=MappingProxyType({"ten_k_check": ten_k} if ten_k else {}),
        )

    # 1. Manual 80-90 blocked if on-the-fly 10-K fails
    monkeypatch.setattr("src.pipeline.contrast_company", lambda cik, tk, cut, fetch=True: {"status": "BLOCKED", "blocking": ["revenue"]})
    ok, src, reason = deep_run._resolve_company_for_deep(conn, fast, _comp("0000000001", "MAN1", "manual", 86.0), online=False)
    assert not ok and "10-K" in reason and "revenue" in reason

    # 2. Manual 80-90 allowed if on-the-fly 10-K matches
    monkeypatch.setattr("src.pipeline.contrast_company", lambda cik, tk, cut, fetch=True: {"status": "MATCH", "blocking": []})
    ok, src, reason = deep_run._resolve_company_for_deep(conn, fast, _comp("0000000002", "MAN2", "manual", 86.0), online=False)
    assert ok and src == "manual" and reason is None
    assert conn.execute("SELECT COUNT(*) FROM deep_manual_request WHERE ticker='MAN2'").fetchone()[0] == 1

    # 3. Blocked (< 80) stays blocked for new DEEP
    low = _comp("0000000003", "LOW1", "blocked", 72.0)
    ok, src, reason = deep_run._resolve_company_for_deep(conn, fast, low, online=False)
    assert not ok and src == "blocked"

    # 4. Same < 80 company is NEVER blocked once it is in Watchlist or open in Portfolio (with prior DEEP)
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000003', 'LOW1', 'Low Corp')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, data_cutoff) VALUES (99, 'r_prev', 'VALUE_INVESTING', '2026-06-01')")
    conn.execute("INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, inputs_key) VALUES ('0000000003', 99, 'VALUE_INVESTING', '2026-06-01', 'done', 'kprev')")
    conn.execute(
        "INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) VALUES (?,?,?,?,?,?)",
        ("0000000003", "LOW1", "Low Corp", "VALUE_INVESTING", "active", "2026-11-22"),
    )
    conn.commit()
    ok, src, reason = deep_run._resolve_company_for_deep(conn, fast, low, online=False)
    assert ok and src == "review" and reason is None
