"""Unit tests for the general, strategy-agnostic, LLM-free growth model (`src/deep/growth_model.py`)
and point-in-time FRED nominal GDP helpers (`src/macro/fetch.py`).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.deep import growth_model as gm
from src.macro import fetch as macro_fetch
from src.screening.config.settings import settings


def _make_record(
    fy: int,
    rev: float,
    *,
    gm_ratio: float = 0.60,
    om_ratio: float = 0.22,
    rnd_ratio: float = 0.08,
    capex_ratio: float = 0.04,
    da_ratio: float = 0.03,
    acq: float = 0.0,
    div: float = 0.0,
    assets_ratio: float = 1.1,
    cash_ratio: float = 0.25,
    gw_ratio: float = 0.05,
    debt_ratio: float = 0.10,
    def_rev_ratio: float = 0.0,
    rec_ratio: float = 0.12,
    inv_ratio: float = 0.0,
) -> gm.AnnualRecord:
    return gm.AnnualRecord(
        fy=fy,
        filed=f"{fy + 1}-02-20",
        revenue=rev,
        gross_profit=rev * gm_ratio,
        operating_income=rev * om_ratio,
        rnd=rev * rnd_ratio if rnd_ratio > 0 else 0.0,
        ocf=rev * (om_ratio + da_ratio) * 0.85,
        capex=rev * capex_ratio,
        da=rev * da_ratio,
        acquisitions=acq,
        dividends=div,
        total_assets=rev * assets_ratio,
        current_assets=rev * (cash_ratio + rec_ratio + inv_ratio + 0.05),
        current_liabilities=rev * 0.18,
        cash_and_st=rev * cash_ratio,
        goodwill=rev * gw_ratio,
        receivables=rev * rec_ratio,
        inventory=rev * inv_ratio if inv_ratio > 0 else None,
        deferred_revenue=rev * def_rev_ratio if def_rev_ratio > 0 else None,
        total_debt=rev * debt_ratio,
        equity=rev * (assets_ratio - debt_ratio - 0.18),
        pretax_income=rev * om_ratio,
        tax_expense=rev * om_ratio * 0.21,
    )


def _make_history(revs_by_fy, **kwargs):
    return {fy: _make_record(fy, r, **kwargs) for fy, r in revs_by_fy.items()}


def test_fred_nominal_gdp_point_in_time_and_cagrs(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path)
    mdir = tmp_path / "macro"
    mdir.mkdir(parents=True, exist_ok=True)
    # Quarterly SAAR GDP in billions USD
    lines = ["date,value"]
    base = 20000.0
    for yr in range(2019, 2026):
        val = base * (1.05 ** (yr - 2019))
        for qm in ("01-01", "04-01", "07-01", "10-01"):
            lines.append(f"{yr}-{qm},{val:.2f}")
    (mdir / "fred_GDP.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Cutoff in Feb 2025 must NOT include 2025-Q1 (Jan 1, 2025 is < 95 days before Feb 15, 2025)
    gmap = macro_fetch.nominal_gdp_by_year("2025-02-15", online=False)
    assert 2024 in gmap
    assert 2025 not in gmap

    # BEA publishes the advance estimate about 30 days after the quarter ends (2025-Q1 on 30 April 2025):
    # a cutoff of 20 April 2025 cannot know it yet; one of 10 May 2025 can
    assert 2025 not in macro_fetch.nominal_gdp_by_year("2025-04-20", online=False)
    assert 2025 in macro_fetch.nominal_gdp_by_year("2025-05-10", online=False)

    ctx = macro_fetch.nominal_gdp_context(2024, "2025-02-15", gdp_by_year=gmap)
    assert ctx["gdp_usd"] == pytest.approx(20000.0 * (1.05 ** 5) * 1e9, rel=1e-4)
    assert ctx["gdp_g1"] == pytest.approx(0.05, abs=1e-4)
    assert ctx["gdp_g3"] == pytest.approx(0.05, abs=1e-4)
    assert ctx["gdp_g5"] == pytest.approx(0.05, abs=1e-4)


def test_economic_archetype_classification_covers_all_seven_profiles():
    # 1. Software / digital platform (including high-CapEx AI hyperscaler)
    sw = gm.classify_economic_archetype(
        {"gross_margin": 0.82, "capex_to_rev": 0.25, "rnd_to_rev": 0.22, "deferred_to_rev": 0.01, "asset_turnover": 0.6},
        ff48="BusSv",
    )
    assert sw["archetype"] == "SOFTWARE_DIGITAL"

    # 2. Pharma / Biotech R&D IP
    ph = gm.classify_economic_archetype(
        {"gross_margin": 0.88, "capex_to_rev": 0.03, "rnd_to_rev": 0.35, "deferred_to_rev": 0.0, "asset_turnover": 0.55},
        ff48="Drugs",
    )
    assert ph["archetype"] == "IP_PHARMA_RND"

    # 3. High-turnover retail
    rt = gm.classify_economic_archetype(
        {"gross_margin": 0.26, "capex_to_rev": 0.02, "rnd_to_rev": 0.0, "inventory_to_rev": 0.12, "asset_turnover": 2.4},
        ff48="Rtail",
    )
    assert rt["archetype"] == "HIGH_TURNOVER_RETAIL"

    # 4. Industrial / Cyclical
    ind = gm.classify_economic_archetype(
        {"gross_margin": 0.28, "capex_to_rev": 0.05, "rnd_to_rev": 0.01, "rev_vol_5y": 0.22, "op_margin_vol_5y": 0.07},
        ff48="Steel",
    )
    assert ind["archetype"] == "INDUSTRIAL_CYCLICAL"

    # 5. Capital-intensive stable
    cap = gm.classify_economic_archetype(
        {"gross_margin": 0.48, "capex_to_rev": 0.18, "rnd_to_rev": 0.0, "rev_vol_5y": 0.04, "op_margin_vol_5y": 0.01},
        ff48="Util",
    )
    assert cap["archetype"] == "CAPITAL_INTENSIVE_STABLE"

    # 2b. Biotech R&D under SIC 8731 (BusSv) with physical drug inventory is IP_PHARMA_RND, not software
    biotech_8731 = gm.classify_economic_archetype(
        {"gross_margin": 0.92, "capex_to_rev": 0.03, "rnd_to_rev": 0.35, "deferred_to_rev": 0.0, "inventory_to_rev": 0.02, "asset_turnover": 0.6},
        ff48="BusSv", sic4="8731",
    )
    assert biotech_8731["archetype"] == "IP_PHARMA_RND"

    # 6. Asset-light brand / platform (including high-growth platform with 5/5 positive years)
    al = gm.classify_economic_archetype(
        {"gross_margin": 0.56, "capex_to_rev": 0.025, "rnd_to_rev": 0.01, "asset_turnover": 1.1, "rev_vol_5y": 0.07},
        ff48="Clths",
    )
    assert al["archetype"] == "ASSET_LIGHT_BRAND_PLATFORM"

    hg_plat = gm.classify_economic_archetype(
        {"gross_margin": 0.45, "capex_to_rev": 0.04, "rnd_to_rev": 0.05, "rev_vol_5y": 0.22, "pos_years_share_5y": 1.0},
        ff48="BusSv", sic4="7389",
    )
    assert hg_plat["archetype"] == "ASSET_LIGHT_BRAND_PLATFORM"

    # 7. General mixed fallback
    mx = gm.classify_economic_archetype({"gross_margin": 0.22, "capex_to_rev": 0.05, "asset_turnover": 0.7}, ff48="Other")
    assert mx["archetype"] == "GENERAL_MIXED"


def test_sec_sector_reliability_flags_catch_all_non_us_and_gm_mismatch():
    peers = [
        gm.PeerPoint(cik=f"P{i}", sic4="7389", ff48="BusSv", revenue=2e9, archetype="GENERAL_MIXED", gross_margin=0.35, g3=0.08)
        for i in range(15)
    ]
    rel = gm.assess_sec_sector_reliability("7389", company_gm=0.82, sic_peers=peers, non_us_revenue_share=0.92)
    assert rel["reliable"] is False
    assert len(rel["reasons"]) == 3  # catch-all SIC, non-US > 50%, GM gap > 20 pts

    clean_peers = [
        gm.PeerPoint(cik=f"C{i}", sic4="4011", ff48="Trans", revenue=5e9, archetype="CAPITAL_INTENSIVE_STABLE", gross_margin=0.45, g3=0.05)
        for i in range(10)
    ]
    rel_ok = gm.assess_sec_sector_reliability("4011", company_gm=0.48, sic_peers=clean_peers, non_us_revenue_share=0.05)
    assert rel_ok["reliable"] is True
    assert rel_ok["reasons"] == []


def test_momentum_strips_ma_and_uses_clean_quarterly_yoy():
    hist = _make_history(
        {2020: 100e6, 2021: 112e6, 2022: 125e6, 2023: 140e6, 2024: 155e6, 2025: 205e6},
        gm_ratio=0.55,
    )
    # 2025 had big acquisition equal to 30% of prior revenue
    hist[2025].acquisitions = 46.5e6
    hist[2025].goodwill = 65e6
    hist[2024].goodwill = 20e6
    hist[2025].deferred_revenue = 45e6
    hist[2024].deferred_revenue = 25e6

    gdp_ctx = {"gdp_usd": 30e12, "gdp_g1": 0.05, "gdp_g3": 0.055, "gdp_g5": 0.05}
    # Clean quarterly 2Q YoY is 25% (no Q*4/TTM bug)
    mom = gm.compute_momentum_features(hist, 2025, gdp_ctx=gdp_ctx, quarterly={"recent_2q_yoy": 0.25, "last_q_yoy": 0.24})

    assert mom["g1"] == pytest.approx(205.0 / 155.0 - 1.0, abs=1e-4)
    assert mom["estimated_organic_g1"] < mom["g1"] - 0.10
    assert "high_ma_intensity" in mom["flags"]
    assert "deferred_revenue_tailwind" in mom["flags"]
    assert mom["g1_vs_gdp"] == pytest.approx(mom["g1"] - 0.05, abs=1e-4)


def test_reinvestment_engine_distinguishes_compounder_from_cyclical_peak():
    # Compounder: high R&D + high ROIC + steady margins
    comp_hist = _make_history(
        {2020: 1e9, 2021: 1.18e9, 2022: 1.38e9, 2023: 1.62e9, 2024: 1.90e9, 2025: 2.24e9},
        gm_ratio=0.78, om_ratio=0.30, rnd_ratio=0.18, capex_ratio=0.06, da_ratio=0.03,
    )
    comp_rei = gm.compute_reinvestment_features(comp_hist, 2025, archetype="SOFTWARE_DIGITAL")
    assert comp_rei["cycle_peak"] is False
    assert comp_rei["econ_roic"] is not None and comp_rei["econ_roic"] > 0.20
    assert comp_rei["fundamental_growth"] is not None and comp_rei["fundamental_growth"] > 0.10

    # Cyclical industrial at a margin peak
    cyc_hist = {
        2020: _make_record(2020, 2.0e9, gm_ratio=0.18, om_ratio=0.07, rnd_ratio=0.0),
        2021: _make_record(2021, 2.5e9, gm_ratio=0.22, om_ratio=0.11, rnd_ratio=0.0),
        2022: _make_record(2022, 3.2e9, gm_ratio=0.25, om_ratio=0.14, rnd_ratio=0.0),
        2023: _make_record(2023, 2.8e9, gm_ratio=0.20, om_ratio=0.09, rnd_ratio=0.0),
        2024: _make_record(2024, 3.1e9, gm_ratio=0.22, om_ratio=0.11, rnd_ratio=0.0),
        2025: _make_record(2025, 3.8e9, gm_ratio=0.31, om_ratio=0.21, rnd_ratio=0.0),
    }
    cyc_rei = gm.compute_reinvestment_features(cyc_hist, 2025, archetype="INDUSTRIAL_CYCLICAL")
    assert cyc_rei["cycle_peak"] is True
    assert "cyclical_margin_peak" in cyc_rei["flags"]


def test_scale_ceiling_and_trajectory_small_vs_mega_and_flat_vector():
    gdp_ctx = {"gdp_usd": 30e12, "gdp_g1": 0.05, "gdp_g3": 0.05, "gdp_g5": 0.05}
    universe = [
        gm.PeerPoint(
            cik=f"U{i}", sic4="7372", ff48="BusSv", revenue=(0.5 + i * 2.0) * 1e9,
            archetype="SOFTWARE_DIGITAL", gross_margin=0.76, capex_to_rev=0.04,
            rnd_to_rev=0.16, asset_turnover=0.7, rev_vol_5y=0.06, g1=0.12, g3=0.11, g5=0.10,
        )
        for i in range(20)
    ]

    small_hist = _make_history(
        {2021: 120e6, 2022: 155e6, 2023: 200e6, 2024: 255e6, 2025: 325e6},
        gm_ratio=0.78, om_ratio=0.18, rnd_ratio=0.18, capex_ratio=0.04, def_rev_ratio=0.15,
    )
    mega_hist = _make_history(
        {2021: 90e9, 2022: 112e9, 2023: 138e9, 2024: 170e9, 2025: 210e9},
        gm_ratio=0.78, om_ratio=0.32, rnd_ratio=0.18, capex_ratio=0.08, def_rev_ratio=0.12,
    )

    ev_small = gm.evaluate_company_growth("S1", "7372", small_hist, 2025, universe, gdp_ctx=gdp_ctx)
    ev_mega = gm.evaluate_company_growth("M1", "7372", mega_hist, 2025, universe, gdp_ctx=gdp_ctx)

    assert ev_small is not None and ev_mega is not None
    # Mega-cap faces stronger scale drag and heavier reinvestment weight than small-cap
    assert ev_mega["scale"]["scale_drag"] > ev_small["scale"]["scale_drag"]
    assert ev_small["trajectory"]["effective_weights"]["momentum"] > ev_mega["trajectory"]["effective_weights"]["momentum"]
    assert ev_mega["trajectory"]["effective_weights"]["reinvestment"] > ev_small["trajectory"]["effective_weights"]["reinvestment"]
    # Trajectory decays smoothly from Year 1 toward long_run_anchor
    path_m = ev_mega["trajectory"]["path_a1_a5"]
    assert len(path_m) == 5
    assert path_m[0] > path_m[-1] > ev_mega["trajectory"]["long_run_anchor"]
    assert ev_mega["trajectory"]["cagr_5y_p25"] < ev_mega["trajectory"]["cagr_5y_p50"] < ev_mega["trajectory"]["cagr_5y_p75"]

    # Flat feature vector ready for Study 3.1
    vec = gm.extract_feature_vector(ev_mega)
    assert vec["archetype"] == "SOFTWARE_DIGITAL"
    assert vec["log_rev_to_gdp"] is not None
    assert vec["prior_cagr_5y"] == pytest.approx(ev_mega["trajectory"]["cagr_5y_p50"])


def test_extract_annual_history_from_facts_reads_companyfacts_directly():
    from types import SimpleNamespace
    from src.financials.facts import Fact

    cf = SimpleNamespace(
        annual={
            "revenue": {"2024-12-31": Fact(100e6, "2024-12-31"), "2025-12-31": Fact(120e6, "2025-12-31")},
            "gross_profit": {"2024-12-31": Fact(75e6, "2024-12-31"), "2025-12-31": Fact(92e6, "2025-12-31")},
            "operating_income": {"2024-12-31": Fact(20e6, "2024-12-31"), "2025-12-31": Fact(26e6, "2025-12-31")},
            "research_and_development": {"2025-12-31": Fact(18e6, "2025-12-31")},
        },
        instants={
            "total_assets": {"2024-12-31": Fact(110e6, "2024-12-31"), "2025-12-31": Fact(130e6, "2025-12-31")},
            "cash_and_equivalents": {"2025-12-31": Fact(30e6, "2025-12-31")},
        },
    )
    hist = gm.extract_annual_history_from_facts(cf, "2026-06-30")
    assert set(hist.keys()) == {2024, 2025}
    assert hist[2025].revenue == 120e6
    assert hist[2025].gross_margin == pytest.approx(92.0 / 120.0)
    assert hist[2025].rnd == 18e6
    assert hist[2025].cash_and_st == 30e6


def test_52_53_week_years_ending_in_early_january_keep_one_record_per_fiscal_year():
    """Wendy's, Avery Dennison or HNI close on the Saturday or Sunday nearest to 31 December: a fiscal year
    ending on 1 January 2022 and the next one ending on 31 December 2022 are two years, not one."""
    from types import SimpleNamespace
    from src.financials.facts import Fact

    ends = {"2021-01-02": 100e6, "2022-01-01": 110e6, "2022-12-31": 121e6, "2023-12-30": 133e6}
    cf = SimpleNamespace(annual={"revenue": {e: Fact(v, e) for e, v in ends.items()}},
                         instants={"total_assets": {"2022-01-01": Fact(90e6, "2022-01-01"),
                                                    "2022-12-31": Fact(95e6, "2022-12-31")}})
    hist = gm.extract_annual_history_from_facts(cf, "2024-06-30")
    assert {fy: r.revenue for fy, r in hist.items()} == {2020: 100e6, 2021: 110e6, 2022: 121e6, 2023: 133e6}
    assert hist[2021].total_assets == 90e6 and hist[2022].total_assets == 95e6
    assert gm.compute_momentum_features(hist, 2023)["g1"] == pytest.approx(133 / 121 - 1)

    def row(start, end, val, filed):
        return {"start": start, "end": end, "val": val, "form": "10-K", "filed": filed}

    facts = {"us-gaap": {"Revenues": {"units": {"USD": [
        row("2021-01-03", "2022-01-01", 110e6, "2022-02-20"),
        row("2021-01-03", "2022-01-01", 110e6, "2023-02-20"),
        row("2022-01-02", "2022-12-31", 121e6, "2023-02-20"),
        row("2023-01-01", "2023-12-30", 133e6, "2024-02-20"),
        row("2022-01-02", "2022-12-31", 121e6, "2024-02-20"),
    ]}}}}
    panel = gm.extract_annual_history_from_usgaap(facts, "2024-06-30", {"revenue": ["Revenues"]})
    assert {fy: r.revenue for fy, r in panel.items()} == {2021: 110e6, 2022: 121e6, 2023: 133e6}
    assert gm.fiscal_year_of("2024-02-03") == 2024 and gm.fiscal_year_of("2024-06-29") == 2024
