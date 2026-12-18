"""Unit tests for `src/study/exit_study.py` (fundamental deterioration state & rule evaluation)."""
from __future__ import annotations

import pytest

from src.study import exit_study as ES


def _rec(
    d: str,
    period_end: str,
    rev: float,
    gm: float = 0.65,
    om: float = 0.25,
    pre_rnd_om: float = 0.35,
    fcf_m: float = 0.20,
    maint_m: float = 0.22,
    roic: float = 0.25,
    pace: float = 0.16,
    peer_g1: float = 0.10,
    g3: float = 0.15,
    cal_g25: float = 0.08,
    cal_g50: float = 0.14,
    cal_m25: float = 0.16,
    cal_m50: float = 0.22,
    iv_10: float = 100.0,
    wc_bloat: float = 0.02,
    dilution: float = 0.01,
    nd_ebit: float = 0.5,
    runway: float | None = None,
) -> dict:
    return {
        "d": d, "period_end": period_end, "rev_ttm": rev,
        "rev_ttm_yoy": pace, "recent_2q_yoy": pace, "pace_now": pace, "g3": g3,
        "decel_2q_vs_g3": pace - g3, "rev_vs_peer_g1": pace - peer_g1,
        "gm_ttm": gm, "gm_vs_3y": 0.0, "om_ttm": om, "om_yoy_chg": 0.0,
        "pre_rnd_om_ttm": pre_rnd_om, "neg_op_lev": 0.0,
        "fcf_sbc_margin": fcf_m, "maint_fcf_margin": maint_m, "capex_to_da": 1.2,
        "ocf_to_ebit": 1.0, "accruals_ratio": -0.02, "wc_bloat": wc_bloat,
        "def_rev_spread": 0.02, "net_debt_to_ebit": nd_ebit, "net_debt_to_ebitda": nd_ebit,
        "dilution_yoy": dilution, "sbc_to_gp": 0.06, "cash_runway_m": runway,
        "debt_funded_payout": 0.2, "econ_roic": roic, "roiic_3y": roic,
        "defensive_ma": 0.0, "archetype": "SOFTWARE_DIGITAL",
        "cal_cagr5_p25": cal_g25, "cal_cagr5_p50": cal_g50, "cal_cagr5_p75": cal_g50 + 0.06,
        "cal_m5_p25": cal_m25, "cal_m5_p50": cal_m50, "cal_m5_p75": cal_m50 + 0.06,
        "cal_mt_base": cal_m50, "iv_9": iv_10 * 1.15, "iv_10": iv_10, "iv_11": iv_10 * 0.88,
    }


def test_capex_expansion_does_not_trigger_capex_safe_compounder_exit():
    entry = _rec("2024-02-01", "2023-12-31", 100e9, fcf_m=0.28, maint_m=0.35, pace=0.18, peer_g1=0.10, iv_10=100.0)
    # Heavy AI CapEx depresses reported FCF-SBC to 12%, but revenue grows +19% and maintenance margin stays 36%!
    cur = _rec("2025-02-01", "2024-12-31", 119e9, fcf_m=0.12, maint_m=0.36, pace=0.19, peer_g1=0.10, iv_10=108.0)
    st = ES.compute_filing_state(entry, cur, 82.0, 80.0, True, 82.0, 60.0, "iv_10")
    assert st["below_bear_maint"] is False
    assert ES._eval_rule_on_filing("CMP_XCONF_1Q", st, {}) is None
    assert ES._eval_rule_on_filing("CMP_HYBRID_CAL_XCONF", st, {}) is None


def test_real_compounder_deterioration_triggers_cross_confirmation_and_iv_drop():
    entry = _rec("2023-02-01", "2022-12-31", 10e9, gm=0.70, maint_m=0.25, roic=0.28, pace=0.20, peer_g1=0.12, iv_10=100.0)
    # Demand stalls vs peers AND gross/maint margin + IV collapse
    cur = _rec("2024-02-01", "2023-12-31", 10.1e9, gm=0.66, maint_m=0.19, roic=0.18, pace=0.01, peer_g1=0.10, iv_10=65.0)
    st = ES.compute_filing_state(entry, cur, 84.0, 66.0, True, 78.0, 60.0, "iv_10")
    assert st["below_bear_maint"] is True
    assert st["delta_cal_iv"] == pytest.approx(-0.35, abs=1e-4)
    assert ES._eval_rule_on_filing("CMP_XCONF_1Q", st, {}) == "cmp_xconf_1q"
    assert ES._eval_rule_on_filing("CAL_IV_DROP_25", st, {}) == "cal_iv_25"


def test_small_cap_fatal_survival_and_agile_exit_trigger_immediately():
    entry = _rec("2023-02-01", "2022-12-31", 200e6, gm=0.60, pre_rnd_om=0.20, pace=0.28, peer_g1=0.12, iv_10=20.0)
    # Cash runway drops below 18 months
    cur_burn = _rec("2023-08-01", "2023-06-30", 230e6, pace=0.22, runway=14.0, iv_10=18.0)
    st_b = ES.compute_filing_state(entry, cur_burn, 75.0, 65.0, True, 76.0, 55.0, "iv_11")
    assert ES._eval_rule_on_filing("SC_XCONF_AGILE_1Q", st_b, {}) == "sc_fatal_survival"

    # Persistence rule S2_2Q requires 2 consecutive filings
    streaks: dict = {}
    st_s2 = {"s2_broken": True, "combined_below_75": True}
    assert ES._eval_rule_on_filing("S2_2Q", st_s2, streaks) is None
    assert ES._eval_rule_on_filing("S2_2Q", st_s2, streaks) == "s2_2q"


def test_cached_agile_timelines_are_never_read_against_other_snapshots(tmp_path, monkeypatch):
    """Timelines are keyed by position: when the snapshots are rebuilt (other prices, --rebuild) the cache
    must not hand company A's fundamentals to company B. Reproduced with the study of 16/12: 2.400 -> 2.360
    snapshots after re-downloading prices moved Small Caps from 19,1 % to 17,3 %."""
    import pickle

    import pytest

    from src.screening.config.settings import settings
    from src.study import exit_study as ES

    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path)
    (tmp_path / "study").mkdir()
    ds = {"tag": "t", "scored": {"ciks": ["0000000001", "0000000002"], "strategies": {}}}
    cache = tmp_path / "study" / "exit_study_timelines_t_v2.pkl"
    timelines = {1: (["2020-01-03"], [{"d": "2020-01-03"}])}
    cache.write_bytes(pickle.dumps({"ciks": {1: "0000000002"}, "timelines": timelines}))
    assert ES.load_or_build_timelines(ds) == timelines

    class Rebuilt(Exception):
        pass

    def _rebuild(*_a, **_k):
        raise Rebuilt

    monkeypatch.setattr(ES, "_load_peer_pools_by_fy", _rebuild)
    ds["scored"]["ciks"] = ["0000000002", "0000000003"]          # same positions, other companies
    with pytest.raises(Rebuilt):
        ES.load_or_build_timelines(ds)
