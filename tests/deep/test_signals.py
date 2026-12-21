"""Signals of lost strength with known cases (synthetic quarterly facts)."""
from datetime import date, timedelta

import pytest

from src.deep import signals as S
from src.financials.facts import CompanyFacts, Fact


def _ends(n, last="2026-06-30"):
    d = date.fromisoformat(last)
    return [(d - timedelta(days=91 * i)).isoformat() for i in range(n)]


def _cf(revenue, gross=None, instants=None, flows=None):
    """revenue: quarterly values, latest first."""
    ends = _ends(len(revenue))
    q = {"revenue": [Fact(v, e, start=(date.fromisoformat(e) - timedelta(days=91)).isoformat()) for v, e in zip(revenue, ends)]}
    if gross:
        q["gross_profit"] = [Fact(v, e) for v, e in zip(gross, ends)]
    for k, vals in (flows or {}).items():
        q[k] = [Fact(v, e) for v, e in zip(vals, ends)]
    inst = {k: {e: Fact(v, e) for v, e in zip(vals, ends)} for k, vals in (instants or {}).items()}
    return CompanyFacts(cik="1", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
                        latest_period_end=ends[0], fiscal_years=[], quarters=q, instants=inst)


def _by(sigs):
    return {s.name: s for s in sigs}


def test_steady_growth_has_no_acceleration():
    rev = [100 * 1.1 ** ((11 - i) / 4) for i in range(12)]   # +10 % a year, every quarter
    s = _by(S.company_signals(_cf(rev)))
    assert s["revenue_yoy"].value == pytest.approx(0.10, abs=1e-9)
    assert s["revenue_yoy_acceleration"].value == pytest.approx(0.0, abs=1e-9)


def test_deceleration_is_measured_recent_minus_before():
    # year-on-year growth by quarter, latest first: 2 %, 4 % then four at 10 %
    rev = [110 * 1.02, 110 * 1.04, 110, 110, 110, 110, 100, 100, 100, 100]
    s = _by(S.company_signals(_cf(rev)))
    assert s["revenue_yoy"].value == pytest.approx(0.02)
    assert s["revenue_yoy_acceleration"].value == pytest.approx(0.03 - 0.10)
    rows, reds = S.checklist(list(s.values()))
    assert s["revenue_yoy_acceleration"].color == "red"


def test_forward_book_growing_slower_than_sales_is_red():
    rev = [110, 110, 110, 110, 100, 100, 100, 100]          # +10 %
    rpo = [102, 101, 101, 100, 100, 99, 99, 98]             # +2 %
    s = _by(S.company_signals(_cf(rev, instants={"remaining_performance_obligation": rpo})))
    assert s["forward_book_yoy"].value == pytest.approx(0.02)
    assert s["forward_book_vs_revenue"].value == pytest.approx(0.02 - 0.10)
    assert "RPO" in s["forward_book_vs_revenue"].detail
    S.checklist(list(s.values()))
    assert s["forward_book_vs_revenue"].color == "red"


def test_deferred_revenue_is_the_fallback_of_rpo():
    rev = [110] * 4 + [100] * 4
    dr = [120, 0, 0, 0, 100, 0, 0, 0]
    s = _by(S.company_signals(_cf(rev, instants={"deferred_revenue_current": dr})))
    assert "ingresos diferidos" in s["forward_book_vs_revenue"].detail
    assert s["forward_book_yoy"].value == pytest.approx(0.20)


def test_receivables_growing_faster_than_sales():
    rev = [105] * 4 + [100] * 4                              # +5 %
    ar = [130] + [100] * 3 + [100] * 4                       # +30 %
    s = _by(S.company_signals(_cf(rev, instants={"accounts_receivable": ar})))
    assert s["working_capital_vs_sales"].value == pytest.approx(0.30 - 0.05)
    assert s["dso_days"].value == pytest.approx(130 / 105 * S.QDAYS)


def test_gross_margin_against_its_three_previous_years():
    rev = [100.0] * 16
    gross = [50.0] * 4 + [60.0] * 12                         # 50 % now, 60 % in the three years before
    s = _by(S.company_signals(_cf(rev, gross=gross)))
    assert s["gross_margin_vs_3y"].value == pytest.approx(-0.10)


def test_missing_data_is_not_a_bad_signal():
    s = _by(S.company_signals(_cf([100] * 3)))              # too short for anything but nothing invented
    rows, reds = S.checklist(list(s.values()))
    assert reds == 0
    assert all(sig is None or sig.color is not None for _, sig in rows)


def test_industry_growth_against_median_needs_enough_peers():
    peers = [{"revenue_ttm_yoy": g, "revenue_ttm": 1, "revenue_ttm_prior": 1, "book": None, "book_prior": None,
              "inventory": None, "inventory_prior": None} for g in (0.0, 0.1, 0.2, 0.3, 0.4, 0.05, 0.15, 0.25)]
    own = {"revenue_ttm_yoy": 0.05}
    s = _by(S.industry_signals(own, peers, "BusEq"))
    assert s["revenue_growth_vs_industry"].value == pytest.approx(0.05 - 0.175)
    assert S.industry_signals(own, peers[:3], "BusEq") == []


def test_succession_points_ordered_abrupt_auditor_and_both_roles():
    events = [
        {"items": ["5.02"], "filed_at": "2026-03-12", "text": "Item 5.02. Mr. A will retire as Chief Executive Officer and will "
                                                                 "continue to serve until his successor is appointed."},
        {"items": ["5.02"], "filed_at": "2026-09-08", "text": "Item 5.02. The Board appointed Ms. B as Chief Executive Officer, "
                                                                 "succeeding Mr. A, who will remain as executive chair."},
        {"items": ["5.02"], "filed_at": "2026-06-11", "text": "Item 5.02. Mr. C resigned as Chief Financial Officer, effective "
                                                                 "immediately. Ms. D was named interim Chief Financial Officer."},
        {"items": ["5.02"], "filed_at": "2026-04-21", "text": "Item 5.02. The stockholders approved the amended Equity Incentive Plan."},
        {"items": ["5.02"], "filed_at": "2026-05-02", "text": "Item 5.02. Mr. E resigned from the Board of Directors."},
    ]
    s = S.leadership_auditor(events)
    assert s.value == 1 + 3 + 1          # CEO orderly (two 8-Ks, one succession) + CFO abrupt + both roles
    assert "CEO ordenada" in s.detail and "CFO brusca" in s.detail
    assert S.leadership_auditor([{"items": ["4.01"], "filed_at": "2026-01-01", "text": "dismissed the auditor"}]).value == 3
    assert S.leadership_auditor([]).value == 0


def test_capex_below_amortization_does_not_count_for_asset_light():
    flows = {"capex": [5] * 8, "depreciation_and_amortization": [10] * 8}
    cf = _cf([100] * 8, flows=flows)
    assert _by(S.company_signals(cf, "CAPITAL_INTENSIVE"))["underinvestment_count"].value == 1
    s = _by(S.company_signals(cf, "ASSET_LIGHT"))
    assert s["underinvestment_count"].value == 0 and "no cuenta" in s["capex_to_da"].detail


def test_cfo_moving_to_interim_ceo_counts_as_single_turnover():
    text = (
        "Item 5.02. On November 11, 2026, the Board accepted the resignation of Jen-Hsun Huang, "
        "as President, Chief Executive Officer and member of the Board, effective immediately. "
        "Following Mr. Huang's resignation, the Board appointed Executive Vice President and "
        "Chief Financial Officer Colette M. Kress, age 59, to serve as interim Chief Executive Officer, "
        "while the Board conducts a search for a new Chief Executive Officer. "
        "Ms. Kress has served as Chief Financial Officer since 2013 and will continue in that role "
        "while she serves as the interim Chief Executive Officer."
    )
    s = S.leadership_auditor([{"items": ["5.02"], "filed_at": "2026-11-12", "text": text}])
    assert s.value == 3.0
    assert "CEO brusca" in s.detail and "CFO" not in s.detail



def test_tracked_fcf_margin_uses_the_same_prorated_capex_as_the_dcf_starting_point():
    """HRMY reports capex only in its 10-K: the DCF starts from annual capex / 4 for the missing quarters, and
    the series that checks milestones and invalidation rules must measure the same thing (it had no points)."""
    from src.deep import numbers as N

    ends = _ends(5)
    cf = _cf([200.0] * 5, flows={"operating_cash_flow": [60.0] * 5, "stock_based_compensation": [10.0] * 5})
    cf.annual = {"capex": {ends[3]: Fact(40.0, ends[3])}}
    cf.quarters["capex"] = [Fact(10.0, e, None) for e in ends[3:]]
    margin = S.series(cf)["fcf_after_sbc_margin_ttm"]
    assert margin and margin[0][0] == ends[0]
    assert margin[0][1] == pytest.approx(S.ttm(N._fcf_sbc(cf))[1] / 800.0) == pytest.approx(0.20)
