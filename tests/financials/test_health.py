"""Maintenance of the extraction: categories of the missing-data cases, new cases, regressions, the review with or
without a model, the proposals the user accepts or rejects, and the deletion of the reviewed cases."""
import json
import sqlite3

import pytest

from src.db import migrate
from src.financials import health


def _run(tmp_path, name, cutoff, companies):
    d = tmp_path / name
    d.mkdir()
    (d / "filter.json").write_text(json.dumps({"data_cutoff": cutoff, "companies": companies}), encoding="utf-8")
    return str(d)


def _co(ticker, failure, reasons=()):
    return {"ticker": ticker, "cik": ticker.rjust(10, "0"), "name": ticker, "failure_type": failure, "reasons": list(reasons)}


def _db():
    conn = sqlite3.connect(":memory:")
    migrate(conn)
    return conn


def _two_runs(tmp_path, conn):
    a = _run(tmp_path, "a", "2026-11-22", [_co("NEE", ""), _co("XEL", "ECONOMIC"),
                                            _co("ACN", "DATA_QUALITY", ["market_cap missing (NOT_COMPUTABLE: no price)"])])
    b = _run(tmp_path, "b", "2026-12-22", [_co("ACN", ""), _co("XEL", "ECONOMIC"),
                                            _co("NEE", "DATA_QUALITY", ["capex_ttm missing (STALE: capex: last quarter 2026-06-30)"]),
                                            _co("NEW", "DATA_QUALITY", ["revenue_cagr_3y missing (NOT_COMPUTABLE: revenue: insufficient quarterly history)"])])
    health.record(conn, a, "S")
    health.record(conn, b, "S")
    return health.report(conn, b)


def test_categories_of_the_reasons():
    assert health.parse_reason("capex_ttm missing (STALE: capex: last quarter 2019-12-31)") == \
        ("capex_ttm", "STALE", "capex: last quarter 2019-12-31")
    assert health.category("operating_income_ttm", "NOT_COMPUTABLE", "operating_income: missing quarter before 2026-03-31") == "missing_report"
    assert health.category("maintenance_fcf_margin", "STALE", "capex: last quarter 2019-12-31") == "stale_tag"
    assert health.category("market_cap", "NOT_COMPUTABLE", "INSUFFICIENT_MULTI_CLASS_DATA") == "share_classes"
    assert health.category("operating_income_ttm", "NOT_REPORTED", "operating income not reported nor derivable") == "operating_income"


def test_regressions_and_new_cases_against_the_previous_run(tmp_path):
    rep = _two_runs(tmp_path, _db())
    assert {c["ticker"] for c in rep["regressions"]} == {"NEE"}          # measured before, a tag changed
    assert {c["ticker"] for c in rep["new"]} == {"NEE", "NEW"}
    assert rep["categories"] == {"stale_tag": 1, "short_history": 1} and rep["categories_before"] == {"price": 1}
    assert not rep["review_due"]                                          # below the thresholds of the config


def test_without_a_model_the_review_is_skipped(tmp_path, monkeypatch):
    conn = _db()
    rep = _two_runs(tmp_path, conn)
    monkeypatch.setattr(health, "no_model", lambda *_a: "modo mecánico (sin LLM) elegido en Ajustes")
    out = health.review(conn, rep, force=True)
    assert out["status"] == "skipped" and "sin LLM" in out["detail"]
    assert conn.execute("SELECT review FROM data_quality_run WHERE run_dir = ?", (rep["run_dir"],)).fetchone()[0].startswith("skipped")


def test_a_review_stores_pending_proposals_and_deletes_the_reviewed_cases(tmp_path, monkeypatch):
    from src.deep import llm

    conn = _db()
    rep = _two_runs(tmp_path, conn)
    monkeypatch.setattr(health, "no_model", lambda *_a: "")
    monkeypatch.setattr(health, "review_request", lambda rep: ("s", "u", {"NEE": {"custom:CapitalExpendituresOfFPL"}, "NEW": set()}))
    answer = {"cases": [{"ticker": "NEE", "category": "capex", "cause": "own capex tags",
                         "proposal": {"type": "custom_pattern", "concept": "capex", "tag": "custom:CapitalExpendituresOfFPL"}},
                        {"ticker": "NEW", "category": "short_history", "cause": "IPO", "proposal": {"type": "leave_out"}}]}
    monkeypatch.setattr(llm, "ask", lambda conn, stage, system, user: ("k", answer))
    out = health.review(conn, rep, force=True)
    assert out["status"] == "done" and len(health.proposals(conn)) == 2
    left = {r[0] for r in conn.execute("SELECT run_dir FROM data_quality_case")}
    assert left == {rep["run_dir"]}                                       # earlier runs: only their summary stays
    assert health.report(conn, rep["run_dir"])["categories_before"] == {"price": 1}


def test_accepting_a_proposal_writes_the_tag_and_raises_the_version(tmp_path):
    conn = _db()
    cfg = tmp_path / "financial_data.json"
    cfg.write_text(json.dumps({"version": "6", "concepts": {"capex": {"kind": "flow", "us-gaap": ["PaymentsToAcquirePropertyPlantAndEquipment"]}}}),
                   encoding="utf-8")
    for i, (typ, tag) in enumerate([("custom_pattern", "custom:CapitalExpendituresOfFPL"), ("add_tag", "us-gaap:PaymentsForCapitalImprovements"),
                                    ("leave_out", "")], start=1):
        conn.execute("INSERT INTO data_quality_proposal (id, ticker, cik, type, concept, tag, status) VALUES (?, 'NEE', ?, ?, 'capex', ?, 'pending')",
                     (i, str(i), typ, tag))
    assert "own tag" in health.decide(conn, 1, accept=True, path=cfg)
    assert "added to capex" in health.decide(conn, 2, accept=True, path=cfg)
    assert health.decide(conn, 3, accept=False, path=cfg) == "rejected"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["version"] == "8" and data["concepts"]["capex"]["custom_patterns"] == ["^CapitalExpendituresOfFPL$"]
    assert "PaymentsForCapitalImprovements" in data["concepts"]["capex"]["us-gaap"]
    assert health.proposals(conn) == []
    with pytest.raises(ValueError, match="already"):
        health.decide(conn, 1, accept=False, path=cfg)


def test_a_review_may_only_cite_the_evidence_of_its_case():
    allowed = {"NEE": {"custom:CapitalExpendituresOfFPL"}}
    ok = {"cases": [{"ticker": "NEE", "category": "capex", "proposal": {"type": "custom_pattern", "tag": "custom:CapitalExpendituresOfFPL"}}]}
    bad = {"cases": [{"ticker": "NEE", "category": "capex", "proposal": {"type": "add_tag", "tag": "us-gaap:InventedTag"}},
                     {"ticker": "ZZZ", "category": "capex"}]}
    assert health.validate_review(ok, allowed) == []
    assert len(health.validate_review(bad, allowed)) == 2


def test_a_tag_without_its_taxonomy_is_refused_and_a_repeated_tag_changes_nothing(tmp_path):
    # Settings let the user edit the tag before accepting. "PaymentsForCapitalImprovements" without "us-gaap:" was
    # written under a key the extraction never reads, the version went up and the proposal showed as accepted.
    conn = _db()
    cfg = tmp_path / "financial_data.json"
    cfg.write_text(json.dumps({"version": "6", "concepts": {"capex": {"kind": "flow", "us-gaap": ["PaymentsToAcquirePropertyPlantAndEquipment"]}}}),
                   encoding="utf-8")
    for i in (1, 2):
        conn.execute("INSERT INTO data_quality_proposal (id, ticker, cik, type, concept, tag, status) VALUES (?, 'NEE', ?, 'add_tag', 'capex', ?, 'pending')",
                     (i, str(i), "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"))
    with pytest.raises(ValueError, match="taxonomy"):
        health.decide(conn, 1, accept=True, path=cfg, override={"tag": "PaymentsForCapitalImprovements"})
    assert json.loads(cfg.read_text(encoding="utf-8"))["version"] == "6"
    assert [p["id"] for p in health.proposals(conn)] == [1, 2]          # still pending
    assert "no change" in health.decide(conn, 2, accept=True, path=cfg)  # already in the catalog
    assert json.loads(cfg.read_text(encoding="utf-8"))["version"] == "6"  # no needless re-extraction of every company
