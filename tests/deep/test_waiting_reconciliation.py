"""A reconciliation left waiting for the assistant is asked again by the next DEEP pass, for current analyses only."""
from src import db
from src.deep import llm, reconcile as REC, run as deep_run


def _analysis(conn, tmp_path, run, facts):
    db.upsert(conn, "fast_run", {"run_dir": str(tmp_path / run), "strategy_id": "VALUE_INVESTING",
                                 "strategy_version": "1", "data_cutoff": "2026-12-01", "code_commit": "x",
                                 "companyfacts_modified": "", "imported_at": "2026-12-01"}, ["run_dir"])
    rid = conn.execute("SELECT max(id) FROM fast_run").fetchone()[0]
    conn.execute("INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
                 "deep_config_version, inputs_key, code_commit, created_at, updated_at) VALUES "
                 "('0000000001', ?, 'VALUE_INVESTING', '2026-12-01', ?, 'done', 'llm', '3', ?, 'x', 'n', 'n')",
                 (rid, facts, run))
    return conn.execute("SELECT max(id) FROM analysis").fetchone()[0]


def test_waiting_reconciliation_of_the_current_analysis_is_asked_again(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "f.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000001', 'T1', 'Test 1')")
    a1 = _analysis(conn, tmp_path, "r1", "2026-03-31")
    a2 = _analysis(conn, tmp_path, "r2", "2026-06-30")
    a3 = _analysis(conn, tmp_path, "r3", "2026-09-30")
    for prev, new in ((a1, a2), (a2, a3)):
        conn.execute("INSERT INTO analysis_reconciliation (cik, strategy_id, prev_analysis_id, new_analysis_id, cutoff, "
                     "diff_json, status, created_at, updated_at) VALUES ('0000000001', 'VALUE_INVESTING', ?, ?, "
                     "'2026-12-01', '{}', 'waiting', 'n', 'n')", (prev, new))
    conn.commit()
    asked = []
    monkeypatch.setattr(llm, "backend", lambda conn=None: "skill")
    monkeypatch.setattr(REC, "reconcile", lambda c, new, prev_analysis_id=None, run_llm=True: asked.append((prev_analysis_id, new)))
    assert deep_run._finish_waiting_reconciliations(conn) == 1
    assert asked == [(a2, a3)]          # a2 is no longer current: its old reconciliation is left alone

    monkeypatch.setattr(llm, "backend", lambda conn=None: "none")
    assert deep_run._finish_waiting_reconciliations(conn) == 0
    conn.close()
