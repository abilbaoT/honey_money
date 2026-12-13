"""Unit tests for the 3-way growth triangulation engine (`src/deep/growth.py`)
and its integration with the calibrated general growth model (`src/deep/growth_model.py`)
and mechanical scenarios (`src/deep/numbers.py`).
"""
import pytest

from src.deep import growth as G, growth_model as GM, numbers as N, valuation as V
from src.deep.signals import Signal
from src.deep.validate import Pack


def test_segment_sum_of_parts_enforces_85pct_coverage_and_detects_distinct_phases():
    # Coverage < 85% (like ANF gift cards + royalties) must be rejected -> None
    low_cov = [
        Signal("segment:ProductOrService:Gift Card", -0.05, "2026-09-30", "ingresos de 3 meses 27 M$ (61% del total del eje)"),
        Signal("segment:ProductOrService:Royalty", 0.03, "2026-09-30", "ingresos de 3 meses 17 M$ (39% del total del eje)"),
    ]
    assert G.segment_sum_of_parts(low_cov, rev_ttm=5_000e6) is None
    assert G.segment_sum_of_parts(low_cov) is None

    # Coverage >= 85% with two segments in distinct phases (Data Center +60%, Gaming +5%) -> positive mix shift
    high_cov = [
        Signal("segment:StatementBusinessSegments:Data Center", 0.60, "2026-09-30", "ingresos de 3 meses 600 M$ (60% de los ingresos totales)"),
        Signal("segment:StatementBusinessSegments:Gaming", 0.05, "2026-09-30", "ingresos de 3 meses 400 M$ (40% de los ingresos totales)"),
        # Child member ("parte de Data Center") must be excluded from sum
        Signal("segment:StatementBusinessSegments:Hyperscale", 0.70, "2026-09-30", "ingresos de 3 meses 300 M$ (30% de los ingresos totales, parte de Data Center)"),
    ]
    sop = G.segment_sum_of_parts(high_cov)
    assert sop is not None
    assert sop["coverage"] == pytest.approx(1.0)
    assert sop["distinct_phases"] is True
    assert sop["y1_growth"] == pytest.approx(0.38, abs=1e-3)
    assert sop["y2_growth"] > sop["y1_growth"]   # faster segment gains weight in Year 2


def test_horizon_matched_discrepancy_and_calibrated_integration():
    # Synthetic historical panel for Way 3
    panel = {}
    for i in range(35):
        g = 0.04 + (i % 5) * 0.02
        panel[f"00000010{i:02d}"] = {
            "sic4": "3021", "ff48": "Clths",
            "ser": {str(y): [1e9 * ((1 + g) ** (y - 2012)), 0.15, f"{y + 1}-03-01"] for y in range(2012, 2025)},
        }
    h = G.historical_analogs("0000999999", 1.5e9, 0.06, 0.06, 0.15, "Clths", panel, "2025-06-30", k=30)
    assert h is not None
    assert "Clths" in h["mode"]
    assert h["cagr_5y_p25"] <= h["cagr_5y_p50"] <= h["cagr_5y_p75"]
    assert len(h["curve5"]) == 5

    # Blind Bottom-Up validator
    pack_bu = Pack({"F1": ("Guía sube 5%.", "Guidance up 5%.")}, {"S:revenue_run_rate": 1000e6})
    bu_ans = {"year1_growth": 0.20, "year2_growth": 0.18, "range_y1_y2": {"low": 0.15, "high": 0.22},
              "segments_in_different_phases": False, "confidence": "alta", "rationale": "Fuerte demanda.", "evidence": ["F1"]}
    assert G.check_bottom_up(bu_ans, pack_bu) == []

    # Case A: Fast-fading firm where 2y pathways agree (~19% vs 18%) and 5y pathways agree (~11% vs 10%)
    # Must NOT trigger false discrepancy even though 2y (19%) vs 5y (11%) differs by 8+ pts!
    cal_agree = {
        "archetype": "SOFTWARE_DIGITAL", "archetype_label": "Software / Plataformas digitales",
        "size_bucket": "Mid", "peer_mode": "FF48 BusSv + SOFTWARE_DIGITAL", "peer_count": 25,
        "cagr_2y": 0.18, "cagr_5y_p25": 0.07, "cagr_5y_p50": 0.11, "cagr_5y_p75": 0.15,
        "path_a1_a5": [0.20, 0.16, 0.11, 0.08, 0.06], "half_life_years": 2.0,
        "terminal_hint": 0.03, "terminal_bear": 0.015, "scale_drag": 0.4, "flags": [],
    }
    h_agree = {**h, "y2_p50": 0.17, "cagr_5y_p50": 0.10, "cagr_5y_p75": 0.14}
    tri_ok = G.assemble({"revenue_ttm_usd": 1.5e9}, bu_ans, cal_agree, h_agree, [], 1.5e9)
    assert tri_ok["discrepancy_2y_pts"] < 0.04
    assert tri_ok["discrepancy_5y_pts"] < 0.02
    assert tri_ok["high_discrepancy"] is False

    # Case B: Genuine 2-year disagreement (BU says ~19% while calibrated & historical say ~6%) -> high discrepancy
    cal_low = {**cal_agree, "cagr_2y": 0.07, "cagr_5y_p50": 0.06, "path_a1_a5": [0.07, 0.07, 0.06, 0.05, 0.05]}
    tri_hi = G.assemble({"revenue_ttm_usd": 1.5e9}, bu_ans, cal_low, h, [], 1.5e9)
    assert tri_hi["discrepancy_2y_pts"] >= 0.10
    assert tri_hi["high_discrepancy"] is True
    assert tri_hi["terminal_anchors"]["bear"] <= tri_hi["terminal_anchors"]["base"] <= tri_hi["terminal_anchors"]["bull"]
    txt = G.prompt_text(tri_hi)
    assert "DISCREPANCIA ALTA" in txt
    assert "Vía 1" in txt and "Vía 2" in txt and "Vía 3" in txt
    assert "Modelo general calibrado" in txt


def test_check_bottom_up_allows_empty_evidence_when_pack_is_empty():
    bu_ans = {
        "year1_growth": 0.08,
        "year2_growth": 0.06,
        "range_y1_y2": {"low": 0.04, "high": 0.10},
        "confidence": "baja",
        "rationale": "Sin hechos disponibles en el paquete.",
        "evidence": [],
    }
    assert G.check_bottom_up(bu_ans, Pack({}, {})) == []
    assert G.check_bottom_up(bu_ans, Pack({}, {"S:revenue_ttm": 100.0}))


def test_calibrated_growth_model_loads_v1_coefficients_and_feeds_mechanical_scenarios():
    cfg = GM.load_config()
    assert cfg["version"] == "1.1.0"
    assert "y1" in cfg["calibrated_quantile_model"]["horizons"]
    assert "cagr5" in cfg["calibrated_quantile_model"]["horizons"]
    assert "margin_5y" in cfg["calibrated_quantile_model"]["horizons"]

    hist = {
        fy: GM.AnnualRecord(
            fy=fy, filed=f"{fy + 1}-02-20", revenue=1e9 * (1.18 ** (fy - 2020)),
            gross_profit=0.80 * 1e9 * (1.18 ** (fy - 2020)),
            operating_income=0.30 * 1e9 * (1.18 ** (fy - 2020)),
            rnd=0.18 * 1e9 * (1.18 ** (fy - 2020)),
            ocf=0.32 * 1e9 * (1.18 ** (fy - 2020)),
            capex=0.05 * 1e9 * (1.18 ** (fy - 2020)),
            da=0.03 * 1e9 * (1.18 ** (fy - 2020)),
            sbc=0.04 * 1e9 * (1.18 ** (fy - 2020)),
            total_assets=1.1e9 * (1.18 ** (fy - 2020)),
            cash_and_st=0.3e9 * (1.18 ** (fy - 2020)),
            equity=0.7e9 * (1.18 ** (fy - 2020)),
            total_debt=0.1e9 * (1.18 ** (fy - 2020)),
            deferred_revenue=0.15 * 1e9 * (1.18 ** (fy - 2020)),
        )
        for fy in range(2020, 2026)
    }
    gdp_ctx = {"gdp_usd": 30e12, "gdp_g1": 0.05, "gdp_g3": 0.05, "gdp_g5": 0.05}
    ev = GM.evaluate_company_growth("0000111111", "7372", hist, 2025, [], gdp_ctx=gdp_ctx)
    cal = GM.predict_calibrated_growth(ev, gdp_ctx=gdp_ctx, recent_2q_yoy=0.19)
    assert cal["source"] == "calibrated_quantile_v1"
    assert cal["cagr_5y_p25"] < cal["cagr_5y_p50"] < cal["cagr_5y_p75"]
    assert cal["margin_5y_p25"] < cal["margin_5y_p50"] < cal["margin_5y_p75"]
    assert cal["margin_terminal"] is not None
    assert cal["margin_terminal_bear"] <= cal["margin_terminal"] <= cal["margin_terminal_bull"]
    assert len(cal["path_a1_a5"]) == 5

    b = V.Base(revenue=2.3e9, margin=0.23, net_debt=-2e8, shares=1e8, price=80.0, as_of="2025-12-31")
    pol = V.Policy(discount_rate=0.10, terminal_growth=0.025, explicit_years=5, fade_years=5)
    sc = N.mechanical_scenarios(lim=None, b=b, pol=pol, calibrated=cal)
    assert sc is not None
    assert sc["bear"]["revenue_growth"] == pytest.approx(cal["cagr_5y_p25"], abs=1e-4)
    assert sc["base"]["revenue_growth"] == pytest.approx(cal["cagr_5y_p50"], abs=1e-4)
    assert sc["bull"]["revenue_growth"] == pytest.approx(cal["cagr_5y_p75"], abs=1e-4)
    assert sc["bear"]["fcf_margin"] == pytest.approx(cal["margin_5y_p25"], abs=1e-4)
    assert sc["base"]["fcf_margin"] == pytest.approx(cal["margin_5y_p50"], abs=1e-4)
    assert sc["bull"]["fcf_margin"] == pytest.approx(cal["margin_5y_p75"], abs=1e-4)
    assert sc["base"]["margin_terminal"] == pytest.approx(cal["margin_terminal"], abs=1e-4)
    assert sc["base"]["evidence"] == ["growth_model:p50"]
    assert "terminal_growth" in sc["base"]

    # End-to-end compute() threads margin_terminal to Year 10 cash flow
    res = N.compute(sc, b, pol)
    base_rows = res["scenarios"]["base"]["rows"]
    assert base_rows[4]["margin"] == pytest.approx(sc["base"]["fcf_margin"], abs=1e-4)
    assert base_rows[9]["margin"] == pytest.approx(sc["base"]["margin_terminal"], abs=1e-4)


def test_calibrated_margin_model_separates_capex_investment_from_cyclical_peak():
    gdp_ctx = {"gdp_usd": 30e12, "gdp_g1": 0.05, "gdp_g3": 0.05, "gdp_g5": 0.05}
    # 1. Heavy expansion CapEx compounder (like META): reported FCF-SBC depressed to ~11%, maintenance ~36%
    capex_hist = {
        fy: GM.AnnualRecord(
            fy=fy, filed=f"{fy + 1}-02-20", revenue=100e9 * (1.16 ** (fy - 2020)),
            gross_profit=0.80 * 100e9 * (1.16 ** (fy - 2020)),
            operating_income=0.40 * 100e9 * (1.16 ** (fy - 2020)),
            rnd=0.22 * 100e9 * (1.16 ** (fy - 2020)),
            ocf=0.52 * 100e9 * (1.16 ** (fy - 2020)),
            capex=(0.33 if fy == 2025 else 0.18) * 100e9 * (1.16 ** (fy - 2020)),
            da=0.08 * 100e9 * (1.16 ** (fy - 2020)),
            sbc=0.08 * 100e9 * (1.16 ** (fy - 2020)),
            total_assets=1.4 * 100e9 * (1.16 ** (fy - 2020)),
            cash_and_st=0.3 * 100e9 * (1.16 ** (fy - 2020)),
            equity=0.9 * 100e9 * (1.16 ** (fy - 2020)),
            total_debt=0.15 * 100e9 * (1.16 ** (fy - 2020)),
        )
        for fy in range(2020, 2026)
    }
    ev_cap = GM.evaluate_company_growth("CAP1", "7370", capex_hist, 2025, [], gdp_ctx=gdp_ctx)
    cal_cap = GM.predict_calibrated_growth(ev_cap, gdp_ctx=gdp_ctx)
    # Year-5 calibrated margin recovers well above today's CapEx-depressed 11%
    assert cal_cap["fcf_sbc_margin_now"] == pytest.approx(0.11, abs=0.01)
    assert cal_cap["margin_5y_p50"] > cal_cap["fcf_sbc_margin_now"] + 0.10

    # 2. Cyclical industrial at margin peak (like MLI): current 18% vs 5y median 7%
    cyc_hist = {}
    for fy, om, fm in [(2020, 0.08, 0.06), (2021, 0.10, 0.07), (2022, 0.11, 0.08), (2023, 0.09, 0.06), (2024, 0.10, 0.07), (2025, 0.24, 0.18)]:
        r = 3e9 * (1.05 ** (fy - 2020))
        cyc_hist[fy] = GM.AnnualRecord(
            fy=fy, filed=f"{fy + 1}-02-20", revenue=r, gross_profit=(om + 0.10) * r,
            operating_income=om * r, ocf=(fm + 0.04) * r, capex=0.03 * r, da=0.03 * r, sbc=0.01 * r,
            total_assets=0.9 * r, cash_and_st=0.1 * r, equity=0.5 * r, total_debt=0.1 * r,
        )
    ev_cyc = GM.evaluate_company_growth("CYC1", "3351", cyc_hist, 2025, [], gdp_ctx=gdp_ctx)
    cal_cyc = GM.predict_calibrated_growth(ev_cyc, gdp_ctx=gdp_ctx)
    # Year-5 calibrated margin reverts meaningfully below the cyclical peak
    assert cal_cyc["cycle_peak"] is True
    assert cal_cyc["margin_5y_p50"] < cal_cyc["fcf_sbc_margin_now"] - 0.03
