"""Behavioral tests for `federales study compare` (weekly scoring, DEEP --no-llm, simulator, PME, reports)."""
import json
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest

from src.deep import base_rates as BR
from src.deep import signals as S
from src.scoring import valuation as V
from src.screening.config.settings import settings
from src.study import compare as C
from src.study import compare_report as CR
from src.study import panel as P
from src.study import prices as PX
from src.study import weekly as W


def test_implied_return_vector_matches_scalar():
    cases = [
        (100.0, 1500.0, 0.12),
        (50.0, 200.0, 0.25),
        (80.0, 8000.0, 0.05),
        (100.0, 100.0, 0.30),     # hits 100 % cap
        (100.0, 1200.0, -0.10),    # negative growth clamped to 0
        (-10.0, 500.0, 0.15),      # negative cash -> NaN
        (10.0, 0.0, 0.15),         # zero EV -> NaN
        (10.0, -50.0, 0.15),       # negative EV -> NaN
    ]
    cash = np.array([x[0] for x in cases])
    ev = np.array([x[1] for x in cases])
    g = np.array([x[2] for x in cases])
    vec = W.implied_return_vector(cash, ev, g, terminal_growth=0.025, fade_years=10, max_growth=0.25)
    for i, (ci, ei, gi) in enumerate(cases):
        ref = V.implied_return(ci, ei, gi, terminal_growth=0.025, fade_years=10, max_growth=0.25)
        if ref is None:
            assert np.isnan(vec[i])
        else:
            assert vec[i] == pytest.approx(ref, abs=1e-12)


def test_rolling_sma_and_weekly_arrays():
    vals = np.array([1.0, 2.0, 3.0, 4.0, 5.0, np.nan, 7.0, 8.0, 9.0])
    sm = PX.rolling_sma(vals, 3)
    assert np.isnan(sm[0]) and np.isnan(sm[1])
    assert sm[2] == pytest.approx(2.0)
    assert sm[4] == pytest.approx(4.0)
    assert np.isnan(sm[5]) and np.isnan(sm[6]) and np.isnan(sm[7])
    assert sm[8] == pytest.approx(8.0)

    df = pd.DataFrame({
        "date": pd.to_datetime(["2020-01-03", "2020-01-10", "2020-01-16"]),
        "ticker": ["AAA", "AAA", "AAA"],
        "close": [10.0, 12.0, 15.0],
        "adj": [10.0, 12.0, 15.0],
        "split": [0.0, 2.0, 0.0],
    })
    px = PX.Prices(df)
    arr = PX.weekly_arrays(px, "AAA", ["2020-01-03", "2020-01-10", "2020-01-17", "2020-02-07"], max_gap_days=7)
    assert arr is not None
    # On 2020-01-03 a 2:1 split happens later on 2020-01-10 -> traded close = 10 * 2 = 20
    assert arr["traded"][0] == pytest.approx(20.0)
    assert arr["close"][0] == pytest.approx(10.0)
    assert arr["traded"][1] == pytest.approx(12.0)
    # 2020-01-17 picks Thursday 2020-01-16 (gap 1 day <= 7)
    assert arr["close"][2] == pytest.approx(15.0)
    # 2020-02-07 is > 7 days stale -> NaN
    assert np.isnan(arr["close"][3])


def test_passes_no_llm_rules():
    rules = [
        {"max_critical_reds": 1, "min_strengths": 3},
        {"max_critical_reds": 0, "min_strengths": 2},
    ]
    assert S.passes_no_llm({"critical_reds": 0, "strengths_met": 2}, rules) is True
    assert S.passes_no_llm({"critical_reds": 0, "strengths_met": 1}, rules) is False
    assert S.passes_no_llm({"critical_reds": 1, "strengths_met": 2}, rules) is False
    assert S.passes_no_llm({"critical_reds": 1, "strengths_met": 3}, rules) is True
    assert S.passes_no_llm({"critical_reds": 2, "strengths_met": 5}, rules) is False


def test_lookup_growth_memory_is_strictly_point_in_time():
    tables = {
        "2016-01-01": {
            "growth": {"[0.1, 0.15)": {"values": [0.05, 0.08, 0.10], "n": 40, "stopped": 0.1}},
            "growth_sized": {},
        },
        "2022-01-01": {
            "growth": {"[0.1, 0.15)": {"values": [0.20, 0.25, 0.30], "n": 80, "stopped": 0.05}},
            "growth_sized": {},
        },
    }
    assert BR.lookup_growth_memory(tables, "2014-06-01", 0.12, 5e9) is None
    d17 = BR.lookup_growth_memory(tables, "2017-05-01", 0.12, 5e9)
    assert d17 is not None and d17["cutoff"] == "2016-01-01" and d17["values"] == [0.05, 0.08, 0.10]
    d23 = BR.lookup_growth_memory(tables, "2023-01-01", 0.12, 5e9)
    assert d23 is not None and d23["cutoff"] == "2022-01-01" and d23["values"] == [0.20, 0.25, 0.30]


def _synthetic_dataset(
    n_w: int,
    tickers: List[str],
    adj_map: Dict[str, np.ndarray],
    close_map: Dict[str, np.ndarray],
    sma_map: Dict[str, np.ndarray],
    q_mat: np.ndarray,
    v_mat: np.ndarray,
    c_mat: np.ndarray,
    flags: np.ndarray,
    cooldown: int = 4,
    max_pos: int = 10,
    pos_size: float = 0.10,
    max_new: int = 3,
) -> Dict[str, Any]:
    _, fridays = W.build_fridays("2020-01-03", "2025-12-31")
    fridays = fridays[:n_w]
    px_weekly = {}
    for tk in tickers:
        px_weekly[tk] = {
            "adj": adj_map[tk],
            "close": close_map[tk],
            "traded": close_map[tk],
            "sma": sma_map[tk],
        }
    cands = []
    for w in range(n_w):
        cw = []
        for i in range(len(tickers)):
            if (flags[i, w] & 7) == 7 and np.isfinite(c_mat[i, w]) and c_mat[i, w] >= 85.0:
                cw.append((float(c_mat[i, w]), i))
        cw.sort(key=lambda x: (-x[0], tickers[x[1]]))
        cands.append(cw)
    cfg = {
        "entry": {
            "thresholds": [90, 85],
            "max_new_per_week": max_new,
            "deep_no_llm_rules": [
                {"max_critical_reds": 1, "min_strengths": 3},
                {"max_critical_reds": 0, "min_strengths": 2},
            ],
        },
        "exit": {
            "fast_combined_below": 75.0,
            "deep_critical_reds_from": 2,
            "valuation_expensive_below": 20.0,
            "cooldown_weeks": cooldown,
        },
        "portfolio": {
            "initial_capital": 1.0,
            "position_size": pos_size,
            "max_positions": max_pos,
        },
    }
    return {
        "cfg": cfg,
        "study_fridays": fridays,
        "sma_offset": 0,
        "strategies": {"value-investing": {"strategy_id": "VALUE_INVESTING", "selection": {"min_quality": 70}}},
        "profiles": {"value-investing": {"version": "1.0"}},
        "px_weekly": px_weekly,
        "bench_adj": {"SPY": np.linspace(100.0, 120.0, n_w)},
        "scored": {
            "tickers": tickers,
            "ciks": [f"{i+1:010d}" for i in range(len(tickers))],
            "names": [f"Company {t}" for t in tickers],
            "sics": ["7372"] * len(tickers),
            "strategies": {
                "value-investing": {
                    "quality": q_mat,
                    "valuation": v_mat,
                    "combined": c_mat,
                    "flags": flags,
                    "shares": np.ones((len(tickers), n_w)),
                    "net_debt": np.zeros((len(tickers), n_w)),
                    "candidates": cands,
                    "uni_indices": [list(range(len(tickers))) for _ in range(n_w)],
                    "business_model": ["asset_light"] * len(tickers),
                }
            },
        },
    }


def test_two_keys_exit_and_cooldown():
    n_w = 12
    # Stock AAA: enters w=0 (combined=92).
    # w=1: cheap (val=60) and BELOW SMA -> must HOLD.
    # w=2: expensive (val=15) and ABOVE SMA -> must HOLD.
    # w=3: expensive (val=15) and BELOW SMA -> MUST EXIT (two keys!).
    # w=4..6: combined=95 again -> BLOCKED by cooldown (4 weeks: exits at 3, allowed at 7).
    # w=7: re-enters!
    close = np.array([100, 90, 110, 95, 100, 100, 100, 100, 105, 110, 110, 110], dtype=float)
    sma = np.array([95, 100, 100, 100, 95, 95, 95, 95, 95, 95, 95, 95], dtype=float)
    q = np.full((1, n_w), 92.0, dtype=np.float32)
    v = np.array([[80, 60, 15, 15, 95, 95, 95, 95, 80, 80, 80, 80]], dtype=np.float32)
    c = np.array([[92, 85, 80, 80, 95, 95, 95, 95, 88, 88, 88, 88]], dtype=np.float32)
    flags = np.full((1, n_w), 7, dtype=np.uint8)
    ds = _synthetic_dataset(n_w, ["AAA"], {"AAA": close}, {"AAA": close}, {"AAA": sma}, q, v, c, flags, cooldown=4)
    cash = np.ones(n_w)

    res = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_combined", cash, 20.0, cost_bps=0.0)
    assert len(res["trades"]) == 2
    t0, t1 = res["trades"][0], res["trades"][1]
    assert t0["entry_week"] == 0 and t0["exit_week"] == 3
    assert t0["exit_reason"] == "dos_llaves_precio_40s"
    assert t1["entry_week"] == 7 and t1["open"] is True


def test_escalon1_combined_vs_quality_and_escalon3_deep_filing_only():
    n_w = 8
    px = np.array([100, 110, 120, 130, 140, 150, 160, 170], dtype=float)
    sma = np.full(n_w, 90.0)  # always above SMA -> two keys never fires
    q = np.full((1, n_w), 92.0, dtype=np.float32)
    v = np.array([[80, 15, 15, 15, 15, 15, 15, 15]], dtype=np.float32)
    c = np.array([[92, 65, 65, 65, 65, 65, 65, 65]], dtype=np.float32)
    flags = np.full((1, n_w), 7, dtype=np.uint8)
    flags[0, 5] |= 8  # new 10-Q arrives ONLY at week 5
    ds = _synthetic_dataset(n_w, ["AAA"], {"AAA": px}, {"AAA": px}, {"AAA": sma}, q, v, c, flags, cooldown=10)
    cash = np.ones(n_w)

    # Escalón 1 (combined < 75): exits immediately at week 1
    r_fast = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_combined", cash, 20.0, cost_bps=0.0)
    assert r_fast["trades"][0]["exit_week"] == 1
    assert r_fast["trades"][0]["exit_reason"] == "deterioro_fast"

    # Sensitivity (quality/mandate): stays held all the way to the end!
    r_qual = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_quality", cash, 20.0, cost_bps=0.0)
    assert r_qual["trades"][0]["open"] is True and r_qual["trades"][0]["gross_return"] == pytest.approx(0.70)

    # Escalón 3 (DEEP exit only on new filing): enters at w=0 (0 reds, 3 strengths); at w=5 gets 2 reds -> exits at w=5
    calls = []

    def fake_deep(ci: int, w: int) -> Dict[str, Any]:
        calls.append(w)
        if w == 0:
            return {"critical_reds": 0, "strengths_met": 3}
        return {"critical_reds": 2, "strengths_met": 2}

    r_deep = C.simulate_portfolio(ds, "value-investing", 90, True, "deep", cash, 20.0, cost_bps=0.0, deep_fn=fake_deep)
    assert calls == [0, 5]
    assert r_deep["trades"][0]["exit_week"] == 5
    assert r_deep["trades"][0]["exit_reason"] == "deterioro_deep"


def test_survivorship_stress_monotonic_and_trim_sensitivity():
    n_w = 10
    px = np.array([100, 120, 150, 200, 250, 260, 270, 280, 290, 300], dtype=float)
    sma = np.full(n_w, 50.0)
    q = np.full((1, n_w), 92.0, dtype=np.float32)
    v = np.full((1, n_w), 88.0, dtype=np.float32)
    c = np.full((1, n_w), 91.0, dtype=np.float32)
    flags = np.full((1, n_w), 7, dtype=np.uint8)
    ds = _synthetic_dataset(n_w, ["AAA"], {"AAA": px}, {"AAA": px}, {"AAA": sma}, q, v, c, flags)
    cash = np.ones(n_w)

    # Winner trim triggers when 10 % slot grows above 15 % (> 1.59x on flat cash)
    r_trim = C.simulate_portfolio(
        ds, "value-investing", 90, False, "fast_combined", cash, 20.0, cost_bps=15.0,
        trim_trigger=0.15, trim_target=0.10,
    )
    assert r_trim["ops"]["total_trims"] >= 1

    # Delisted candidate enters at week 0 alongside AAA and exits at week 4
    delist = [{
        "cik": "9999999999", "name": "Dead Co", "entry_week": 0, "entry_date": ds["study_fridays"][0],
        "exit_week": 4, "exit_date": ds["study_fridays"][4], "combined": 93.0, "quality": 93.0,
        "valuation": 93.0, "deep_critical_reds": 0, "deep_strengths_met": 3, "deep_passed": True,
    }]
    r0 = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_combined", cash, 20.0, 15.0,
                              delisted_inject=delist, delisted_stress_return=0.0)
    r50 = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_combined", cash, 20.0, 15.0,
                               delisted_inject=delist, delisted_stress_return=-0.5)
    r100 = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_combined", cash, 20.0, 15.0,
                                delisted_inject=delist, delisted_stress_return=-1.0)
    assert r0["ops"]["delisted_entered"] == 1
    assert r0["nav"][-1] > r50["nav"][-1] > r100["nav"][-1]
    # Exact ~5 % and ~10 % NAV drop from a 10 % slot losing 50 % and 100 %
    assert (r0["nav"][-1] - r100["nav"][-1]) == pytest.approx(0.10 * (1 - 0.0015), abs=0.002)


def test_pme_and_top_k_groups_by_cik_and_combine_sleeves():
    bench = {"SPY": np.array([100.0, 110.0, 120.0, 130.0])}
    trades = [
        {"ticker": "BIG", "cik": "0001", "name": "Big", "entry_week": 0, "exit_week": 1, "hold_weeks": 1, "net_return": 1.0, "open": False},
        {"ticker": "BIG", "cik": "0001", "name": "Big", "entry_week": 1, "exit_week": 2, "hold_weeks": 1, "net_return": 0.8, "open": False},
        {"ticker": "MID", "cik": "0002", "name": "Mid", "entry_week": 0, "exit_week": 2, "hold_weeks": 2, "net_return": 0.2, "open": False},
        {"ticker": "LOW", "cik": "0003", "name": "Low", "entry_week": 0, "exit_week": 3, "hold_weeks": 3, "net_return": -0.1, "open": False},
    ]
    blk = C._pme_block(trades, bench, ["SPY"], top_k=1)
    assert blk["n_trades"] == 4 and blk["unique_companies"] == 3
    # Dropping top 1 CIK ("0001") removes BOTH of its trades -> 2 trades remain!
    assert blk["top_k_excluded"]["remaining_trades"] == 2
    assert blk["top_k_excluded"]["dropped"][0]["cik"] == "0001"

    fridays = ["2020-01-03", "2020-01-10", "2020-02-07"]
    sleeves = {"a": np.array([1.0, 2.0, 2.0]), "b": np.array([1.0, 1.0, 1.0])}
    tw = [{"a": 0.5, "b": 0.5}] * 3
    comb = C.combine_sleeves(sleeves, fridays, tw, rebalance_cost_bps=0.0)
    assert comb[-1] == pytest.approx(1.5)


def test_strategy_comparison_config_is_valid():
    cfg = P.load_config("strategy_comparison")
    assert cfg["study_id"] == "strategy_comparison"
    assert cfg["version"] == "1.4.0"
    assert "sobreajuste" in cfg["period"]["calibration_note"].lower()
    from src.deep.signals import passes_no_llm
    rules = cfg["entry"]["deep_no_llm_rules"]
    veto = ["bought_growth", "gross_margin_falling", "structural_slowdown"]
    # 1 benign red (e.g. dilution) passes even with strict 3-lethal veto
    assert passes_no_llm({"critical_reds": 1, "strengths_met": 0, "critical_red_names": ["dilution"]}, rules, veto_any_red=veto) is True
    # 1 lethal red is blocked at entry when veto_any_red is active, yet passes without it
    bad = {"critical_reds": 1, "strengths_met": 5, "critical_red_names": ["gross_margin_falling"]}
    assert passes_no_llm(bad, rules) is True
    assert passes_no_llm(bad, rules, veto_any_red=veto) is False
    assert cfg["benchmarks"]["cash_etf"] == "BIL"
    assert cfg["entry"]["thresholds"] == [90, 85, 80]
    assert cfg["entry"]["deep_no_llm_rules"] == [{"max_critical_reds": 1, "min_strengths": 0}]
    assert cfg["exit"]["valuation_expensive_below"] == 20.0
    assert cfg["exit"]["valuation_expensive_sensitivity"] == 25.0
    assert cfg["exit"]["valuation_basis"] == "profitable"
    assert set(cfg["exit"]["sma_weeks_available"]) >= {20, 30, 40, 50, 100}
    assert sum(cfg["combined"]["fixed_weights"].values()) == pytest.approx(1.0)
    assert sum(cfg["combined"]["equal_weights"].values()) == pytest.approx(1.0)


def test_vprof_sma_window_and_deep_persistence_exit():
    n_w = 10
    close = np.array([100, 95, 95, 95, 95, 95, 95, 95, 95, 95], dtype=float)
    sma40 = np.full(n_w, 90.0)   # close never below SMA40
    sma50 = np.array([90, 90, 100, 100, 100, 100, 100, 100, 100, 100], dtype=float)  # below SMA50 from w=2
    q = np.full((1, n_w), 90.0, dtype=np.float32)
    v_all = np.full((1, n_w), 60.0, dtype=np.float32)   # looks cheap in full universe
    v_prof = np.array([[60, 60, 30, 30, 60, 60, 60, 60, 60, 60]], dtype=np.float32)  # expensive among profitable at w=2
    c = np.full((1, n_w), 88.0, dtype=np.float32)
    c[0, 0] = 92.0
    flags = np.full((1, n_w), 7, dtype=np.uint8)
    for fw in (1, 2, 4, 6):
        flags[0, fw] |= 8
    ds = _synthetic_dataset(n_w, ["AAA"], {"AAA": close}, {"AAA": close}, {"AAA": sma40}, q, v_all, c, flags, cooldown=10)
    ds["px_weekly"]["AAA"]["smas"] = {40: sma40, 50: sma50}
    ds["scored"]["strategies"]["value-investing"]["valuation_profitable"] = v_prof
    cash = np.ones(n_w)

    # With val_basis="all" stays open; with val_basis="profitable" + sma_weeks=50 exits at w=2
    r_all = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_quality", cash, 35.0, 0.0, sma_weeks=50, val_basis="all")
    assert r_all["trades"][0]["open"] is True
    r_vp = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_quality", cash, 35.0, 0.0, sma_weeks=50, val_basis="profitable")
    assert r_vp["trades"][0]["exit_week"] == 2 and r_vp["trades"][0]["exit_reason"] == "dos_llaves_precio_50s"
    # val_expensive_below <= 0 disables two-keys exit
    r_off = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_quality", cash, 0.0, 0.0, sma_weeks=50, val_basis="profitable")
    assert r_off["trades"][0]["open"] is True

    # deep_persist_2: filing w=1 -> 1 red (streak=1), w=2 -> 0 red (reset!), w=4 -> 1 red (streak=1), w=6 -> 1 red (streak=2 -> EXIT!)
    reds_by_w = {1: 1, 2: 0, 4: 1, 6: 1}
    r_p2 = C.simulate_portfolio(
        ds, "value-investing", 90, False, "deep_persist_2", cash, 0.0, 0.0,
        deep_fn=lambda ci, w: {"critical_reds": reds_by_w.get(w, 0), "strengths_met": 0},
    )
    assert r_p2["trades"][0]["exit_week"] == 6 and r_p2["trades"][0]["exit_reason"] == "deterioro_deep_1rx2q"


@pytest.mark.local_data
def test_snapshot_materialization_matches_live_decide_and_score():
    """Verify materialized snapshot inputs match direct `Company` + `decide()` on real companyfacts.zip."""
    if not settings.FACTS_ZIP_PATH.is_file():
        pytest.skip("companyfacts.zip not present")
    from src.financials.catalog import Company
    from src.financials.config import param
    from src.financials.facts import extract
    from src.screening.filter import decide
    from src.strategy import load as load_strategy
    import zipfile

    cik = "0000320193"  # Apple Inc.
    with zipfile.ZipFile(settings.FACTS_ZIP_PATH) as z:
        data = json.loads(z.read(f"CIK{cik}.json"))
    cutoff = "2024-06-28"
    price = 210.62
    strats = {k: load_strategy(k) for k in ("value-investing", "mid-large", "small")}
    specs = {k: W._spec_no_mcap(s) for k, s in strats.items()}
    pk = {k: W._classify_strategy_inputs(s)[1] for k, s in strats.items()}
    snap = W._snapshot_at(data, cik, "AAPL", "Apple Inc.", "3571", cutoff, True,
                          specs, pk, int(param("fallback_market_cap_max_age_days")))
    assert snap is not None
    facts = extract(data, cutoff, cik)
    from src.deep.config import strategy_profile
    raw_gaap = (data.get("facts") or {}).get("us-gaap") or {}
    mkt = {"price": price, "shares": snap["sh"], "net_debt": snap["nd"]}
    for sid in ("VALUE_INVESTING", "MID_LARGE_COMPOUNDER", "SMALL_CAP_ASYMMETRY"):
        prof = strategy_profile(sid)
        dr = S.evaluate_no_llm(
            cf=facts, raw_us_gaap=raw_gaap, ticker="AAPL", cutoff=cutoff, profile=prof,
            market=mkt, business_model="asset_light",
            growth_dist_fn=lambda c, g, r: {"values": [0.02, 0.05, 0.10, 0.15, 0.25], "bucket": "test"},
        )
        assert dr["strengths_total"] == 5 and dr["critical_reds"] >= 0
    c_direct = Company(facts, {"price": price, "price_effective_at": cutoff, "classes_included": ["AAPL"]}, "AAPL", cutoff)
    for skey, spec in specs.items():
        d_ref = decide(c_direct, "3571", spec, "Apple Inc.")
        assert d_ref["universe"] is (skey in snap["st"])
        if not d_ref["universe"]:
            continue
        assert snap["st"][skey]["passed"] == d_ref["passed"]
        mc, mat_in = W.materialize_inputs(snap, skey, price, pk[skey])
        assert mc == pytest.approx(c_direct.value("market_cap"), rel=1e-9)
        for ik, (ref_v, ref_st, _) in d_ref["inputs"].items():
            mv, mst, _ = mat_in[ik]
            assert mst == ref_st, f"{skey}.{ik}: status {mst} != {ref_st}"
            if ref_v is None:
                assert mv is None
            elif isinstance(ref_v, (int, float)):
                assert mv == pytest.approx(ref_v, rel=1e-9, abs=1e-12), f"{skey}.{ik}: {mv} != {ref_v}"


def test_public_table_only_reports_the_two_reference_thresholds():
    template = dict(a1={"cagr": 0.01}, a2={"cagr": 0.02}, automatic_threshold=85, mean_exposure=0.5,
                    mean_positions=5, cash_only_weeks=1, trades=[{"ticker": "PRIVATE"}])
    strategy = dict(meta={"label": "Sample"}, exit_policy={"threshold": 80},
                    policy_by_threshold={str(t): dict(template, threshold=t) for t in (80, 85, 90)})
    results = dict(meta=dict(study_id="sample", study_version="1", start_date="2020-01-03",
                             end_date="2020-01-10", weeks=2), strategies={"sample": strategy})
    for lang, label in [("es", "Automática"), ("en", "Automatic")]:
        table = CR.guide_table(results, lang)
        assert f"{label} ≥ 85" in table and "≥ 80" in table
        assert "≥ 90" not in table and "PRIVATE" not in table


def test_report_writers_generate_md_and_html(tmp_path: Path):
    m = {
        "years": 1.0, "start_date": "2024-01-05", "end_date": "2024-01-19",
        "total_return": 0.12, "cagr": 0.12, "volatility": 0.15, "sharpe": 0.6, "sortino": 0.9,
        "max_drawdown": -0.05, "mdd_peak_date": "2024-01-05", "mdd_trough_date": "2024-01-12",
        "mdd_recovery_date": "2024-01-19", "mdd_recovery_weeks": 2, "longest_underwater_weeks": 1,
        "alpha": {"SPY": 0.02, "RSP": 0.03, "IEF": 0.05}, "bench_cagr": {"SPY": 0.10},
        "rolling": {"SPY": {"3y": {"beat_rate": 0.7}, "5y": {"beat_rate": 0.8}}},
        "calendar_years": {"2024": 0.12}, "stress_years": {"2018": None, "2020": None, "2022": None},
    }
    eb = {
        "id": "e3_deep_full", "num": 3, "label": "3. FAST + DEEP completo",
        "a1": m, "a2": m,
        "ops": {"avg_positions": 5.0, "avg_cash_pct": 0.5, "pct_weeks_empty": 0.0, "pct_weeks_full": 0.0,
                "buys_per_year": 2.0, "sells_per_year": 1.0, "annual_turnover": 0.2,
                "avg_hold_weeks": 52.0, "median_hold_weeks": 52.0, "exit_reasons": {"abierta_al_cierre": 2},
                "deep_entry_checked": 4, "deep_entry_rejected": 1},
        "pme": {"n_trades": 2, "unique_companies": 2, "mean_return": 0.15, "median_return": 0.15,
                "benchmarks": {"SPY": {"hit_rate": 1.0, "mean_excess": 0.05, "median_excess": 0.05, "pme": 1.05, "annualized_excess_pme": 0.05}},
                "top_k_excluded": {"dropped": [], "remaining_trades": 0, "benchmarks": {}}},
        "fixed_horizons": {"1y": {"n_trades": 0}, "3y": {"n_trades": 0}, "5y": {"n_trades": 0}},
        "sensitivities": {},
        "survivorship": {"primary_count": 0, "primary_healthy_proxy": 0, "primary_distressed_proxy": 0,
                         "primary_unknown_proxy": 0, "quality_only_count": 0, "primary_list": [], "stress": {}},
        "series": {"a1_nav": [1.0, 1.05, 1.12], "a2_nav": [1.0, 1.05, 1.12],
                   "a1_dd": [0.0, -0.02, 0.0], "a2_dd": [0.0, -0.02, 0.0],
                   "cash_weight": [0.5, 0.5, 0.5], "npos": [5, 5, 5]},
    }
    esc_map = {"e1_fast": eb, "e2_deep_entry": eb, "e3_deep_full": eb}
    comb_v = {"label": "Pesos fijos", "metrics": m, "subperiod_2024_plus": m, "nav": [1.0, 1.05, 1.12], "dd": [0.0, -0.02, 0.0]}
    comb_m = {"fixed_40_40_20": comb_v, "equal_33_33_33": comb_v, "macro_bands": comb_v}
    res = {
        "meta": {
            "study_id": "strategy_comparison", "study_version": "1.0.0", "deep_config_version": "1.0",
            "macro_config_version": "2.0.0", "code_commit": "abc1234", "generated_at": "2026-12-04T00:00:00Z",
            "start_date": "2024-01-05", "end_date": "2024-01-19", "weeks": 3, "years": 0.04,
            "calibration_note": "Nota de prueba.", "counts": {"listed_with_prices": 10, "listed_with_snaps": 10,
                                                              "delisted_scanned": 2, "delisted_with_snaps": 1},
            "parameters": {"thresholds": [90, 85], "primary_threshold": 90, "max_new_per_week": 3,
                           "fast_combined_below": 75.0, "deep_critical_reds_from": 2,
                           "valuation_expensive_below": 20.0, "valuation_expensive_sensitivity": 25.0,
                           "sma_weeks": 40, "cooldown_weeks": 13, "position_size": 0.10, "max_positions": 10,
                           "trim_trigger": 0.15, "trim_target": 0.10, "cash_etf": "BIL", "cash_etf_alt": "SHY",
                           "rebalance_cost_bps": 15.0, "macro_full_subperiod_start": "2024-01-05"},
            "excluded_signals": [],
        },
        "fridays": ["2024-01-05", "2024-01-12", "2024-01-19"],
        "benchmarks": {
            "SPY": {"label": "S&P 500", "metrics": m, "subperiod_2024_plus": m},
            "RSP": {"label": "RSP", "metrics": m, "subperiod_2024_plus": m},
            "IEF": {"label": "IEF", "metrics": m, "subperiod_2024_plus": m},
        },
        "benchmark_series": {"SPY": [1.0, 1.02, 1.05], "RSP": [1.0, 1.01, 1.04], "IEF": [1.0, 1.0, 1.01]},
        "strategies": {
            "value-investing": {
                "meta": {"key": "value-investing", "label": "Value Investing", "cost_bps": 15,
                         "primary_benchmark": "IEF", "extra_benchmarks": []},
                "strategy_id": "VALUE_INVESTING", "strategy_version": "2.2.0", "deep_version": "1.4.0",
                "min_quality": 70, "quality_exponent": 0.65, "benchmarks": ["SPY", "RSP", "IEF"],
                "thresholds": {"90": esc_map, "85": esc_map},
            }
        },
        "combined": {
            "90": {k: {"a1": comb_m, "a2": comb_m} for k in esc_map},
            "85": {k: {"a1": comb_m, "a2": comb_m} for k in esc_map},
        },
        "macro": {"version": "2.0.0", "coverage": {"us10y": {"rows": 100, "start": "2020-01-01", "end": "2024-01-19"}},
                  "months_evaluated": 1, "months_with_oas": 1, "avg_weights_all": {"value-investing": 1.0},
                  "avg_weights_full_subperiod": {"value-investing": 1.0}, "monthly_log": []},
    }
    md_p = tmp_path / "report.md"
    html_p = tmp_path / "report.html"
    CR.write_markdown(res, md_p)
    CR.write_html(res, html_p)
    md_txt = md_p.read_text(encoding="utf-8")
    assert "no constituye asesoramiento financiero" in md_txt
    assert "sobreajuste" in md_txt.lower()
    assert "VALUE_INVESTING" in md_txt
    html_txt = html_p.read_text(encoding="utf-8")
    assert html_p.is_file() and "echarts" in html_txt and "sobreajuste" in html_txt.lower()


def test_two_step_overextension_exit_accounting():
    # Enters at w=0 (100), hits step1 (< SMA30s) at w=2 (120 -> sells 50%), hits step2 (< SMA50s) at w=4 (80 -> sells remaining 50%)
    # Weighted gross return should be exactly 0.5 * (120/100) + 0.5 * (80/100) - 1 = 0.0 (0%)
    n_w = 8
    close = np.array([100.0, 110.0, 120.0, 105.0, 80.0, 80.0, 80.0, 80.0], dtype=float)
    sma30 = np.array([90.0, 100.0, 125.0, 110.0, 95.0, 95.0, 95.0, 95.0], dtype=float)
    sma50 = np.array([85.0, 90.0, 100.0, 95.0, 90.0, 90.0, 90.0, 90.0], dtype=float)
    q = np.full((1, n_w), 90.0, dtype=np.float32)
    v_prof = np.array([[60, 60, 25, 25, 25, 60, 60, 60]], dtype=np.float32)
    c = np.full((1, n_w), 88.0, dtype=np.float32)
    c[0, 0] = 92.0
    flags = np.full((1, n_w), 7, dtype=np.uint8)
    ds = _synthetic_dataset(n_w, ["AAA"], {"AAA": close}, {"AAA": close}, {"AAA": sma50}, q, v_prof, c, flags, cooldown=10)
    ds["px_weekly"]["AAA"]["smas"] = {30: sma30, 50: sma50}
    ds["scored"]["strategies"]["value-investing"]["valuation_profitable"] = v_prof
    cash = np.ones(n_w)

    res = C.simulate_portfolio(
        ds, "value-investing", 90, False, "fast_quality", cash, 35.0, 0.0,
        sma_weeks=50, val_basis="profitable",
        step1_sma_weeks=30, overextension_exit_split=(0.50, 0.50),
    )
    assert res["ops"]["exit_reasons"].get("sobreext_esc1_30s") == 1
    assert res["ops"]["exit_reasons"].get("dos_llaves_2esc_30s_50s") == 1
    assert len(res["trades"]) == 1
    tr = res["trades"][0]
    assert tr["exit_week"] == 4
    assert tr["exit_reason"] == "dos_llaves_2esc_30s_50s"
    assert tr["gross_return"] == pytest.approx(0.0, abs=1e-9)
    assert tr["net_return"] == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize("entry,quality,exit_week", [(80, 62, 1), (80, 61.99, 1), (80, 62.01, 2), (70, 59, 15)])
def test_financial_periods_and_immediate_drop_without_filing(entry, quality, exit_week):
    n = 18
    px = {"A": np.full(n, 100.)}
    q = np.full((1, n), 59.)
    q[0, :2] = [entry, quality]
    flags = np.full((1, n), 7, dtype=np.uint8)
    flags[0, [2, 3, 15]] |= 8
    ds = _synthetic_dataset(n, ["A"], px, px, px, q, np.full_like(q, 90), np.full_like(q, 91), flags)
    ds["strategies"]["value-investing"]["selection"]["min_quality"] = 60
    q4 = dict(period_end="2019-12-31", filed="2020-01-14", form="10-K", accn="a")
    ds["scored"]["strategies"]["value-investing"]["filings"] = {
        (0, 2): q4, (0, 3): dict(q4, filed="2020-01-21", form="10-K/A", accn="b"),
        (0, 15): dict(period_end="2020-03-31", filed="2020-04-15", form="10-Q", accn="c"),
    }
    result = C.simulate_portfolio(ds, "value-investing", 90, False, "fast_quality", np.ones(n),
                                  0, 0, deterioration_persist_filings=2, quality_drop_from_entry=18)
    assert result["trades"][0]["exit_week"] == exit_week


def test_weekly_cache_tag_distinguishes_threshold_and_version():
    cfg1 = {"version": "1.2.0", "period": {"reference_date": "2026-11-22", "max_filing_age_days": 540}}
    cfg2 = {"version": "1.3.0", "period": {"reference_date": "2026-11-22", "max_filing_age_days": 540}}
    s1 = {"small": {"strategy_version": "4.1.0", "description": "a", "hygiene": {"min_rev": 5e6},
                    "selection": {"auto_threshold": 90, "manual_threshold": 80, "max_auto_companies": 10}}}
    s2 = {"small": {"strategy_version": "4.2.0", "description": "b", "hygiene": {"min_rev": 5e6},
                    "selection": {"auto_threshold": 80, "manual_threshold": 75, "max_auto_companies": 12}}}
    s3 = {"small": {"strategy_version": "4.2.0", "description": "b", "hygiene": {"min_rev": 10e6},
                    "selection": {"auto_threshold": 80, "manual_threshold": 75, "max_auto_companies": 12}}}
    t1 = W._cache_tag(cfg1, s1, "2012-01-01", "2026-11-22")
    t2 = W._cache_tag(cfg2, s2, "2012-01-01", "2026-11-22")
    t3 = W._cache_tag(cfg2, s3, "2012-01-01", "2026-11-22")
    assert t1 != t2
    assert t1 != t3


def test_future_business_model_cannot_change_a_past_deep_verdict():
    px = {"A": np.full(2, 10.)}
    values = np.full((1, 2), 90.)
    ds = _synthetic_dataset(2, ["A"], px, px, px, values, values, values, np.full((1, 2), 7))
    key = "value-investing"
    ds["ind_timelines"] = {ds["scored"]["ciks"][0]: (["2019-01-01"], [{}], [None])}
    ds["model_timelines"] = {key: [[("2019-01-01", "old"), ("2020-01-10", "new")]]}
    from types import SimpleNamespace
    ds["deep_eval"] = SimpleNamespace(evaluate=lambda **kwargs: kwargs)
    evaluate = W.deep_for_week(ds)
    assert evaluate(key, 0, 0)["business_model"] == "old"
    assert evaluate(key, 0, 1)["business_model"] == "new"


def test_an_empty_week_is_not_the_previous_friday_again():
    df = pd.DataFrame({"ticker": ["A"], "date": pd.to_datetime(["2020-01-03"]),
                       "close": [90.], "adj": [90.], "split": [0.]})
    arrays = PX.weekly_arrays(PX.Prices(df), "A", ["2020-01-03", "2020-01-10"])
    assert arrays["traded"][0] == 90 and np.isnan(arrays["traded"][1])


def test_late_filing_does_not_change_friday_or_previous_snapshot(monkeypatch):
    from src.financials import splits
    monkeypatch.setattr(splits, "sec_events", lambda *_: [])
    early = dict(form="10-Q", filed="2026-12-04", accn="a", acceptance_datetime="2026-12-04T20:59:00Z")
    late = dict(early, accn="b", acceptance_datetime="2026-12-04T21:01:00Z")
    data = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [early, late]}}}}}
    adjusted = W.available_facts(data)
    assert [v["filed"] for v in adjusted["facts"]["us-gaap"]["Assets"]["units"]["USD"]] == [
        "2026-12-04", "2026-12-05"]
    assert late["filed"] == "2026-12-04"
    events, last = W._filing_events(adjusted, "1", "2026-12-01", "2026-12-04", {"10-Q"})
    assert events == [("2026-12-04", True)] and last == "2026-12-04"



def test_a_missing_primary_benchmark_stops_before_expensive_extraction():
    cfg = {"benchmarks": {"cash_etf": "BIL"}, "strategies": [{"primary_benchmark": "QQQ"}]}
    with pytest.raises(W.MissingPricesError, match="QQQ"):
        W._require_prices(cfg, {"SPY": np.ones(2), "BIL": np.ones(2)}, 3, offline=True)


def test_yield_rounding_does_not_depend_on_json_key_order():
    yields = {"no_growth": {"weight": .45}, "operating": {"weight": .35}, "economic": {"weight": .2}}
    rows = [{"ticker": str(i), "inputs": {
        "yield:no_growth": ((i + 1) % 24, "OK", ""), "yield:operating": (i, "OK", ""),
        "yield:economic": ((i + 2) % 24, "OK", ""),
    }} for i in range(24)]
    for config in (yields, dict(sorted(yields.items()))):
        val = {"yields": config}
        live = V._yields(rows, val)
        historical, _ = W._yield_tables_for_week(rows, val)
        assert live["0"]["score"] == historical["0"]["score"] == 5.62


@pytest.mark.parametrize("ev", [-24916840, 0, 1])
def test_ev_floor_cannot_create_a_positive_value_or_distort_peers(ev):
    from src.strategy import load

    config = load("small")["valuation"]
    rows = [{"ticker": name, "inputs": {
        "valuation:enterprise_value": (value, "OK", ""), "valuation:market_cap": (70939160, "OK", ""),
        "yield:implied_return": (71219000, "OK", ""), "yield:implied_return:growth": (-.09, "OK", ""),
        "yield:pre_rnd_cash": (None, "NOT_COMPUTABLE", ""),
    }} for name, value in (("MYPS", ev), ("SECOND", 1e9))]
    live = V.score(rows, config, {})["companies"]
    historical, tables = W._yield_tables_for_week(rows, config)
    assert live["MYPS"]["score"] == historical["MYPS"]["score"]
    if ev <= 0:
        assert live["MYPS"]["score"] is None
        assert live["MYPS"]["unavailable_reason"] == "nonpositive_enterprise_value"
        assert len(tables["implied_return"]) == 1
        assert live["SECOND"]["score"] == historical["SECOND"]["score"] == 50
    else:
        assert live["MYPS"]["score"] is not None
        assert len(tables["implied_return"]) == 2


def test_a_study_without_its_daily_prices_stops_instead_of_treating_everything_as_delisted():
    """With the price cache gone, an offline `study compare` found 0 listed companies and went on to
    overwrite results.json; it must stop and say how to recover."""
    import numpy as np
    import pytest

    from src.study import weekly as W

    cfg = {"benchmarks": {"cash_etf": "BIL"}}
    W._require_prices(cfg, {"SPY": np.ones(3), "BIL": np.ones(3)}, 10, offline=True)   # complete: no error
    with pytest.raises(W.MissingPricesError, match="SPY, BIL"):
        W._require_prices(cfg, {}, 0, offline=True)
    with pytest.raises(W.MissingPricesError, match="--offline"):
        W._require_prices(cfg, {"SPY": np.ones(3), "BIL": np.ones(3)}, 0, offline=True)
