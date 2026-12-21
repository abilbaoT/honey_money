"""A FAST run as SQLite, the pair state and the web keep it: same gate, same numbers, same funnel, and a
company that is not in the latest cut of its strategy is not a candidate any more."""
import json
from pathlib import Path

from src import state
from src.db import connect


def _company(cik, ticker, gate, combined, quality=80.0, rank=1, raw=82.0, reason=""):
    return {"cik": cik, "ticker": ticker, "name": f"{ticker} Corp", "sic": "3571",
            "classification": {"industry": "BusEq", "business_model": "ASSET_LIGHT"},
            "quality": {"score": quality, "quality_before_penalties": raw, "penalty_factor": round(quality / raw, 4),
                        "covered": True, "pillars": {"capital": {"score": 70.0}}, "penalties": []},
            "valuation": {"score": 60.0, "profitable_score": 55.0},
            "selection": {"combined": combined, "rank": rank if gate != "blocked" else None, "selected": gate == "auto",
                          "gate": gate, "reason": reason}}


def _write_run(root: Path, cutoff: str, companies, filter_rows=(), selection=None, counts=None, funnel=None):
    run = root / "runs" / f"{cutoff}_mid-large"
    run.mkdir(parents=True)
    scores = {"data_cutoff": cutoff, "strategy_id": "MID_LARGE_COMPOUNDER", "strategy_version": "4.2.2",
              "universe_size": 500, "survivors": len(companies), "distress_blocked": [], "companies": companies}
    if selection:
        scores["selection_config"] = selection
    (run / "company_scores.json").write_text(json.dumps(scores), encoding="utf-8")
    rows = [{"cik": c["cik"], "ticker": c["ticker"], "name": c["name"], "passed": True, "failure_type": "", "reasons": []}
            for c in companies] + list(filter_rows)
    flt = {"data_cutoff": cutoff, "counts": counts or {"PASS": len(companies)}, **(funnel or {}), "companies": rows}
    (run / "filter.json").write_text(json.dumps(flt), encoding="utf-8")
    return run


def test_a_company_out_of_the_latest_cut_is_no_longer_a_fast_candidate(tmp_path):
    conn = connect(tmp_path / "t.db")
    old = _write_run(tmp_path, "2026-12-07", [_company("0000000001", "GONE", "manual", 80.2, rank=1),
                                              _company("0000000002", "STAY", "manual", 79.0, rank=2)])
    new = _write_run(tmp_path, "2026-12-08", [_company("0000000002", "STAY", "auto", 86.0, rank=1)],
                     filter_rows=[{"cik": "0000000001", "ticker": "GONE", "name": "GONE Corp", "passed": False,
                                   "failure_type": "HYGIENE", "reasons": ["market cap 3,550 M$ outside 3600000000-None"]}])
    state.import_fast_run_to_db(conn, old)
    state.import_fast_run_to_db(conn, new)
    state.sync_all_states(conn, as_of="2026-12-08")
    gone = state.get_pair_state(conn, "0000000001", "MID_LARGE_COMPOUNDER", as_of="2026-12-08")
    stay = state.get_pair_state(conn, "0000000002", "MID_LARGE_COMPOUNDER", as_of="2026-12-08")
    assert (gone["stage"], gone["fast_gate"], gone["fast_cutoff"], gone["fast_combined"]) == (
        "fast_blocked", "blocked", "2026-12-08", None)
    assert (stay["stage"], stay["fast_gate"], stay["fast_combined"]) == ("fast_candidate", "auto", 86.0)
    conn.close()


def test_sqlite_keeps_the_gate_numbers_and_thresholds_of_the_run(tmp_path):
    """A cut made when the automatic threshold was 80 keeps its automatic pass although the strategy now says 85."""
    conn = connect(tmp_path / "t.db")
    run = _write_run(
        tmp_path, "2026-11-22",
        [_company("0000000001", "DECK", "auto", 82.55, quality=80.24, raw=84.5, rank=1,
                  reason="rank 1: auto DEEP (combined 82.55 >= 80)")],
        selection={"min_quality": 60, "quality_exponent": 0.85, "auto_threshold": 80, "manual_threshold": 75,
                   "max_auto_companies": 10},
        counts={"PASS": 1, "HYGIENE": 3, "ECONOMIC": 2, "DATA_QUALITY": 1},
        funnel={"issuers": 10, "with_facts": 9})
    state.import_fast_run_to_db(conn, run)
    row = conn.execute("SELECT gate, selected, quality, quality_before_penalties FROM fast_company_result").fetchone()
    assert tuple(row) == ("auto", 1, 80.24, 84.5)
    summary = json.loads(conn.execute("SELECT summary_json FROM fast_run").fetchone()[0])
    assert (summary["auto_threshold"], summary["selected"]) == (80, 1)
    assert (summary["issuers"], summary["with_facts"], summary["hygiene_passed"], summary["mandate_passed"]) == (10, 9, 500, 1)
    conn.close()


def test_the_fast_page_shows_the_gate_the_run_decided(tmp_path, monkeypatch):
    from src.screening.config.settings import settings
    from src.ui import data as ui_data

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = connect(tmp_path / "federales.db")
    run = _write_run(
        tmp_path, "2026-11-22",
        [_company("0000000001", "DECK", "auto", 82.55, rank=1, reason="rank 1: auto DEEP (combined 82.55 >= 80)"),
         _company("0000000002", "META", "manual", 79.49, rank=2, reason="rank 2: eligible manually (75 <= 79.49 < 80)")],
        selection={"min_quality": 60, "quality_exponent": 0.85, "auto_threshold": 80, "manual_threshold": 75,
                   "max_auto_companies": 10})
    state.import_fast_run_to_db(conn, run)
    state.sync_all_states(conn, as_of="2026-11-22")
    conn.close()
    view = ui_data.load_fast_run_view(run.name)
    gates = {c["ticker"]: c["gate"] for c in view["companies"]}
    assert gates == {"DECK": "auto", "META": "manual"}
    assert (view["summary"]["auto_threshold"], view["summary"]["selected"], view["summary"]["manual_eligible"]) == (80, 1, 1)


def test_a_test_cut_of_a_few_issuers_never_becomes_the_latest_cut(tmp_path):
    conn = connect(tmp_path / "t.db")
    full = _write_run(tmp_path, "2026-12-07", [_company("0000000001", "KEEP", "auto", 90.0)])
    state.import_fast_run_to_db(conn, full)
    probe = _write_run(tmp_path, "2026-12-08", [_company("0000000002", "TINY", "manual", 80.0)])
    (probe / "run.json").write_text(json.dumps({"strategy_id": "MID_LARGE_COMPOUNDER", "data_cutoff": "2026-12-08",
                                                "universe_limit": 20}), encoding="utf-8")
    state.import_fast_run_to_db(conn, probe)
    state.sync_all_states(conn, as_of="2026-12-08")
    flags = dict(conn.execute("SELECT data_cutoff, is_latest FROM fast_run").fetchall())
    assert flags == {"2026-12-07": 1, "2026-12-08": 0}
    keep = state.get_pair_state(conn, "0000000001", "MID_LARGE_COMPOUNDER", as_of="2026-12-08")
    assert (keep["stage"], keep["fast_gate"]) == ("fast_candidate", "auto")
    conn.close()


def test_replaying_earlier_run_preserves_company_and_live_veto(tmp_path):
    with connect(tmp_path / "test.db") as conn:
        ck = "0000000001"
        sid = "MID_LARGE_COMPOUNDER"
        new = _write_run(tmp_path, "2026-12-10", [], filter_rows=[
            {"cik": ck, "ticker": "NEW", "passed": False, "failure_type": "ENTRY_VETO", "reasons": ["risk"]}])
        old = _write_run(tmp_path, "2026-10-10", [_company(ck, "OLD", "auto", 91)])
        state.import_fast_run_to_db(conn, new)
        state.sync_all_states(conn, as_of="2026-12-15")
        before = conn.execute("SELECT * FROM company_strategy_state").fetchall()
        rid = state.import_fast_run_to_db(conn, old)
        assert conn.execute("SELECT ticker FROM company WHERE cik=?", (ck,)).fetchone()[0] == "NEW"
        assert state.fast_entry_veto(conn, ck, sid, "2026-12-15")
        assert not state.fast_entry_veto(conn, ck, sid, "2026-10-10")
        assert conn.execute("SELECT ticker FROM fast_company_result WHERE fast_run_id=?", (rid,)).fetchone()[0] == "OLD"
        assert conn.execute("SELECT * FROM company_strategy_state").fetchall() == before
    conn.close()
