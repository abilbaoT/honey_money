"""Step 5 closure tests: division safety, accredited -100% total losses, zero-base windows,
interior gaps, recovery-from-zero anomalies, benchmark/rf validity, and zero NaN/inf in JSON."""
from __future__ import annotations

import json
import math
import warnings

import numpy as np
import pytest

from src.study import compare as C


def _independent_rolling(nav: list[float], bench: list[float], w: int):
    """Independent reference implementation in pure Python (no NumPy division shortcuts)."""
    n = len(nav)
    if n <= w:
        return 0, None, None, None
    yrs = w / 52.0
    beats = []
    excess = []
    for i in range(n - w):
        seg_n = nav[i:i + w + 1]
        seg_b = bench[i:i + w + 1]
        if any((not math.isfinite(x)) or x < 0 for x in seg_n) or any((not math.isfinite(x)) or x < 0 for x in seg_b):
            continue
        if seg_n[0] <= 0 or seg_b[0] <= 0:
            continue
        # Reject unverified recovery from zero inside the window
        if any(seg_n[k] == 0 and seg_n[k + 1] > 0 for k in range(w)):
            continue
        s_ret = seg_n[-1] / seg_n[0]
        b_ret = seg_b[-1] / seg_b[0]
        s_pow = (s_ret ** (1.0 / yrs)) if s_ret > 0 else 0.0
        b_pow = (b_ret ** (1.0 / yrs)) if b_ret > 0 else 0.0
        beats.append(1.0 if s_ret > b_ret else 0.0)
        excess.append(s_pow - b_pow)
    if not beats:
        return 0, None, None, None
    excess_s = sorted(excess)
    mid = len(excess_s) // 2
    med = excess_s[mid] if len(excess_s) % 2 == 1 else 0.5 * (excess_s[mid - 1] + excess_s[mid])
    return len(beats), sum(beats) / len(beats), med, excess_s[0]


def test_total_loss_1_0_is_counted_and_1_0_0_has_zero_warnings():
    """With constant positive bench and w=1: [1, 0] is an accredited -100% loss (NOT dropped);
    [1, 0, 0] counts [1->0] as -100% and excludes [0->0] as zero_initial_base without RuntimeWarning."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        r1 = C.rolling_beat_stats(np.array([1.0, 0.0]), np.array([1.0, 1.0]), 1)
        r2 = C.rolling_beat_stats(np.array([1.0, 0.0, 0.0]), np.array([1.0, 1.0, 1.0]), 1)

    assert r1["windows"] == 1 and r1["total_loss_windows"] == 1
    assert r1["beat_rate"] == 0.0
    assert r1["median_excess_cagr"] == pytest.approx(-1.0)
    assert r1["min_excess_cagr"] == pytest.approx(-1.0)
    assert r1["excluded"] == 0

    assert r2["considered"] == 2 and r2["windows"] == 1 and r2["excluded"] == 1
    assert r2["total_loss_windows"] == 1
    assert r2["exclusion_causes"]["zero_initial_base"] == 1
    assert r2["beat_rate"] == 0.0
    assert r2["median_excess_cagr"] == pytest.approx(-1.0)
    json.dumps([r1, r2], allow_nan=False)


def test_story7_like_ruin_curve_no_warnings_and_matches_independent_calc():
    """Simulates a 777-week curve that ruins to 0.0 at week 320 and stays 0.0 (exact story7 pattern)."""
    n = 777
    nav = np.ones(n, dtype=float)
    nav[:320] = np.linspace(1.0, 0.1, 320)
    nav[320:] = 0.0
    bench = np.linspace(1.0, 4.0, n)

    for w in (52, 156, 260):
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            res = C.rolling_beat_stats(nav, bench, w)
        exp_n, exp_beat, exp_med, exp_min = _independent_rolling(nav.tolist(), bench.tolist(), w)
        assert res["windows"] == exp_n
        assert res["total_loss_windows"] == w  # w windows start before idx 320 and end at/after 320
        assert res["exclusion_causes"]["zero_initial_base"] == (n - w) - 320
        assert res["beat_rate"] == pytest.approx(exp_beat)
        assert res["median_excess_cagr"] == pytest.approx(exp_med)
        assert res["min_excess_cagr"] == pytest.approx(exp_min)
        json.dumps(res, allow_nan=False)


def test_normal_curve_tie_recovery_from_zero_gaps_and_short_series():
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        # Normal positive curve vs independent calculation
        nav = np.linspace(1.0, 3.0, 120)
        bench = np.linspace(1.0, 2.0, 120)
        r_norm = C.rolling_beat_stats(nav, bench, 52)
        exp_n, exp_beat, exp_med, exp_min = _independent_rolling(nav.tolist(), bench.tolist(), 52)
        assert r_norm["windows"] == exp_n == 68 and r_norm["excluded"] == 0
        assert r_norm["beat_rate"] == pytest.approx(exp_beat)
        assert r_norm["median_excess_cagr"] == pytest.approx(exp_med)
        assert r_norm["min_excess_cagr"] == pytest.approx(exp_min)

        # Tie: identical curves -> beat_rate = 0.0, excess = 0.0
        r_tie = C.rolling_beat_stats(bench, bench, 52)
        assert r_tie["windows"] == 68 and r_tie["beat_rate"] == 0.0
        assert r_tie["median_excess_cagr"] == pytest.approx(0.0)

        # Recovery from zero without inflows -> excluded (both zero-start and spanning)
        r_rec = C.rolling_beat_stats(np.array([1.0, 0.0, 0.5, 0.8]), np.array([1.0, 1.0, 1.0, 1.0]), 2)
        assert r_rec["windows"] == 0 and r_rec["excluded"] == 2
        assert r_rec["exclusion_causes"].get("recovery_from_zero", 0) >= 1

        # Missing price (NaN) interior gap -> excludes affected windows cleanly
        nav_gap = np.array([1.0, 1.1, np.nan, 1.3, 1.4])
        b_ok = np.array([1.0, 1.05, 1.1, 1.15, 1.2])
        r_gap = C.rolling_beat_stats(nav_gap, b_ok, 1)
        assert r_gap["windows"] == 2 and r_gap["excluded"] == 2
        assert r_gap["exclusion_causes"].get("nonfinite_or_negative_nav", 0) == 2

        # Too short
        r_short = C.rolling_beat_stats(np.array([1.0, 1.1]), np.array([1.0, 1.0]), 52)
        assert r_short["windows"] == 0 and r_short["beat_rate"] is None

        # Invalid benchmark (zero / NaN)
        r_bad_b = C.rolling_beat_stats(np.array([1.0, 1.2, 1.4]), np.array([0.0, 1.0, np.nan]), 1)
        assert r_bad_b["windows"] == 0 and r_bad_b["excluded"] == 2
        assert r_bad_b["exclusion_causes"].get("invalid_benchmark", 0) == 2

        # equity_metrics with zero in nav and rf_adj emits zero RuntimeWarning and no NaN/inf
        fridays = [f"2020-01-{d:02d}" for d in range(1, 11)]
        nav_e = np.array([1.0, 0.8, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        rf_e = np.array([1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0])
        spy_e = np.linspace(1.0, 1.2, 10)
        em = C.equity_metrics(nav_e, fridays, {"SPY": spy_e}, rf_e, ["SPY"], [1], [2020])
        json.dumps(em, allow_nan=False)
