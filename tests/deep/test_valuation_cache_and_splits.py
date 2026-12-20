"""Step 4 closure tests:
- Mechanical cache identity includes cash_quality (real reuse path, not only hash; cosmetic change preserves reuse)
- 10% financial cash caution (below, exact equality, above, financial vs non-financial controls, MELI provision/no ceiling)
- DOCS capitalized software sensitivity (included vs excluded, homogeneous windows vs mismatched windows omitting %)
- Dual-class shares with different splits, reverse split, restated EPS, prior guidance, tracking price, and consolidated EPS limitation.
"""
from __future__ import annotations

import copy
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from src import db
from src.deep import cash_quality as CQ, config as deep_cfg, llm, read, run as deep_run, signals as S, stated
from src.deep.fast_reader import FastRun
from src.financials.catalog import Company
from src.financials.facts import CompanyFacts, Fact, _cover_classes, split_factor_after


def _cf(cik: str = "0009990004", end_iso: str = "2026-09-30", *, rev_q: float = 2.5e8, ocf_q: float = 6e7, capex_q: float = 1e7, capex_tag: str = "PaymentsToAcquirePropertyPlantAndEquipment") -> CompanyFacts:
    d = date.fromisoformat(end_iso)
    ends = [(d - timedelta(days=91 * i)).isoformat() for i in range(8)]
    return CompanyFacts(
        cik=cik,
        standard="us-gaap",
        currency="USD",
        filer_category="DOMESTIC_SEC_FILER",
        latest_period_end=ends[0],
        fiscal_years=[(2026, "2025-04-01", "2026-03-31")],
        annual={"revenue": {"2026-03-31": Fact(900e6, "2026-03-31", filed="2026-05-20")}},
        quarters={
            "revenue": [Fact(rev_q, e) for e in ends],
            "operating_cash_flow": [Fact(ocf_q, e) for e in ends],
            "capex": [Fact(capex_q, e, tag=capex_tag) for e in ends],
            "stock_based_compensation": [Fact(5e6, e) for e in ends],
            "income_tax_expense": [Fact(1e7, e) for e in ends],
            "pretax_income": [Fact(4e7, e) for e in ends],
        },
    )


# ---------------------------------------------------------------------------
# 1. Mechanical cache identity includes cash_quality (real reuse path)
# ---------------------------------------------------------------------------

def test_mechanical_cache_identity_responds_to_cash_quality_and_ignores_cosmetic(tmp_path, monkeypatch):
    from src.screening.config.settings import settings
    from src.financials import store as fin_store

    data_dir = tmp_path / "data"
    (data_dir / "deep" / "queue").mkdir(parents=True)
    monkeypatch.setattr(settings, "DATA_DIR", data_dir)
    monkeypatch.setattr(settings, "CACHE_DIR", data_dir / "cache")
    monkeypatch.setattr(llm, "backend", lambda conn=None: "none")  # mechanical mode

    cik = "0009990004"
    ticker = "CQMCH"
    conn = db.connect(data_dir / "federales.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES (?, ?, 'CashQ Mech Corp')", (cik, ticker))
    run_dir = data_dir / "runs" / "2026-12-18_value"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"code_commit": "test", "companyfacts_zip": {}}), encoding="utf-8")
    (run_dir / "universe.json").write_text(json.dumps({"companies": []}), encoding="utf-8")
    (run_dir / "company_scores.json").write_text(json.dumps({
        "data_cutoff": "2026-12-18",
        "strategy_id": "VALUE_INVESTING",
        "strategy_version": "2.2.2",
        "companies": [{
            "cik": cik, "ticker": ticker, "name": "CashQ Mech Corp", "sic": "7372",
            "classification": {"industry": "Business Equipment", "business_model": "software"},
            "quality": {"score": 88.0, "quality_before_penalties": 88.0, "covered": True, "pillars": {}, "penalties": []},
            "valuation": {"score": 85.0},
            "selection": {"combined": 86.5, "rank": 1, "selected": True, "gate": "auto", "reason": "auto"},
        }],
    }), encoding="utf-8")
    fast = FastRun(str(run_dir))
    comp = fast.get(cik)
    run_id = deep_run._register(conn, fast, [comp])

    cf = _cf(cik)  # revenue_ttm = 1,000 M$
    # Controlled 10.5% exposure (105 M$ loans / 1,000 M$ revenue) -> material at 10%, non-material at 11%
    raw_10_5 = {
        "NotesAndLoansReceivableNetCurrent": {
            "units": {"USD": [{"end": "2026-09-30", "filed": "2026-11-05", "val": 105e6}]}
        }
    }
    monkeypatch.setattr(fin_store, "load", lambda c, cut: cf)
    monkeypatch.setattr(deep_run, "collect", lambda c, ck, cut, on, missing=None: [])
    monkeypatch.setattr(deep_run, "_market", lambda ck, tk, cut, f: {"price": 50.0, "shares": 100e6, "net_debt": 0.0, "finance_leases": 0.0})
    monkeypatch.setattr(deep_run, "_signals", lambda *a, **kw: [])
    from src.deep import capital
    monkeypatch.setattr(capital, "raw_facts", lambda ck: raw_10_5)

    base_cfg = copy.deepcopy(deep_cfg.load())
    active_cfg = copy.deepcopy(base_cfg)
    monkeypatch.setattr(deep_cfg, "load", lambda: active_cfg)
    monkeypatch.setattr(deep_run, "load", lambda: active_cfg)
    monkeypatch.setattr(CQ, "load", lambda: active_cfg)

    # 1. Default 10% -> 10.5% is material -> not_valuable
    assert deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={}) == "done"
    rows1 = conn.execute("SELECT id, inputs_key FROM analysis WHERE cik=? ORDER BY id", (cik,)).fetchall()
    assert len(rows1) == 1
    cq1 = json.loads(conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='cash_quality'", (rows1[0]["id"],)).fetchone()[0])
    assert cq1["valuable"] is False and cq1["financial_activity"] is True

    # 2. Identical inputs -> REUSES existing analysis (still 1 row)
    assert deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={}) == "done"
    assert conn.execute("SELECT COUNT(*) FROM analysis WHERE cik=?", (cik,)).fetchone()[0] == 1

    # 3. Cosmetic change (description) -> REUSES existing analysis (still 1 row)
    active_cfg["description"] = "cosmetic wording change only"
    assert deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={}) == "done"
    assert conn.execute("SELECT COUNT(*) FROM analysis WHERE cik=?", (cik,)).fetchone()[0] == 1

    # 4. In-memory threshold change 0.10 -> 0.11 -> NEW analysis with valuable=True!
    active_cfg["cash_quality"]["min_share_of_revenue"] = 0.11
    assert deep_run.analyse(conn, fast, run_id, comp, online=False, industry_rows={}) == "done"
    rows2 = conn.execute("SELECT id, inputs_key FROM analysis WHERE cik=? ORDER BY id", (cik,)).fetchall()
    assert len(rows2) == 2 and rows2[1]["inputs_key"] != rows2[0]["inputs_key"]
    cq2 = json.loads(conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='cash_quality'", (rows2[1]["id"],)).fetchone()[0])
    assert cq2["valuable"] is True and cq2["financial_activity"] is False

    # 5. Distributed config/deep.json stays untouched at 0.10
    disk_cfg = json.loads((Path(__file__).resolve().parents[2] / "config" / "deep.json").read_text(encoding="utf-8"))
    assert disk_cfg["cash_quality"]["min_share_of_revenue"] == 0.10


# ---------------------------------------------------------------------------
# 2. Financial cash caution threshold: below, equal, above + controls
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("share,expected_valuable", [
    (0.0999, True),   # just below 10%
    (0.1000, False),  # exact equality 10%
    (0.1001, False),  # just above 10%
    (0.4100, False),  # MELI-like financial issuer
    (0.0050, True),   # non-financial control
])
def test_cash_quality_10pct_boundary_financial_and_controls(share, expected_valuable):
    rev = 10_000e6
    raw = {
        "NotesAndLoansReceivableNetCurrent": {
            "units": {"USD": [{"end": "2026-09-30", "filed": "2026-11-05", "val": rev * share}]}
        }
    }
    res = CQ.assess(None, "0001099590", "2026-12-18", [], revenue_ttm=rev, ocf_ttm=2_000e6, capex_ttm=200e6, raw=raw)
    assert res["valuable"] is expected_valuable
    assert res["financial_activity"] is (not expected_valuable)


# ---------------------------------------------------------------------------
# 3. DOCS capitalized software sensitivity: included vs excluded & window alignment
# ---------------------------------------------------------------------------

def test_docs_capitalized_software_included_excluded_and_window_alignment():
    raw_docs = {
        "PaymentsToDevelopSoftware": {
            "units": {"USD": [{"start": "2025-04-01", "end": "2026-03-31", "filed": "2026-05-20", "form": "10-K", "val": 8.9e6}]}
        }
    }
    # Case A: Mismatched windows (annual software FY2026-03-31 vs TTM revenue ending 2026-09-30, no FY2026-03-31 revenue)
    # Must NOT divide annual software by mismatched TTM sales -> omit margin_points, keep value & period!
    res_mismatch = CQ.assess(
        None, "0001516513", "2026-12-18", [],
        revenue_ttm=660e6, ocf_ttm=250e6, capex_ttm=0.06e6, raw=raw_docs,
        revenue_end="2026-09-30",
    )
    assert len(res_mismatch["excluded_capex"]) == 1
    ex_m = res_mismatch["excluded_capex"][0]
    assert ex_m["value"] == pytest.approx(8.9e6)
    assert ex_m["fiscal_year_end"] == "2026-03-31"
    assert ex_m["aligned"] is False and ex_m["margin_points"] is None

    # Case B: Homogeneous window (annual revenue for 2026-03-31 provided -> aligned annual/annual comparison!)
    res_aligned = CQ.assess(
        None, "0001516513", "2026-12-18", [],
        revenue_ttm=660e6, ocf_ttm=250e6, capex_ttm=0.06e6, raw=raw_docs,
        revenue_end="2026-09-30",
        annual_revenues={"2026-03-31": 600e6},
    )
    assert len(res_aligned["excluded_capex"]) == 1
    ex_a = res_aligned["excluded_capex"][0]
    assert ex_a["aligned"] is True
    assert ex_a["denominator_period"] == "2026-03-31"
    assert ex_a["margin_points"] == pytest.approx(-8.9e6 / 600e6)

    # Case C: Capitalized software ALREADY included in capex tags -> must NOT double-count as excluded sensitivity!
    res_incl = CQ.assess(
        None, "0001516513", "2026-12-18", [],
        revenue_ttm=600e6, ocf_ttm=250e6, capex_ttm=8.96e6, raw=raw_docs,
        revenue_end="2026-03-31",
        capex_tags_used={"PaymentsToDevelopSoftware"},
    )
    assert res_incl["excluded_capex"] == []


# ---------------------------------------------------------------------------
# 4. Dual-class shares with different splits, reverse split, EPS & guidance
# ---------------------------------------------------------------------------

def test_dual_class_different_splits_do_not_transfer_factors_and_keep_total_cap(tmp_path):
    """Class A (DUALA) has a 2:1 split; Class B (DUALB) has a 1:5 reverse split.
    Neither factor transfers to the other class; total issuer market cap is invariant across the corporate action;
    consolidated EPS guidance flags the multi-class limitation instead of transferring one class's factor."""
    # Before splits: DUALA 100M shares @ $20 = $2,000M; DUALB 50M shares @ $10 = $500M -> total $2,500M
    cover = [
        {"member": "us-gaap:CommonClassAMember", "shares": 100e6, "date": "2026-02-15", "symbol": "DUALA", "filed": "2026-02-20"},
        {"member": "us-gaap:CommonClassBMember", "shares": 50e6, "date": "2026-02-15", "symbol": "DUALB", "filed": "2026-02-20"},
    ]
    splits = [
        {"effective_date": "2026-04-01", "ratio": 2.0, "event_type": "split", "symbol": "DUALA"},
        {"effective_date": "2026-04-01", "ratio": 0.2, "event_type": "split", "symbol": "DUALB"},
    ]

    # Per-symbol split_factor_after isolates each class
    assert split_factor_after(splits, "2026-02-20", "2026-06-01", symbol="DUALA") == pytest.approx(2.0)
    assert split_factor_after(splits, "2026-02-20", "2026-06-01", symbol="DUALB") == pytest.approx(0.2)

    # Cover classes apply each class's own factor (never cross-transferred!)
    cov_after = _cover_classes(cover, "2026-06-01", splits)
    by_sym = {r["symbol"]: r for r in cov_after}
    assert by_sym["DUALA"]["shares"] == pytest.approx(200e6) and by_sym["DUALA"]["split_factor"] == pytest.approx(2.0)
    assert by_sym["DUALB"]["shares"] == pytest.approx(10e6) and by_sym["DUALB"]["split_factor"] == pytest.approx(0.2)

    # Post-split prices adjust inversely: DUALA $20/2 = $10, DUALB $10/0.2 = $50 -> total cap STILL $2,500M!
    cf = _cf("0009990005")
    cf.cover_classes = cov_after
    cf.split_events = splits
    comp = Company(cf, {"price": 10.0, "class_prices": {"DUALA": 10.0, "DUALB": 50.0}}, "DUALA", "2026-06-01")
    assert comp.value("market_cap") == pytest.approx(2_500e6)

    # Consolidated EPS guidance with conflicting class splits must flag limitation and NOT transfer another class's factor
    cf.annual["eps_diluted"] = {
        "2025-12-31": Fact(4.0, "2025-12-31", filed="2026-02-20"),
    }
    conn = db.connect(tmp_path / "dual_g.db")
    conn.execute("INSERT INTO document (id, cik, form, section, filed_at, url) VALUES ('g1','0009990005','8-K','EX99','2025-01-20','u')")
    conn.execute(
        "INSERT INTO datum (document_id, questionnaire_version, kind, fields, quote, verified) "
        "VALUES ('g1', ?, 'guidance', ?, 'q', 1)",
        (read.reading_version(), json.dumps({"metric": "eps_gaap", "fiscal_year": 2025, "fiscal_quarter": 0, "low": 3.8, "high": 4.2})),
    )
    orig_fy = stated.fiscal_years
    stated.fiscal_years = lambda cik, cutoff: {2025: "2025-12-31"}
    try:
        checks = stated.guidance_check(conn, ["g1"], cf, "0009990005", "2026-06-01")
    finally:
        stated.fiscal_years = orig_fy
    assert len(checks) == 1
    g = checks[0]
    assert g.get("split_factor") is None
    assert g.get("result") is None
    assert g.get("limitation")


def test_reverse_split_restated_eps_and_per_class_tracking_price(tmp_path, monkeypatch):
    """Reverse split (1:5 -> ratio 0.2) adjusts pre-split guidance/EPS once, leaves post-split restated EPS
    untouched, and tracking price uses only the analysed class's split factor without transferring across classes."""
    from src.financials import splits as splits_reg
    from src.portfolio import market as p_mkt, store as p_store

    # 1. Single-class reverse split 1:5 on 2026-04-01:
    #    - Pre-split EPS (filed 2026-02-20): $1.00 -> post-reverse-split basis = $1.00 / 0.2 = $5.00
    #    - Restated EPS (filed 2026-05-10, AFTER split): already $5.00 -> NOT adjusted again (stays $5.00)
    cf_rs = _cf("0009990006")
    cf_rs.split_events = [{"effective_date": "2026-04-01", "ratio": 0.2, "event_type": "split"}]
    assert S.eps_on_latest_basis(cf_rs, 1.00, "2026-02-20") == pytest.approx(5.00)
    assert S.eps_on_latest_basis(cf_rs, 5.00, "2026-05-10") == pytest.approx(5.00)

    # Prior guidance $0.95-$1.05 (filed 2025-01-20) vs restated actual $5.00 (filed 2026-05-10):
    # adjusted guidance $4.75-$5.25 -> "dentro" (reverse split alone does NOT change compliance!)
    cf_rs.annual["eps_diluted"] = {"2025-12-31": Fact(5.00, "2025-12-31", filed="2026-05-10")}
    conn = db.connect(tmp_path / "rs.db")
    conn.execute("INSERT INTO document (id, cik, form, section, filed_at, url) VALUES ('g_rs','0009990006','8-K','EX99','2025-01-20','u')")
    conn.execute(
        "INSERT INTO datum (document_id, questionnaire_version, kind, fields, quote, verified) VALUES ('g_rs', ?, 'guidance', ?, 'q', 1)",
        (read.reading_version(), json.dumps({"metric": "eps_gaap", "fiscal_year": 2025, "fiscal_quarter": 0, "low": 0.95, "high": 1.05})),
    )
    monkeypatch.setattr(stated, "fiscal_years", lambda cik, cutoff: {2025: "2025-12-31"})
    checks = stated.guidance_check(conn, ["g_rs"], cf_rs, "0009990006", "2026-06-01")
    assert len(checks) == 1
    assert checks[0]["split_factor"] == pytest.approx(0.2)
    assert checks[0]["low"] == pytest.approx(4.75) and checks[0]["high"] == pytest.approx(5.25)
    assert checks[0]["actual"] == pytest.approx(5.00) and checks[0]["result"] == "dentro"

    # 2. Tracking price & portfolio share count for dual-class issuer with conflicting same-date splits:
    #    DUALA 2:1 (ratio 2.0), DUALB 1:5 (ratio 0.2) on 2026-04-01 -> neither class transfers its factor!
    monkeypatch.setattr(
        splits_reg,
        "portfolio_events",
        lambda cik, after="", up_to="", path=None: [
            {"effective_date": "2026-04-01", "ratio": 2.0, "event_type": "split", "symbol": "DUALA"},
            {"effective_date": "2026-04-01", "ratio": 0.2, "event_type": "split", "symbol": "DUALB"},
        ] if cik == "0009990005" else [],
    )
    fac_a = p_mkt.split_factor_between(p_store.splits_for_cik(conn, "0009990005", symbol="DUALA"), "2026-02-20", "2026-06-01")
    fac_b = p_mkt.split_factor_between(p_store.splits_for_cik(conn, "0009990005", symbol="DUALB"), "2026-02-20", "2026-06-01")
    assert fac_a == pytest.approx(2.0)
    assert fac_b == pytest.approx(0.2)
    # Post-split tracking price normalized back to analysis basis stays identical to pre-split price ($20 / $10)
    assert 10.0 * fac_a == pytest.approx(20.0)
    assert 50.0 * fac_b == pytest.approx(10.0)


def test_provision_reversal_not_added_to_cash_and_explain_handles_unaligned_excluded_capex(tmp_path):
    """A provision reversal is non-cash and must NOT be added to starting cash flow;
    unaligned excluded_capex (margin_points=None) renders as sensitivity note without crashing explain.sensitivity."""
    from src.deep import explain, valuation as V

    cf = _cf("0009990007")
    conn = db.connect(tmp_path / "prov.db")
    conn.execute(
        "INSERT INTO document (id, cik, form, section, filed_at, period_end, url) "
        "VALUES ('d1','0009990007','10-K','7','2026-11-01','2026-09-30','u')"
    )
    conn.execute(
        "INSERT INTO datum (document_id, questionnaire_version, kind, fields, quote, verified) "
        "VALUES ('d1', ?, 'one_off', ?, ?, 1)",
        (
            read.reading_version(),
            json.dumps({
                "concept": "Tax provision reversal",
                "amount_usd": 45_000_000,
                "direction": "gain",
                "period_end": "2026-09-30",
                "period_months": 12,
                "cash_impact": "reversal of prior tax provision",
            }),
            "Operating income included a $45 million reversal of a prior tax provision.",
        ),
    )
    offs = stated.one_offs(conn, ["d1"], cf, "2026-09-30")
    assert offs["items"] == []
    assert offs["after_tax"] == 0.0

    # Unaligned excluded_capex in explain.ceiling_drivers -> no crash, points=None, ceiling=None
    num = {
        "base": {"revenue": 660e6, "margin": 0.30, "price": 50.0, "shares": 200e6, "as_of": "2026-09-30"},
        "policy": {"discount_rate": 0.12, "terminal_growth": 0.03},
        "probabilities": {"bear": 0.25, "base": 0.50, "bull": 0.25},
        "scenarios": {
            "bear": {"year1_growth": 0.05, "half_life_years": 4.0, "fcf_margin": 0.25},
            "base": {"year1_growth": 0.10, "half_life_years": 5.0, "fcf_margin": 0.30},
            "bull": {"year1_growth": 0.15, "half_life_years": 6.0, "fcf_margin": 0.35},
        },
    }
    sens = explain.ceiling_drivers(
        num, -500e6, {},
        cash_quality={"excluded_capex": [{"tag": "PaymentsToDevelopSoftware", "fiscal_year_end": "2026-03-31", "value": 8.9e6, "aligned": False, "margin_points": None}]},
    )
    assert sens is not None
    cap_items = [m for m in sens["missing"] if m["kind"] == "capex_excluded"]
    assert len(cap_items) == 1
    assert cap_items[0]["points"] is None and cap_items[0]["ceiling"] is None
    assert "2026-03-31" in cap_items[0]["detail"]
