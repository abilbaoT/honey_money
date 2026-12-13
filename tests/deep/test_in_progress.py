"""Analyses in progress, for the «Continuar DEEP» button."""
from src import db
from src.deep.run import in_progress


def _run(conn, run_dir, sid):
    db.upsert(conn, "fast_run", {"run_dir": run_dir, "strategy_id": sid, "strategy_version": "1", "data_cutoff": "2026-11-22",
                                 "code_commit": "x", "companyfacts_modified": "", "imported_at": "n"}, ["run_dir"])
    return conn.execute("SELECT id FROM fast_run WHERE run_dir=?", (run_dir,)).fetchone()["id"]


def _analysis(conn, cik, rid, stage, key):
    conn.execute("INSERT OR IGNORE INTO company (cik, ticker, name) VALUES (?, ?, ?)", (cik, cik, cik))
    conn.execute("INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, deep_config_version, inputs_key, code_commit, "
                 "created_at, updated_at) VALUES (?, ?, 'VALUE_INVESTING', '2026-11-22', ?, '3', ?, 'x', 'n', 'n')", (cik, rid, stage, key))


def test_in_progress_skips_obsolete_and_control_runs(tmp_path):
    conn = db.connect(tmp_path / "f.db")
    value = _run(conn, "runs/2026-11-22_value-investing", "VALUE_INVESTING")
    control = _run(conn, "runs/control_2022-11-30_mid-large", "MID_LARGE_COMPOUNDER")
    _analysis(conn, "A", value, "thesis", "k1")       # waiting for the LLM
    _analysis(conn, "B", value, "reading", "k2")      # obsolete: a later analysis of B finished
    _analysis(conn, "B", value, "done", "k3")
    _analysis(conn, "C", control, "collect", "k4")    # study control run
    assert [a["cik"] for a in in_progress(conn)] == ["A"]
    conn.close()


def test_failed_analysis_is_flagged_and_skipped_as_running(tmp_path):
    from src.deep.run import record_failure

    conn = db.connect(tmp_path / "f.db")
    value = _run(conn, "runs/2026-11-22_value-investing", "VALUE_INVESTING")
    _analysis(conn, "A", value, "growth_bottom_up", "k1")
    _analysis(conn, "B", value, "thesis", "k2")
    aid = conn.execute("SELECT id FROM analysis WHERE cik='A'").fetchone()["id"]
    record_failure(conn, aid, "growth_bottom_up", "la estimación abajo arriba no pasa el validador", ["evidence: falta evidencia citada"])
    rows = {a["cik"]: a for a in in_progress(conn)}
    assert rows["A"]["failure"]["stage"] == "growth_bottom_up"
    assert rows["A"]["running"] is False
    assert rows["B"]["failure"] is None and rows["B"]["running"] is False   # paused, no task is running it
    conn.execute("INSERT INTO background_task (id, action, scope_key, cik, strategy_id, label, status, started_at) "
                 "VALUES ('t1', 'deep_single', 'pair:B:VALUE_INVESTING', 'B', 'VALUE_INVESTING', 'DEEP (B)', 'running', 'n')")
    assert {a["cik"]: a for a in in_progress(conn)}["B"]["running"] is True
    conn.close()


def test_cancel_deletes_unfinished_rows_and_their_own_llm_answers(tmp_path, monkeypatch):
    from src.deep import llm
    from src.deep.run import discard_unfinished

    q = tmp_path / "queue"
    q.mkdir()
    monkeypatch.setattr(llm, "queue_dir", lambda: q)
    conn = db.connect(tmp_path / "f.db")
    value = _run(conn, "runs/2026-11-22_value-investing", "VALUE_INVESTING")
    _analysis(conn, "A", value, "thesis", "k1")
    _analysis(conn, "A", value, "done", "k0")
    aid = conn.execute("SELECT id FROM analysis WHERE cik='A' AND stage='thesis'").fetchone()["id"]
    conn.execute("INSERT INTO rule (analysis_id, cik, kind, metric, description) VALUES (?, 'A', 'invalidation', 'm', 'd')", (aid,))
    for key, stage in (("x1", "thesis:A"), ("x2", "thesis:A:retry1"), ("x3", "reading:doc1:0"), ("x4", "thesis:B")):
        conn.execute("INSERT INTO llm_call (key, stage, created_at, response) VALUES (?, ?, 'n', '{}')", (key, stage))
    (q / "r1.request.json").write_text('{"stage": "antithesis:A"}', encoding="utf-8")
    (q / "r2.request.json").write_text('{"stage": "reading:doc1:1"}', encoding="utf-8")
    conn.commit()

    assert discard_unfinished(conn, "A", "VALUE_INVESTING") == [aid]
    assert [r["stage"] for r in conn.execute("SELECT stage FROM analysis WHERE cik='A'")] == ["done"]
    assert conn.execute("SELECT COUNT(*) FROM rule WHERE analysis_id=?", (aid,)).fetchone()[0] == 0
    assert sorted(r["key"] for r in conn.execute("SELECT key FROM llm_call")) == ["x3", "x4"]
    assert sorted(p.name for p in q.iterdir()) == ["r2.request.json"]
    conn.close()


def test_relaunch_requests_a_fresh_answer_after_validation_fails(tmp_path, monkeypatch):
    from src.deep import argue, llm

    monkeypatch.setattr(llm, "queue_dir", lambda: tmp_path / "queue")
    stage = "antithesis:EXAMPLE"
    prompt = "Explica la antítesis."
    check = lambda answer: [] if answer.get("valid") else ["Falta la evidencia"]
    with db.connect(tmp_path / "f.db") as conn:
        for _ in range(2):
            key, answer, errors = argue.ask_valid(conn, stage, prompt, check)
            assert answer is None and not errors
            (llm.queue_dir() / f"{key}.response.json").write_text("{}", encoding="utf-8")
        retry_key, _, errors = argue.ask_valid(conn, stage, prompt, check)
        assert errors == ["Falta la evidencia"]

        key, answer, errors = argue.ask_valid(conn, stage, prompt, check)
        assert key == retry_key and answer is None and not errors
        assert (llm.queue_dir() / f"{key}.request.json").is_file()
        (llm.queue_dir() / f"{key}.response.json").write_text('{"valid": true}', encoding="utf-8")
        _, answer, errors = argue.ask_valid(conn, stage, prompt, check)
        assert answer == {"valid": True} and not errors
