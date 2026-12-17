"""Each aggregate of an annual series against a value worked out by hand (src/scoring/aggregate.py)."""
import math

import pytest

from src.scoring import aggregate as A
from src.scoring.quality import curve, percentile

REC = {"period_weights": [0.5, 0.3, 0.2], "transition_weights": [0.4, 0.3, 0.2, 0.1],
       "cagr_span_weights": [[3, 0.5], [4, 0.3], [5, 0.2]], "drawdown_decay_per_year": 0.1, "drawdown_min_factor": 0.5}


def series(*values, first_year=2020):
    """Fiscal years ending on 31 December, oldest first in the call, latest first as the catalog gives them."""
    rows = [(first_year + i, f"{first_year + i}-12-31", v) for i, v in enumerate(values)]
    return list(reversed(rows))


def test_recency_mean_and_volatility_weigh_the_latest_years_most():
    # weights of the last three years, oldest first: 0.2, 0.3, 0.5
    assert A.recency_mean(series(10.0, 20.0, 30.0), REC)[0] == pytest.approx(23.0)
    assert A.recency_mean(series(5.0, 10.0, 20.0, 30.0), REC)[0] == pytest.approx(23.0)        # older years ignored
    assert A.recency_mean(series(10.0, None, 30.0), REC)[0] == pytest.approx(17.0 / 0.7)      # renormalized
    assert A.recency_cv(series(10.0, 20.0, 30.0), REC)[0] == pytest.approx(math.sqrt(61.0) / 23.0)
    assert A.recency_cv(series(30.0), REC)[0] is None


def test_recency_slope_in_points_per_year():
    # weighted least squares on x = 0, 1, 2 with weights 0.2, 0.3, 0.5: slope 0.0087 / 0.61 per year
    value, _ = A.recency_slope(series(0.40, 0.42, 0.43), REC, scale=100)
    assert value == pytest.approx(100 * 0.0087 / 0.61)


def test_blended_cagr_leaves_out_spans_without_a_positive_start():
    ten_pct = series(100.0, 110.0, 121.0, 133.1, 146.41, 161.051)
    assert A.cagr_blend(ten_pct, REC)[0] == pytest.approx(0.10, abs=3e-4)    # spans of 3, 4 and 5 years by dates
    loss_start = series(-5.0, 110.0, 121.0, 133.1, 146.41, 161.051)
    value, note = A.cagr_blend(loss_start, REC)
    assert value == pytest.approx(0.10, abs=3e-4) and note == "spans 3y,4y"
    assert A.cagr_blend(series(100.0, -1.0), REC)[0] is None


def test_share_of_growth_years_mean_change_and_growth_volatility():
    # up, down, up with weights 0.2, 0.3, 0.4 (oldest first)
    assert A.growth_share(series(100.0, 110.0, 105.0, 120.0), REC)[0] == pytest.approx(0.6 / 0.9)
    # share count -2 %, then -1/98, weights 0.3 and 0.4
    assert A.mean_change(series(100.0, 98.0, 97.0), REC)[0] == pytest.approx((0.3 * -0.02 + 0.4 * (97 / 98 - 1)) / 0.7)
    assert A.change_std(series(100.0, 110.0, 121.0, 121.0), REC)[0] == pytest.approx(math.sqrt(0.02 / 9))
    assert A.change_std(series(100.0, 110.0, 121.0), REC)[0] is None                       # fewer than 3 changes


def test_drawdown_loses_weight_with_its_age():
    # the fall from 120 to 90 (25 %) is one year old: x 0.9
    assert A.decayed_drawdown(series(100.0, 120.0, 90.0, 130.0), REC)[0] == pytest.approx(0.225)
    assert A.decayed_drawdown(series(100.0, 110.0, 120.0), REC)[0] == 0.0
    old = series(100.0, 50.0, 60.0, 70.0, 80.0, 90.0, 95.0, 99.0)                            # 7 years ago: floor 0.5
    assert A.decayed_drawdown(old, REC)[0] == pytest.approx(0.25)


def test_incremental_return_on_the_capital_added():
    nopat = series(10.0, 12.0, 15.0, 16.0)
    capital = series(100.0, 110.0, 125.0, 130.0)
    # gains 2, 3, 1 over capital added 10, 15, 5 with weights 0.2, 0.3, 0.4: 1.7 / 8.5
    value, _ = A.incremental(nopat, REC, base=capital, transitions=3, min_transitions=2, min_base_growth=0.02)
    assert value == pytest.approx(0.2)
    flat = series(100.0, 100.5, 101.0, 101.0)
    assert A.incremental(nopat, REC, base=flat, transitions=3, min_transitions=2, min_base_growth=0.02)[0] is None


def test_curves_are_flat_beyond_their_ends_and_percentiles_count_ties_half():
    pts = [[0.0, 0.0], [0.1, 50.0], [0.3, 100.0]]
    assert [curve(x, pts) for x in (-1.0, 0.05, 0.2, 5.0)] == [0.0, 25.0, 75.0, 100.0]
    assert percentile(5.0, [1.0, 5.0, 5.0, 9.0]) == 50.0
    assert percentile(0.0, [1.0, 5.0]) == 0.0 and percentile(10.0, [1.0, 5.0]) == 100.0
