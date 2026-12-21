"""Round 7 (half-life DCF, reverse DCF, deseasonalized run-rate, sized base rates, smell test,
milestone discard) and value_investing DEEP additions (no-growth value, margin of safety,
pricing power, dividends, insider ownership, prudent buybacks)."""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from src import db
from src.deep.read import reading_version
from src.deep import base_rates as BR, capital, html_report, insiders, numbers as N, report as R, signals as S, tracking as T, validate, valuation as V
from src.financials.facts import CompanyFacts, Fact

POL = V.Policy(discount_rate=0.09, terminal_growth=0.025, explicit_years=5, fade_years=5)


def test_half_life_projection_fades_excess_growth_and_year5_is_output():
    b = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=100.0, as_of="2026-09-30")
    # Year 1 = 22.5% (excess 20% over terminal 2.5%), half_life = 2.0 years:
    # t=1 -> 22.5%, t=3 -> 12.5%, t=5 -> 7.5%
    rows = V.project(b, 0.225, 0.20, POL, half_life=2.0)
    assert rows[0]["growth"] == pytest.approx(0.225)
    assert rows[2]["growth"] == pytest.approx(0.125)
    assert rows[4]["growth"] == pytest.approx(0.075)
    assert rows[9]["growth"] == pytest.approx(0.025)
    assert V.cagr_5y(rows, 1000.0) < 0.225
    assert V.cagr_years_2_to_5(rows) < V.cagr_5y(rows, 1000.0)


def test_reverse_dcf_half_life_recovers_half_life_and_falls_back_below_run_rate():
    b = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=1.0)
    ev_hl3 = V.enterprise_value(b, 0.20, 0.20, POL, half_life=3.0)
    priced = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=ev_hl3 / 10.0)
    r = V.reverse_dcf_half_life(priced, POL, run_rate_growth=0.20)
    assert r["mode"] == "half_life"
    assert r["half_life_years"] == pytest.approx(3.0, abs=1e-4)

    # Very cheap price (below immediate fade from +20%): falls back to sustained constant 5-year rate (no Year-1 cliff)
    cheap = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=150.0)
    rc = V.reverse_dcf_half_life(cheap, POL, run_rate_growth=0.20)
    assert rc["mode"] == "constant_below"
    assert rc["half_life_years"] is None
    assert rc["year1_growth"] == pytest.approx(rc["cagr_5y"])
    assert rc["cagr_5y"] < 0.0
    assert V.value_per_share(cheap, rc["cagr_5y"], cheap.margin, POL, half_life=None) == pytest.approx(cheap.price, rel=1e-4)


def test_no_growth_value_and_margin_of_safety():
    ngv_ev, ngv_ps = V.no_growth_value(normalized_maintenance_fcf=90.0, net_debt=-100.0, shares=10.0, discount_rate=0.09)
    assert ngv_ev == pytest.approx(1000.0)
    assert ngv_ps == pytest.approx(110.0)
    assert V.margin_of_safety(110.0, 77.0) == pytest.approx(0.30)
    assert V.margin_of_safety(-10.0, 50.0) is None


def test_deseasonalized_run_rate_handles_seasonal_and_non_seasonal_businesses():
    d = date(2026, 9, 30)
    ends = [(d - timedelta(days=91 * i)).isoformat() for i in range(16)]
    # Non-seasonal growing +20%/yr (latest Q = 150 -> run-rate ~600)
    non_seas = [150.0 / (1.20 ** (i / 4)) for i in range(16)]
    cf_ns = CompanyFacts(cik="1", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
                         latest_period_end=ends[0], fiscal_years=[],
                         quarters={"revenue": [Fact(v, e) for v, e in zip(non_seas, ends)]}, instants={})
    rr_ns = S.deseasonalized_run_rate(cf_ns)
    assert rr_ns is not None and rr_ns[0] == pytest.approx(600.0, rel=0.02)

    # Strongly seasonal flat business: Q2=100, Q1=60, Q4=80, Q3=160 (annual = 400 every year)
    pattern = [100.0, 60.0, 80.0, 160.0] * 4
    cf_s = CompanyFacts(cik="2", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
                        latest_period_end=ends[0], fiscal_years=[],
                        quarters={"revenue": [Fact(v, e) for v, e in zip(pattern, ends)]}, instants={})
    rr_s = S.deseasonalized_run_rate(cf_s)
    assert rr_s is not None and rr_s[0] == pytest.approx(400.0, rel=0.02)


def test_form4_holdings_parses_officers_and_directors_only():
    xml_officer = b"""<?xml version="1.0"?>
    <ownershipDocument>
      <periodOfReport>2026-08-01</periodOfReport>
      <reportingOwner>
        <reportingOwnerId><rptOwnerCik>000111</rptOwnerCik><rptOwnerName>CEO Alice</rptOwnerName></reportingOwnerId>
        <reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer><officerTitle>CEO</officerTitle></reportingOwnerRelationship>
      </reportingOwner>
      <nonDerivativeTable>
        <nonDerivativeTransaction>
          <transactionDate><value>2026-08-01</value></transactionDate>
          <postTransactionAmounts><sharesOwnedFollowingTransaction><value>500000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
          <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
        <nonDerivativeHolding>
          <postTransactionAmounts><sharesOwnedFollowingTransaction><value>250000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
          <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership><natureOfOwnership><value>Family Trust</value></natureOfOwnership></ownershipNature>
        </nonDerivativeHolding>
      </nonDerivativeTable>
    </ownershipDocument>"""
    h = insiders.parse_form4_holdings(xml_officer, "2026-08-02")
    assert sum(x["shares"] for x in h) == pytest.approx(750_000.0)

    xml_inst = xml_officer.replace(b"<isDirector>1</isDirector><isOfficer>1</isOfficer>",
                                   b"<isDirector>0</isDirector><isOfficer>0</isOfficer><isTenPercentOwner>1</isTenPercentOwner>")
    assert insiders.parse_form4_holdings(xml_inst, "2026-08-02") == []


def test_sized_base_rates_merge_small_cells_and_do_not_auto_reject_growth(tmp_path):
    conn = db.connect(tmp_path / "br.db")
    cfg = {"growth_buckets": [-1.0, 0.0, 0.10, 0.25, 0.50, 1.0, 10.0],
           "size_buckets": [0.0, 1e9, 1e10, 1e11, 1e15],
           "margin_buckets": [-10.0, 0.0, 0.2, 10.0], "min_observations": 30}
    # 5 observations in >100B & [0.5, 1), 35 in 10-100B & [0.5, 1)
    rows = [{"g0": 0.6, "r0": 2e11, "g_prev": 0.4, "m0": 0.15, "stopped": False, "g5": 0.15 + i * 0.01, "dm5": 0.0} for i in range(5)]
    rows += [{"g0": 0.6, "r0": 2e10, "g_prev": 0.4, "m0": 0.15, "stopped": False, "g5": 0.05 + i * 0.005, "dm5": 0.0} for i in range(35)]
    for name, b, n, content in BR.compute(rows, cfg):
        conn.execute("INSERT INTO base_rate VALUES (?,?,?,?,?)", ("2026-11-22", name, b, n, json.dumps(content)))
    conn.commit()
    got = BR.lookup_growth(conn, "2026-11-22", growth_now=0.6, revenue_now=2e11)
    assert got is not None and got["merged"] is True and got["n"] == 40 and "5 casos" in got["note"]

    # Round 7 A3: growth > p97 returns "justify", NOT "reject"
    res = BR.check_scenario({"growth": got, "margin": None}, growth=0.50, margin_change=0.0)
    assert res == [("revenue_growth", pytest.approx(1.0), "justify")]


def test_smell_test_validation_and_application():
    pack = validate.Pack({"F1": ("Ventas crecieron 10%", "Sales grew 10%")}, {"S:revenue_run_rate": 1100e6})
    sc = {
        "bear": {"year1_growth": 0.0, "half_life_years": 2.0, "fcf_margin": 0.14},
        "base": {"year1_growth": 0.05, "half_life_years": 3.0, "fcf_margin": 0.18},
        "bull": {"year1_growth": 0.10, "half_life_years": 4.0, "fcf_margin": 0.21},
    }
    ok_keep = {"keep": True, "assessment": "Los ingresos y el PER cuadran.", "adjustments": {}, "evidence": ["F1"]}
    assert validate.check_smell_test(ok_keep, sc, pack, POL) == []

    ok_adj = {
        "keep": False, "assessment": "El año 1 normal quedaba bajo.",
        "adjustments": {"base": {"year1_growth": 0.08, "half_life_years": None, "fcf_margin": None, "why": "Sube al ritmo", "evidence": ["F1"]}},
        "evidence": ["F1"],
    }
    assert validate.check_smell_test(ok_adj, sc, pack, POL) == []
    sc2 = N.apply_smell_test(sc, ok_adj)
    assert sc2["base"]["year1_growth"] == pytest.approx(0.08) and sc2["base"]["adjusted_by_smell_test"] is True

    # Invalid adjustment breaking bear < base < bull
    bad_adj = {
        "keep": False, "assessment": "Mal ajuste.",
        "adjustments": {"base": {"year1_growth": 0.15, "half_life_years": 6.0, "fcf_margin": 0.25, "why": "x", "evidence": ["F1"]}},
        "evidence": ["F1"],
    }
    assert any("bajista < normal < alcista" in e for e in validate.check_smell_test(bad_adj, sc, pack, POL))


def test_auto_milestones_discard_already_met_by_run_rate():
    b = V.Base(revenue=1000.0, margin=0.20, net_debt=0.0, shares=10.0, price=150.0, as_of="2026-09-30")
    sc = {
        "bear": {"year1_growth": -0.02, "half_life_years": 2.0, "fcf_margin": 0.14},
        "base": {"year1_growth": 0.06, "half_life_years": 3.0, "fcf_margin": 0.18},
        "bull": {"year1_growth": 0.10, "half_life_years": 4.0, "fcf_margin": 0.22},
    }
    res = N.compute(sc, b, POL)
    discarded = []
    # Run-rate 1030 exceeds 12m midpoint (1020) but not 24m midpoint (~1044)
    ms = T.auto_milestones(b, res, [], run_rate_rev=1030.0, discarded_out=discarded)
    assert len(discarded) == 1 and "ritmo actual" in discarded[0]
    assert not any(m["metric"] == "revenue_ttm" and m["target_end"] == "2027-09-30" for m in ms)
    assert any(m["metric"] == "revenue_ttm" and m["target_end"] == "2028-09-30" for m in ms)


def test_value_investing_html_shows_margin_of_safety_and_no_growth_bar(tmp_path):
    conn = db.connect(tmp_path / "v.db")
    run_dir = tmp_path / "2026-11-22_value-investing"
    run_dir.mkdir()
    db.upsert(conn, "company", {"cik": "0000910521", "ticker": "DECK", "name": "DECKERS OUTDOOR CORP", "sic": "3021", "industry": "NoDur"}, ["cik"])
    db.upsert(conn, "fast_run", {"run_dir": str(run_dir.resolve()), "strategy_id": "VALUE_INVESTING", "strategy_version": "1.1.0",
                                 "data_cutoff": "2026-11-22", "code_commit": "abc12345", "companyfacts_modified": "", "imported_at": "2026-11-24"}, ["run_dir"])
    rid = conn.execute("SELECT id FROM fast_run").fetchone()["id"]
    db.upsert(conn, "deep_selection", {"fast_run_id": rid, "cik": "0000910521", "rank": 1, "quality": 95.0, "valuation": 97.0, "combined": 96.0, "reason": "ok"}, ["fast_run_id", "cik"])
    conn.execute("INSERT INTO analysis (cik, fast_run_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) "
                 "VALUES ('0000910521', ?, '2026-11-22', 'done', '2.4.0', 'kv', 'abc12345', 77.94, '2026-11-24', '2026-11-24')", (rid,))
    aid = conn.execute("SELECT id FROM analysis").fetchone()["id"]
    b = V.Base(revenue=5.5e9, margin=0.174, net_debt=-1.2e9, shares=133e6, price=77.94, as_of="2026-09-30")
    sc = {
        "bear": {"year1_growth": -0.02, "half_life_years": 3.0, "fcf_margin": 0.12},
        "base": {"year1_growth": 0.05, "half_life_years": 4.0, "fcf_margin": 0.17},
        "bull": {"year1_growth": 0.09, "half_life_years": 5.0, "fcf_margin": 0.19},
    }
    res = N.compute(sc, b, POL, ngv_per_share=85.0, run_rate_growth=0.035)
    N.store(conn, aid, sc, res, POL)
    res["base"] = {"revenue": b.revenue, "margin": b.margin, "reported_margin": 0.18, "as_of": b.as_of,
                   "net_margin_gap": 0.01, "share_change": -0.02, "shares": b.shares, "price": b.price, "no_growth_value": 85.0}
    for k in ("bear", "base", "bull"):
        res["scenarios"][k].pop("rows", None)
    db.upsert(conn, "result", {"analysis_id": aid, "name": "numbers", "content": json.dumps(res)}, ["analysis_id", "name"])
    conn.execute("INSERT INTO signal VALUES (?,?,?,?,?,?)", (aid, "no_growth_value_per_share", 85.0, "2026-11-22", "ngv", None))
    db.upsert(conn, "narrative", {"analysis_id": aid, "part": "headline", "template": "Tesis value.", "text": "Tesis value.", "tone": None, "llm_key": "k", "valid": 1}, ["analysis_id", "part"])
    db.upsert(conn, "narrative", {"analysis_id": aid, "part": "intro", "template": "Párrafo uno.", "text": "Párrafo uno.", "tone": None, "llm_key": "k", "valid": 1}, ["analysis_id", "part"])
    conn.commit()
    fast = SimpleNamespace(run_dir=run_dir, strategy_id="VALUE_INVESTING", strategy_version="1.1.0", data_cutoff="2026-11-22",
                           get=lambda cik: (_ for _ in ()).throw(KeyError(cik)))
    d = R._load(conn, aid)
    page = html_report.company_html(conn, d, fast, {"headline": "Tesis value.", "intro": "Párrafo uno."})
    assert "Margen de seguridad:" in page
    assert "Sin crec." in page
    idx = html_report.index_html(conn, fast)
    assert "Margen seg. (sin crec.)" in idx


def _sample_cf() -> CompanyFacts:
    d = date(2026, 9, 30)
    ends = [(d - timedelta(days=91 * i)).isoformat() for i in range(8)]
    starts = [(d - timedelta(days=91 * (i + 1) - 1)).isoformat() for i in range(8)]
    return CompanyFacts(
        cik="0001", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
        latest_period_end=ends[0], fiscal_years=[],
        quarters={
            "revenue": [Fact(100e6, e, start=s) for e, s in zip(ends, starts)],
            "operating_cash_flow": [Fact(25e6, e, start=s) for e, s in zip(ends, starts)],
            "capex": [Fact(5e6, e, start=s) for e, s in zip(ends, starts)],
            "depreciation_and_amortization": [Fact(5e6, e, start=s) for e, s in zip(ends, starts)],
        },
        instants={},
    )


def test_smell_test_keep_true_ignores_empty_adjustments():
    pack = validate.Pack(
        facts={},
        signals={"S:revenue_run_rate": "100 M$"},
        news={},
    )
    sc = {
        "bear": {"year1_growth": -0.02, "half_life_years": 4.0, "fcf_margin": 0.12},
        "base": {"year1_growth": 0.04, "half_life_years": 4.0, "fcf_margin": 0.16},
        "bull": {"year1_growth": 0.08, "half_life_years": 5.0, "fcf_margin": 0.19},
    }
    ans = {
        "keep": True,
        "assessment": "Los escenarios son coherentes con el ritmo actual.",
        "adjustments": {"bear": {"year1_growth": None, "why": "", "evidence": []}},
        "evidence": ["S:revenue_run_rate"],
    }
    assert validate.check_smell_test(ans, sc, pack) == []


def test_value_signals_emits_zero_dividend_for_non_payer():
    cf = _sample_cf()
    sigs = capital.value_signals(cf, {"price": 50.0, "shares": 100.0, "net_debt": -200.0}, "TEST", "2026-06-30", 0.09)
    dy = next((s for s in sigs if s.name == "dividend_yield_ttm"), None)
    assert dy is not None and dy.value == 0.0


def test_working_capital_vs_sales_skips_stale_balance_sheet():
    cf = _sample_cf()
    cf.instants["accounts_receivable"] = {
        "2022-03-31": Fact(100.0, "2022-03-31", filed="2022-05-01"),
        "2023-03-31": Fact(200.0, "2023-03-31", filed="2023-05-01"),
    }
    sigs = S.company_signals(cf)
    assert all(s.name != "working_capital_vs_sales" for s in sigs)


def test_stated_one_offs_deduplicates_across_consecutive_8ks(tmp_path):
    from src.deep import stated
    conn = db.connect(tmp_path / "t.db")
    conn.execute(
        "INSERT INTO document(id, cik, form, section, filed_at, period_end, url) VALUES "
        "('d1','0001','8-K','EX99','2026-07-30','2026-06-30','u1'),"
        "('d2','0001','8-K','EX99','2026-10-29','2026-09-30','u2')"
    )
    f1 = json.dumps({"concept": "FCP acquisition comp", "amount_usd": 6.5e6, "months": 3, "period_end": "2026-06-30"})
    f2 = json.dumps({"concept": "Gastos compensacion FCP", "amount_usd": 6.5e6, "months": 3, "period_end": "2026-06-30"})
    conn.execute(
        "INSERT INTO datum(document_id, questionnaire_version, kind, fields, quote, verified) VALUES "
        "('d1',?,'one_off',?,'We paid $6.5 million to FCP holders',1),('d2',?,'one_off',?,'Payments of $6.5 million',1)",
        (reading_version(), f1, reading_version(), f2),
    )
    cf = _sample_cf()
    res = stated.one_offs(conn, ["d1", "d2"], cf, "2026-09-30")
    assert len(res["items"]) == 1
    assert abs(res["pre_tax"] - 6.5e6) < 1.0
    fields = json.dumps({"concept": "Legal settlement", "amount_usd": 50_000, "months": 3})
    conn.execute("INSERT INTO datum(document_id, questionnaire_version, kind, fields, quote, verified) "
                 "VALUES ('d2',?,'one_off',?,'We paid a legal settlement of $50,000.',1)", (reading_version(), fields))
    assert stated.one_offs(conn, ["d1", "d2"], cf, "2026-09-30")["pre_tax"] == 6_550_000


def test_margin_of_safety_near_zero_equity_returns_none():
    assert V.margin_of_safety(0.19, 44.17) is None
    assert V.margin_of_safety(10.0, 44.17) == pytest.approx((10.0 - 44.17) / 10.0)


def test_forward_book_skips_stale_rpo():
    cf = _sample_cf()
    cf.instants["remaining_performance_obligations"] = {
        "2018-12-31": Fact(1000.0, "2018-12-31", filed="2019-02-01"),
        "2019-12-31": Fact(400.0, "2019-12-31", filed="2020-02-01"),
    }
    sigs = S.company_signals(cf)
    assert all(s.name != "forward_book_vs_revenue" for s in sigs)


def test_per_scenario_data_driven_terminal_growth_enables_progressive_contraction():
    tg_bounds = (-0.03, 0.035)
    b = V.Base(revenue=1000.0, margin=0.18, net_debt=0.0, shares=10.0, price=150.0, as_of="2026-09-30")
    sc = {
        "bear": {"year1_growth": 0.01, "half_life_years": 2.0, "fcf_margin": 0.13, "terminal_growth": -0.02},
        "base": {"year1_growth": 0.04, "half_life_years": 3.0, "fcf_margin": 0.17, "terminal_growth": 0.005},
        "bull": {"year1_growth": 0.08, "half_life_years": 4.0, "fcf_margin": 0.20, "terminal_growth": 0.025},
    }
    sc_uni = {k: {fk: fv for fk, fv in v.items() if fk != "terminal_growth"} for k, v in sc.items()}
    res_var = N.compute(sc, b, POL)
    res_uni = N.compute(sc_uni, b, POL)

    # Progressive contraction in bear: Year 1 (+1.0%) -> Year 3 (-0.5%) -> Year 5 (-1.25%) -> Year 10 (-2.0%)
    bear_rows = res_var["scenarios"]["bear"]["rows"]
    assert bear_rows[0]["growth"] == pytest.approx(0.01)
    assert bear_rows[2]["growth"] < 0.0
    assert bear_rows[4]["growth"] < bear_rows[2]["growth"]
    assert bear_rows[9]["growth"] == pytest.approx(-0.02)
    assert res_var["scenarios"]["bear"]["terminal_growth"] == pytest.approx(-0.02)
    assert res_var["scenarios"]["bear"]["range"]["mid"] < res_uni["scenarios"]["bear"]["range"]["mid"]
    assert res_var["weighted_return"] is not None
    assert res_var["weighted_return"] < res_uni["weighted_return"]

    # Validator rejects out-of-bounds or inverted bear > base terminal_growth
    pack = validate.Pack({"F1": ("Ventas planas.", "Flat sales.")}, {"S:revenue_yoy": 0.0}, news={"N1"})
    th = {
        "summary": "s", "evidence": ["F1"], "signal_explanations": [],
        "scenarios": {k: dict(v, narrative="n", evidence=["F1"]) for k, v in sc.items()},
        "invalidation": [{"metric": "revenue_yoy", "operator": "<", "threshold": -0.05, "periods": 2, "description": "d"},
                         {"metric": "gross_margin", "operator": "<", "threshold": 0.30, "periods": 2, "description": "d"}],
        "moat": {"type": "ventaja de costes", "strength": "media", "why": "w", "evidence": ["F1"]},
        "market_view": {"belief": "b", "evidence": ["N1"]},
        "market_test": [{"claim": "c", "verdict": "contradice", "text": "t", "evidence": ["F1"]}],
        "disruption": [{"vector": "v", "text": "t", "evidence": ["F1"]}],
        "verdict": {"answer": None, "headline": "Tesis.", "why": "w", "evidence": ["F1"]},
        "signposts": {k: [{"metric": "revenue_yoy", "operator": ">=", "threshold": 0.0, "periods": 2, "description": "d"},
                          {"metric": "gross_margin", "operator": ">=", "threshold": 0.40, "periods": 2, "description": "d"}]
                      for k in ("bear", "base", "bull")},
    }
    assert validate.check_thesis(th, pack, [], {"revenue_yoy": 10, "gross_margin": 10},
                                 has_slowdown=False, pol=POL, terminal_growth_bounds=tg_bounds) == []
    th_inv = json.loads(json.dumps(th))
    th_inv["scenarios"]["bear"]["terminal_growth"] = 0.02
    th_inv["scenarios"]["base"]["terminal_growth"] = 0.0
    errs = validate.check_thesis(th_inv, pack, [], {"revenue_yoy": 10, "gross_margin": 10},
                                 has_slowdown=False, pol=POL, terminal_growth_bounds=tg_bounds)
    assert any("crecimiento terminal" in e for e in errs)

    # Smell test can adjust numeric terminal_growth cleanly
    smell = {
        "keep": False, "assessment": "Normal converge mejor al sector.",
        "adjustments": {"base": {"terminal_growth": 0.015, "why": "Sector estable a largo plazo", "evidence": ["F1"]}},
        "evidence": ["F1"],
    }
    assert validate.check_smell_test(smell, sc, pack, POL, terminal_growth_bounds=tg_bounds) == []
    sc_after = N.apply_smell_test(sc, smell)
    assert sc_after["base"]["terminal_growth"] == pytest.approx(0.015)


def test_recovery_growth_in_smell_test_antithesis_and_assumption_table(tmp_path):
    from src.deep import argue, config as C

    pack = validate.Pack({"F1": ("Bache temporal en ventas del 5%", "Temporary 5% sales dip")}, {"S:revenue_run_rate": 1000e6})
    sc = {
        "bear": {"year1_growth": -0.06, "recovery_growth": -0.02, "half_life_years": 3.0, "fcf_margin": 0.12, "terminal_growth": 0.005},
        "base": {"year1_growth": -0.02, "recovery_growth": 0.06, "half_life_years": 4.0, "fcf_margin": 0.17, "terminal_growth": 0.02},
        "bull": {"year1_growth": 0.02, "recovery_growth": 0.10, "half_life_years": 5.0, "fcf_margin": 0.20, "terminal_growth": 0.028},
    }

    # 1. Smell test accepts recovery_growth-only adjustment and rejects out-of-bounds or inverted recovery_growth
    ok_rec = {
        "keep": False, "assessment": "La recuperación del normal queda corta frente a la guía.",
        "adjustments": {"base": {"recovery_growth": 0.08, "why": "Vuelta tras bache temporal", "evidence": ["F1"]}},
        "evidence": ["F1"],
    }
    assert validate.check_smell_test(ok_rec, sc, pack, POL) == []
    sc_after = N.apply_smell_test(sc, ok_rec)
    assert sc_after["base"]["recovery_growth"] == pytest.approx(0.08)

    oob_rec = {
        "keep": False, "assessment": "Demasiado alto.",
        "adjustments": {"bull": {"recovery_growth": 0.95, "why": "Fuera de rango", "evidence": ["F1"]}},
        "evidence": ["F1"],
    }
    assert any("límites" in e for e in validate.check_smell_test(oob_rec, sc, pack, POL))

    inv_rec = {
        "keep": False, "assessment": "Invierte orden.",
        "adjustments": {"base": {"recovery_growth": 0.15, "why": "Supera alcista", "evidence": ["F1"]}},
        "evidence": ["F1"],
    }
    assert any("bajista < normal < alcista" in e for e in validate.check_smell_test(inv_rec, sc, pack, POL))

    # 2. Antithesis validates bear_adjustment.recovery_growth bounds and prudence
    thesis = {"scenarios": sc, "invalidation": []}
    bad_anti_oob = {
        "premortem": "Cae.", "value_trap_case": {"argument": "Deterioro", "evidence": ["F1"]},
        "objections": [{"objection": "o", "material": True, "resolution": "bajista", "response": "r", "evidence": ["F1"]}],
        "bear_adjustment": {"recovery_growth": -0.50, "why": "Demasiado bajo", "evidence": ["F1"]},
        "extra_invalidation": [],
    }
    assert any("recovery_growth" in e for e in validate.check_antithesis(bad_anti_oob, thesis, pack, {}, pol=POL))

    bad_anti_opt = json.loads(json.dumps(bad_anti_oob))
    bad_anti_opt["bear_adjustment"]["recovery_growth"] = 0.05
    assert any("más optimista" in e for e in validate.check_antithesis(bad_anti_opt, thesis, pack, {}, pol=POL))

    ok_anti = json.loads(json.dumps(bad_anti_oob))
    ok_anti["bear_adjustment"]["recovery_growth"] = -0.05
    assert validate.check_antithesis(ok_anti, thesis, pack, {}, pol=POL) == []

    # 3. SQLite assumption table persists recovery_growth (years 2..5) only when present
    conn = db.connect(tmp_path / "rec.db")
    b = V.Base(revenue=1000.0, margin=0.16, net_debt=-100.0, shares=10.0, price=150.0, as_of="2026-09-30")
    sc_mix = {
        "bear": {"year1_growth": -0.06, "recovery_growth": None, "half_life_years": 3.0, "fcf_margin": 0.12},
        "base": {"year1_growth": -0.02, "recovery_growth": 0.08, "half_life_years": 4.0, "fcf_margin": 0.17},
        "bull": {"year1_growth": 0.02, "recovery_growth": 0.12, "half_life_years": 5.0, "fcf_margin": 0.20},
    }
    res = N.compute(sc_mix, b, POL)
    N.store(conn, 1, sc_mix, res, POL)
    rows = {(r["scenario"], r["variable"]): (r["year_from"], r["year_to"], r["value"])
            for r in conn.execute("SELECT scenario, variable, year_from, year_to, value FROM assumption WHERE analysis_id=1")}
    assert ("bear", "recovery_growth") not in rows
    assert rows[("base", "recovery_growth")] == (2, 5, pytest.approx(0.08))
    assert rows[("bull", "recovery_growth")] == (2, 5, pytest.approx(0.12))

    # 4. Smell test & antithesis prompts include recovery_growth instructions when recovery is enabled
    val_prof = C.strategy_profile("VALUE_INVESTING")
    captured = {}

    def _capture_ask(conn_, stage_, system_, user_):
        captured[stage_] = user_
        return "k", None

    orig_ask = argue.llm.ask
    try:
        argue.llm.ask = _capture_ask
        ctx = {
            "analysis_id": 1, "name": "TEST CO", "ticker": "TST", "cutoff": "2026-11-22",
            "profile": val_prof, "base_text": "base", "reverse_text": "rev", "coherence_context": "coh",
            "evidence": {"signals": "", "facts": "", "data": "", "pack": pack}, "policy": POL,
        }
        argue.antithesis(conn, ctx, thesis, {})
        argue.smell_test(conn, ctx, sc_mix, res)
    finally:
        argue.llm.ask = orig_ask

    assert "`recovery_growth`" in captured["antithesis:TST"]
    assert '"recovery_growth": null' in captured["antithesis:TST"]
    assert "vuelve a 8,0 %" in captured["smell_test:TST"]
    assert '"recovery_growth": null' in captured["smell_test:TST"]
    assert "usa `recovery_growth`" in captured["smell_test:TST"]


def test_stated_one_offs_deduplicates_overlapping_cumulative_periods_and_preserves_distinct(tmp_path):
    from src.deep import stated

    conn = db.connect(tmp_path / "ov.db")
    conn.execute(
        "INSERT INTO document(id, cik, form, section, filed_at, period_end, url) VALUES "
        "('k1','0001','8-K','EX99','2026-07-30','2026-06-30','u1'),"
        "('q3','0001','10-Q','MDA','2026-10-30','2026-09-30','u2'),"
        "('d1','0002','8-K','EX99','2026-10-29','2026-09-30','u3')"
    )
    # FHI-like overlapping 3m/6m/9m disclosures of the same FCP acquisition items
    fhi_items = [
        ("k1", {"concept": "Gastos de remuneración relacionados con la adquisición de FCP en 2T 2026", "amount_usd": 6.5e6, "months": 3, "period_end": "2026-06-30"}),
        ("k1", {"concept": "Honorarios profesionales relacionados con la adquisición de FCP en 2T 2026", "amount_usd": 4.7e6, "months": 3, "period_end": "2026-06-30"}),
        ("k1", {"concept": "Honorarios profesionales relacionados con la adquisición de FCP en 1S 2026", "amount_usd": 6.2e6, "months": 6, "period_end": "2026-06-30"}),
        ("q3", {"concept": "Compensación relacionada con la adquisición de FCP (9M 2026)", "amount_usd": 6.5e6, "months": 9, "period_end": "2026-09-30"}),
        ("q3", {"concept": "Honorarios profesionales incurridos por la adquisición de FCP (9M 2026)", "amount_usd": 4.3e6, "months": 9, "period_end": "2026-09-30"}),
    ]
    for doc_id, fields in fhi_items:
        # Only cash actually paid in the period moves the starting margin: the quote says so.
        conn.execute(
            "INSERT INTO datum(document_id, questionnaire_version, kind, fields, quote, verified) VALUES (?,?,'one_off',?,?,1)",
            (doc_id, reading_version(), json.dumps(fields), f"We paid ${fields['amount_usd'] / 1e6:g} million in cash."),
        )
    # DECK-like distinct same-quarter items (-46M tariff refund + -3M interest)
    deck_items = [
        ("d1", {"concept": "Reembolsos netos de aranceles IEEPA", "amount_usd": 46e6, "months": 3, "period_end": "2026-09-30"}),
        ("d1", {"concept": "Intereses asociados a reembolsos de aranceles IEEPA", "amount_usd": 3e6, "months": 3, "period_end": "2026-09-30"}),
    ]
    for doc_id, fields in deck_items:
        conn.execute(
            "INSERT INTO datum(document_id, questionnaire_version, kind, fields, quote, verified) VALUES (?,?,'one_off',?,?,1)",
            (doc_id, reading_version(), json.dumps(fields), f"We received ${fields['amount_usd'] / 1e6:g} million in cash."),
        )
    cf = _sample_cf()
    res_fhi = stated.one_offs(conn, ["k1", "q3"], cf, "2026-09-30")
    assert len(res_fhi["items"]) == 2
    assert abs(res_fhi["pre_tax"] - 10.8e6) < 1.0

    res_deck = stated.one_offs(conn, ["d1"], cf, "2026-09-30")
    assert len(res_deck["items"]) == 2
    assert abs(res_deck["pre_tax"] - (-49.0e6)) < 1.0


def test_scenario_range_orders_low_le_high_for_negative_fcf():
    b = V.Base(revenue=1000.0, margin=0.01, net_debt=-500.0, shares=10.0, price=20.0, as_of="2026-09-30")
    pol = V.Policy(0.11, 0.025, 5, 5)
    rng = V.scenario_range(b, -0.05, -0.04, pol, 0.01, half_life=3.0)
    assert rng["low"] <= rng["high"]


def test_bear_cash_includes_short_term_investments():
    from src.deep import capital

    cf = _sample_cf()
    cf.instants["cash_and_equivalents"] = {"2026-09-30": Fact(322e6, "2026-09-30", filed="2026-11-01")}
    cf.instants["short_term_investments"] = {"2026-09-30": Fact(654e6, "2026-09-30", filed="2026-11-01")}
    assert capital._current_cash(cf, "2026-11-22") == pytest.approx(976e6)


def test_collect_invalidates_readings_when_document_text_changes(tmp_path, monkeypatch):
    from src.deep import collect as COL

    conn = db.connect(tmp_path / "col.db")
    monkeypatch.setattr(COL, "cache_dir", lambda: tmp_path / "cache")
    fake_rows = [{"form": "10-Q", "accessionNumber": "0001-26-000010", "filingDate": "2026-11-01",
                  "reportDate": "2026-09-30", "items": "", "primaryDocument": "q3.htm", "role": "10-Q"}]
    monkeypatch.setattr(COL, "filings", lambda cik, online, cutoff=None: fake_rows)
    monkeypatch.setattr(COL, "select", lambda rows, cutoff: fake_rows)

    # First pass stores document + a reading row
    monkeypatch.setattr(COL, "_download", lambda cik, r, online: {"MDA": "short old text"})
    ids = COL.collect(conn, "0000000001", "2026-11-22", online=True)
    assert ids == ["0001-26-000010:MDA"]
    conn.execute("INSERT INTO reading (document_id, questionnaire_version, chunk, llm_key, status, created_at) "
                 "VALUES ('0001-26-000010:MDA', '2', 0, 'k1', 'done', '2026-11-22')")
    conn.execute("INSERT INTO fact(document_id,verified) VALUES (?,1)", (ids[0],))
    conn.execute("INSERT INTO datum(document_id,verified) VALUES (?,1)", (ids[0],))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE document_id='0001-26-000010:MDA'").fetchone()[0] == 1

    # Second pass with upgraded parser output (different text_sha256) invalidates stale reading rows
    monkeypatch.setattr(COL, "_download", lambda cik, r, online: {"MDA": "full upgraded MD&A text with real analysis"})
    COL.collect(conn, "0000000001", "2026-11-22", online=True)
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE document_id='0001-26-000010:MDA'").fetchone()[0] == 0
    assert not conn.execute("SELECT * FROM fact WHERE verified=1").fetchall()
    assert not conn.execute("SELECT * FROM datum WHERE verified=1").fetchall()


def test_smell_test_formats_missing_implied_return_without_none(tmp_path):
    from src.deep import argue, config as C
    from src.deep.validate import Pack

    conn = db.connect(tmp_path / "sm.db")
    b = V.Base(revenue=1000.0, margin=0.01, net_debt=-500.0, shares=10.0, price=20.0, as_of="2026-09-30")
    pol = V.Policy(0.11, 0.025, 5, 5)
    sc = {
        "bear": {"year1_growth": -0.05, "half_life_years": 3.0, "fcf_margin": -0.04},
        "base": {"year1_growth": 0.10, "half_life_years": 4.0, "fcf_margin": 0.12},
        "bull": {"year1_growth": 0.20, "half_life_years": 5.0, "fcf_margin": 0.20},
    }
    res = N.compute(sc, b, pol)
    res["scenarios"]["bear"]["implied_return"] = None
    res["weighted_return"] = None
    captured = {}

    def _capture_ask(conn_, stage_, system_, user_):
        captured[stage_] = user_
        return "k", None

    orig_ask = argue.llm.ask
    try:
        argue.llm.ask = _capture_ask
        ctx = {
            "analysis_id": 1, "name": "TEST CO", "ticker": "TST", "cutoff": "2026-11-22",
            "profile": C.strategy_profile("SMALL_CAP_ASYMMETRY"),
            "base_text": "base", "reverse_text": "rev", "coherence_context": "coh",
            "evidence": {"signals": "", "facts": "", "data": "", "pack": Pack(set(), set(), set(), set())},
            "policy": pol,
        }
        argue.smell_test(conn, ctx, sc, res)
    finally:
        argue.llm.ask = orig_ask

    txt = captured["smell_test:TST"]
    assert "rentabilidad implícita sin dato" in txt
    assert "Rentabilidad implícita ponderada: sin dato" in txt
    assert "None" not in txt



