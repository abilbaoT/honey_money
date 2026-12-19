"""Unit tests for the empirical growth-model study engine (`src/study/growth_study.py`)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.deep import growth_model as gm
from src.study import growth_study as gs


def test_gdp_release_and_revision_change_only_subsequent_cutoffs(tmp_path):
    source = tmp_path / "fred_GDP.csv"
    source.write_text("date,value,realtime_start\n"
                      "2021-01-01,100,2021-04-29\n"
                      "2021-01-01,150,2023-03-02\n"
                      "2021-04-01,200,2021-07-30\n")
    vintages = gs._read_gdp_vintages(source)
    assert not gs._gdp_as_of(vintages, "2021-04-28")
    assert gs._gdp_as_of(vintages, "2021-04-29") == {2021: 100e9}
    assert gs._gdp_as_of(vintages, "2021-07-30") == {2021: 150e9}
    assert gs._gdp_as_of(vintages, "2023-03-02") == {2021: 175e9}


def test_future_gdp_cannot_change_input_anchor_or_organic_growth():
    rows = pd.DataFrame([dict(fy=2021, gdp_g1_pit=0.03, gdp_g5_pit=0.04, g1=0.10,
                              estimated_organic_g1=0.09, scale_drag=0.4, archetype="GENERAL_MIXED")])
    a = gs._enrich_features_and_gdp(rows, {2016: 100, 2020: 105, 2021: 110, 2022: 125})
    b = gs._enrich_features_and_gdp(rows, {2016: 100, 2020: 105, 2021: 150, 2022: 180})
    assert a.gdp_fwd_cagr_1.iloc[0] != b.gdp_fwd_cagr_1.iloc[0]
    assert a.gdp_anchor_pit.equals(b.gdp_anchor_pit)
    assert a.organic_g1_vs_gdp.equals(b.organic_g1_vs_gdp)
    assert pd.isna(a.gdp_fwd_cagr_5.iloc[0])


def test_sec_pit_preserves_actual_52_53_week_periods_and_excludes_late_facts():
    def annual(start, end, filed, val):
        return dict(form="10-K", start=start, end=end, filed=filed, val=val)

    rows = [annual("2020-12-27", "2022-01-01", "2022-03-01", 100e6),
            annual("2022-01-02", "2022-12-31", "2023-06-30", 125e6),
            annual("2022-01-02", "2022-12-31", "2023-07-01", 150e6),
            annual("2023-01-01", "2023-12-30", "2024-07-01", 175e6)]
    facts = {"us-gaap": {"Sales": {"units": {"USD": rows}}}}
    snapshots = gs._annual_snapshots(facts, {"revenue": ["Sales"]}, 2021, 2023)
    hist, period = snapshots[2022]
    assert hist[2022].revenue / hist[2021].revenue == pytest.approx(1.25)
    assert period == ("2022-01-02", "2022-12-31")
    assert 2023 not in snapshots


def test_june_close_is_observable_next_june_and_february_in_the_same_year():
    def snapshot(start, end, filed):
        rows = [dict(form="10-K", start=start, end=end, filed=filed, val=125e6)]
        facts = {"us-gaap": {"Sales": {"units": {"USD": rows}}}}
        return gs._annual_snapshots(facts, {"revenue": ["Sales"]}, 2021, 2023)

    assert list(snapshot("2021-07-01", "2022-06-30", "2022-08-25")) == [2022]
    assert list(snapshot("2022-02-01", "2023-01-31", "2023-03-21")) == [2022]
    assert list(snapshot("2022-03-01", "2023-02-28", "2023-04-19")) == [2022]


def test_temporal_validation_purges_unpublished_training_targets():
    panel = pd.DataFrame({"fy": [2011, 2012, 2013, 2016, 2017, 2018]})
    train, test = gs._temporal_split(panel, train_max_fy=2016, horizon=5)
    assert train.fy.tolist() == [2011, 2012]
    assert test.fy.tolist() == [2017, 2018]


def test_matching_uses_the_reported_close_not_a_colliding_fiscal_label():
    # Two consecutive 52-week periods can both be labelled FY2014.
    assert gs._matches_horizon("2014-03-01", "2015-02-28", 1, 21)
    assert gs._matches_horizon("2022-01-01", "2022-12-31", 1, 21)
    assert not gs._matches_horizon("2017-03-31", "2017-12-31", 1, 21)


def test_quantile_irls_recovers_median_and_interquartile_bounds():
    rng = np.random.default_rng(42)
    n = 600
    X = rng.normal(0.0, 1.0, size=(n, 3))
    noise = rng.normal(0.0, 0.05, size=n)
    # Add heavy right-tail outliers (like biotech spikes) to confirm robustness
    outliers = rng.random(n) < 0.04
    noise[outliers] += 0.60
    y = 0.06 + 0.04 * X[:, 0] - 0.02 * X[:, 1] + 0.015 * X[:, 2] + noise

    b50, c50 = gs.fit_quantile_irls(X, y, tau=0.50, l2=5.0)
    b25, c25 = gs.fit_quantile_irls(X, y, tau=0.25, l2=5.0)
    b75, c75 = gs.fit_quantile_irls(X, y, tau=0.75, l2=5.0)

    assert b50 == pytest.approx(0.06, abs=0.015)
    assert c50[0] == pytest.approx(0.04, abs=0.01)
    assert c50[1] == pytest.approx(-0.02, abs=0.01)

    p25 = b25 + X @ c25
    p50 = b50 + X @ c50
    p75 = b75 + X @ c75
    assert np.mean(p25 < p50) > 0.98
    assert np.mean(p50 < p75) > 0.98
    cov = float(np.mean((y >= p25) & (y <= p75)))
    assert 0.42 <= cov <= 0.58


def test_fast_economic_peers_matches_reference_growth_model():
    cfg = gm.load_config()
    peers = [
        gm.PeerPoint(
            cik=f"C{i}",
            sic4="7372" if i < 15 else "3312",
            ff48="BusSv" if i < 15 else "Steel",
            revenue=(0.5 + i * 0.4) * 1e9,
            archetype="SOFTWARE_DIGITAL" if i < 15 else "INDUSTRIAL_CYCLICAL",
            gross_margin=0.75 + (i % 5) * 0.02 if i < 15 else 0.22 + (i % 5) * 0.02,
            capex_to_rev=0.04 if i < 15 else 0.07,
            rnd_to_rev=0.16 if i < 15 else 0.01,
            asset_turnover=0.7 if i < 15 else 1.1,
            rev_vol_5y=0.06 if i < 15 else 0.18,
            g1=0.14 if i < 15 else 0.04,
            g3=0.12 if i < 15 else 0.03,
            g5=0.10 if i < 15 else 0.04,
        )
        for i in range(30)
    ]
    pidx = gs._build_year_peer_index(peers, cfg)
    fast = gs._fast_economic_peers(0, pidx, cfg)
    ref = gm.build_economic_peers(peers[0], peers, cfg=cfg)

    assert fast["peer_count"] == ref["peer_count"]
    assert fast["peer_median_g3"] == pytest.approx(ref["peer_median_g3"], abs=1e-6)
    assert fast["peer_median_gm"] == pytest.approx(ref["peer_median_gm"], abs=1e-6)
    assert fast["sec_sector_reliability"]["reliable"] == ref["sec_sector_reliability"]["reliable"]


def test_evaluate_horizon_runs_end_to_end_on_synthetic_panel():
    rng = np.random.default_rng(7)
    rows = []
    archs = ["SOFTWARE_DIGITAL", "ASSET_LIGHT_BRAND_PLATFORM", "INDUSTRIAL_CYCLICAL"]
    for fy in range(2009, 2021):
        for i in range(80):
            g1 = float(rng.normal(0.10, 0.12))
            g3 = float(0.6 * g1 + rng.normal(0.03, 0.05))
            rev = float(10 ** rng.uniform(8.0, 10.8))
            rtg = rev / 25e12
            arch = archs[i % len(archs)]
            reinv = float(rng.normal(0.08, 0.05))
            ma3 = float(abs(rng.normal(0.04, 0.05)))
            c5 = 0.03 + 0.25 * g1 + 0.20 * reinv - 0.15 * ma3 - 0.015 * np.log10(rev / 1e9) + float(rng.normal(0.0, 0.05))
            row = {col: 0.0 for col in (*gs.NUMERIC_FEATURES, *gs.MARGIN_FEATURES)}
            row.update({
                "cik": f"C{i:04d}", "fy": fy, "sic4": "7372", "ff48": "BusSv",
                "archetype": arch, "revenue_usd": rev, "log10_revenue": np.log10(rev),
                "rev_to_gdp": rtg, "log_rev_to_gdp": np.log10(rtg),
                "g1": g1, "g3": g3, "estimated_organic_g1": g1 - 0.4 * ma3,
                "fundamental_growth": reinv, "ma_intensity_3y": ma3,
                "operating_margin": 0.18, "scale_drag": 0.4, "long_run_anchor": 0.05,
                "peer_median_g3": 0.07, "prior_cagr_5y": 0.06 + 0.3 * g1,
                "legacy_scurve_cagr5": 0.05 + 0.2 * g1,
                "actual_cagr5": c5,
            })
            rows.append(row)
    df = gs._enrich_features_and_gdp(pd.DataFrame(rows), {y: 20e12 * (1.045 ** (y - 2010)) for y in range(2005, 2027)})
    ev = gs._evaluate_horizon(df, "actual_cagr5", horizon=5, train_max_fy=2016)
    assert ev["n_train"] > 200
    assert ev["n_test"] > 200
    assert "M1_quantile_global" in ev["scores"]
    assert "M1_excess_vs_real_gdp" in ev["scores"]
    assert "M3_structural_calibrated" in ev["scores"]
    # Calibrated M1 must beat naive g1 extrapolation by a wide margin on synthetic OOS
    assert ev["scores"]["M1_quantile_global"]["mae"] < ev["scores"]["B0_naive_g1"]["mae"]
    cov = ev["scores"]["M1_quantile_global"]["cov_iqr"]
    assert 0.35 <= cov <= 0.65


def test_solve_coherent_path_is_monotonic_and_matches_cagr5():
    # Normal decaying high-growth case
    coh = gs.solve_coherent_path(y1_hat=0.26, cagr5_hat=0.16, anchor=0.05)
    p = coh["path_a1_a5"]
    assert len(p) == 5
    assert p[0] > p[1] > p[2] > p[3] > p[4] > 0.05
    assert coh["cagr_5y"] == pytest.approx(0.16, abs=0.002)
    assert coh["half_life_years"] is not None and coh["half_life_years"] > 0.5

    # Artificial inversion guard: if y1_hat < cagr5_hat while both > anchor, corrects cleanly without inverting
    inv = gs.solve_coherent_path(y1_hat=0.08, cagr5_hat=0.12, anchor=0.05)
    assert inv["path_a1_a5"][0] >= inv["path_a1_a5"][-1]
    assert inv["cagr_5y"] == pytest.approx(0.12, abs=0.002)


def test_evaluate_margin_horizon_beats_frozen_margin_on_synthetic_panel():
    rng = np.random.default_rng(19)
    rows = []
    archs = ["SOFTWARE_DIGITAL", "INDUSTRIAL_CYCLICAL"]
    for fy in range(2009, 2021):
        for i in range(90):
            arch = archs[i % 2]
            maint = float(rng.normal(0.24 if arch == "SOFTWARE_DIGITAL" else 0.11, 0.06))
            exp_capex = float(abs(rng.normal(0.05, 0.05)))
            cyc_dev = float(rng.normal(0.0, 0.05))
            fcf_now = maint - exp_capex + cyc_dev
            m_future = 0.70 * maint + 0.15 * fcf_now - 0.35 * cyc_dev + float(rng.normal(0.0, 0.03))
            row = {col: 0.0 for col in (*gs.NUMERIC_FEATURES, *gs.MARGIN_FEATURES)}
            row.update({
                "cik": f"M{i:04d}", "fy": fy, "sic4": "7372", "ff48": "BusSv",
                "archetype": arch, "revenue_usd": 2e9, "log10_revenue": 9.3,
                "rev_to_gdp": 8e-5, "log_rev_to_gdp": -4.1,
                "g1": 0.10, "g3": 0.09, "estimated_organic_g1": 0.10,
                "gross_margin": 0.72 if arch == "SOFTWARE_DIGITAL" else 0.30,
                "operating_margin": maint + 0.04, "nopat_margin": maint,
                "econ_roic": 0.25 if arch == "SOFTWARE_DIGITAL" else 0.14,
                "fcf_sbc_margin": fcf_now, "maintenance_fcf_sbc_margin": maint,
                "fcf_sbc_margin_5y_med": maint, "fcf_sbc_margin_vs_5y_med": fcf_now - maint,
                "op_margin_vs_5y_med": cyc_dev, "capex_to_da": 1.0 + exp_capex * 10.0,
                "cycle_peak": 1.0 if cyc_dev > 0.04 else 0.0,
                "peer_median_fcf_sbc_margin": 0.20 if arch == "SOFTWARE_DIGITAL" else 0.10,
                "actual_m_avg35": m_future,
            })
            rows.append(row)
    df = gs._enrich_features_and_gdp(pd.DataFrame(rows), {y: 20e12 * (1.045 ** (y - 2010)) for y in range(2005, 2027)})
    ev = gs._evaluate_margin_horizon(df, "actual_m_avg35", train_max_fy=2016)
    assert ev["n_train"] > 200
    assert ev["n_test"] > 200
    assert ev["scores"]["M2_margin_by_archetype"]["mae"] < ev["scores"]["B0_frozen_current_margin"]["mae"]
    assert ev["scores"]["M2_margin_by_archetype"]["r2"] > ev["scores"]["B0_frozen_current_margin"]["r2"]
