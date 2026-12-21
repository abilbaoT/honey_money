"""DCF, reverse DCF and comparison metric with hand-checked cases."""
import pytest

from src.deep import valuation as V

POL = V.Policy(discount_rate=0.09, terminal_growth=0.025, explicit_years=5, fade_years=5)


def test_zero_growth_constant_margin_is_a_perpetuity():
    p = V.Policy(0.10, 0.0, 5, 5)
    base = V.Base(revenue=1000, margin=0.1, net_debt=0, shares=10, price=10)
    # cash flow 100 forever at 10 % = 1000
    assert V.enterprise_value(base, 0.0, 0.1, p) == pytest.approx(1000, rel=1e-9)
    assert V.value_per_share(base, 0.0, 0.1, p) == pytest.approx(100, rel=1e-9)


def test_net_debt_reduces_equity():
    base = V.Base(revenue=1000, margin=0.1, net_debt=200, shares=10, price=10)
    no_debt = V.Base(revenue=1000, margin=0.1, net_debt=0, shares=10, price=10)
    assert V.value_per_share(no_debt, 0.05, 0.1, POL) - V.value_per_share(base, 0.05, 0.1, POL) == pytest.approx(20)


def test_projection_moves_margin_and_fades_growth():
    base = V.Base(revenue=100, margin=0.10, net_debt=0, shares=1, price=1)
    rows = V.project(base, 0.10, 0.20, POL)
    assert rows[4]["margin"] == pytest.approx(0.20)
    assert rows[0]["margin"] == pytest.approx(0.12)
    assert rows[9]["growth"] == pytest.approx(0.025)
    assert rows[0]["revenue"] == pytest.approx(110)


def test_reverse_dcf_recovers_the_growth_used_to_price():
    base = V.Base(revenue=1000, margin=0.2, net_debt=50, shares=10, price=1)
    for g in (-0.05, 0.0, 0.08, 0.2):
        ev = V.enterprise_value(base, g, base.margin, POL)
        priced = V.Base(revenue=1000, margin=0.2, net_debt=50, shares=10, price=(ev - 50) / 10)
        assert V.reverse_dcf(priced, POL) == pytest.approx(g, abs=1e-6)


def test_reverse_dcf_undefined_with_negative_margin():
    assert V.reverse_dcf(V.Base(1000, -0.1, 0, 10, 50), POL) is None


def test_range_is_ordered():
    base = V.Base(revenue=1000, margin=0.2, net_debt=0, shares=10, price=100)
    r = V.scenario_range(base, 0.05, 0.2, POL, 0.01)
    assert r["low"] < r["mid"] < r["high"]


def test_comparison_metric():
    c = V.comparison({"bear": 80, "base": 120, "bull": 160}, 100, {"bear": 0.25, "base": 0.5, "bull": 0.25})
    assert c["bear_change"] == pytest.approx(-0.2)
    assert c["base_bull_mean_change"] == pytest.approx(0.4)
    assert c["asymmetry"] == pytest.approx(0.2)
    assert c["weighted_value"] == pytest.approx(120)


def test_discount_rate_must_exceed_terminal():
    with pytest.raises(ValueError):
        V.enterprise_value(V.Base(1, 1, 0, 1, 1), 0, 1, V.Policy(0.02, 0.03))


def test_margin_terminal_interpolates_fade_years_and_feeds_implied_return():
    base = V.Base(revenue=100, margin=0.10, net_debt=0, shares=1, price=1)
    rows_flat = V.project(base, 0.10, 0.25, POL)
    rows_term = V.project(base, 0.10, 0.25, POL, margin_terminal=0.15)
    # Years 1-5 identical
    assert rows_term[4]["margin"] == pytest.approx(0.25)
    assert rows_flat[4]["cash_flow"] == pytest.approx(rows_term[4]["cash_flow"])
    # Fade years 6-10 linearly interpolate 0.25 -> 0.15
    assert rows_term[5]["margin"] == pytest.approx(0.23)
    assert rows_term[9]["margin"] == pytest.approx(0.15)
    assert rows_flat[9]["margin"] == pytest.approx(0.25)

    ev_flat = V.enterprise_value(base, 0.10, 0.25, POL)
    ev_term = V.enterprise_value(base, 0.10, 0.25, POL, margin_terminal=0.15)
    assert ev_term < ev_flat

    # Implied return with 6-tuple (margin_terminal) recovers exact policy discount rate
    priced = V.Base(revenue=100, margin=0.10, net_debt=0, shares=1, price=ev_term)
    irr = V.implied_return(priced, {"base": (0.10, 0.25, None, POL.terminal_growth, None, 0.15)}, POL)
    assert irr == pytest.approx(POL.discount_rate, abs=1e-5)

    # Sensitivity with margin_terminal shifts both margin_end and margin_terminal together
    sens = V.sensitivity(base, 0.10, 0.25, POL, {"fcf_margin": 0.02}, margin_terminal=0.15)
    assert len(sens) == 1
    assert sens[0]["up"] == pytest.approx(V.value_per_share(base, 0.10, 0.27, POL, margin_terminal=0.17))
    assert sens[0]["down"] == pytest.approx(V.value_per_share(base, 0.10, 0.23, POL, margin_terminal=0.13))


def test_maximum_acceptable_price_is_the_lower_of_base_low_and_weighted_value():
    """MELI #40: base low 5,046.88 and weighted 4,993.49; every screen must show the same ceiling."""
    assert V.maximum_acceptable_price(5046.88, 4993.486) == pytest.approx(4993.49)
    assert V.maximum_acceptable_price(95.375, 108.87) == pytest.approx(95.38)
    assert V.maximum_acceptable_price(None, 20.0) == pytest.approx(20.0)
    assert V.maximum_acceptable_price(-3.0, None) is None


def test_scenarios_tab_ceiling_matches_the_technical_bridge():
    from src.ui import data as D

    d = {"a": {"price": 1467.1, "cutoff": "2026-12-08"}, "sig": {}, "proj": {},
         "scen": {"bear": {"value_low": 1026.76, "value_mid": 1154.85, "value_high": 1324.05},
                  "base": {"value_low": 5046.88, "value_mid": 5891.19, "value_high": 7045.58},
                  "bull": {"value_low": 6861.4, "value_mid": 8157.06, "value_high": 9998.31}},
         "res": {"numbers": {"scenarios": {"base": {"revenue_growth": 0.127}},
                             "comparison": {"weighted_value": 4993.486}}}}
    assert D._build_deep_scenarios_detail(d)["summary"]["max_acceptable_price"] == pytest.approx(4993.49)
