"""Behaviour of the single extraction and the catalog of metrics, on small synthetic companyfacts."""
import pytest

from src.financials.catalog import NOT_COMPUTABLE, OK, STALE, Company, UnknownMetricError, require
from src.financials.coverage import count, statuses
from src.financials.facts import extract
from src.financials.metrics import annual_value

CUTOFF = "2026-11-21"


class Facts:
    """Builder of a companyfacts JSON: add(tag, val, end, start=None, form=..., filed=...)."""

    def __init__(self):
        self.root = {"facts": {"us-gaap": {}, "dei": {}}}
        self.n = 0

    def add(self, tag, val, end, start=None, form="10-Q", filed=None, unit="USD", tax="us-gaap"):
        self.n += 1
        item = {"end": end, "val": val, "form": form, "filed": filed or _after(end), "accn": f"A{self.n}", "fy": int(end[:4])}
        if start:
            item["start"] = start
        self.root["facts"][tax].setdefault(tag, {"units": {}})["units"].setdefault(unit, []).append(item)
        return self

    def quarters(self, tag, vals, last_end="2026-09-30", unit="USD"):
        """Explicit quarters ending at last_end and going back (latest first)."""
        ends = _quarter_ends(last_end, len(vals))
        for (start, end), v in zip(ends, vals):
            self.add(tag, v, end, start, unit=unit)
        return self

    def company(self, market=None, cutoff=CUTOFF):
        self.add("Assets", 1000.0, "2026-09-30")
        self.add("Assets", 900.0, "2025-12-31", form="10-K")
        self.add("NetIncomeLoss", 10.0, "2025-12-31", "2025-01-01", form="10-K")
        return Company(extract(self.root, cutoff, "0000000001"), market or {}, "TST", cutoff)


def _after(end):
    y, m, d = end.split("-")
    return f"{int(y) + (1 if int(m) > 10 else 0)}-{(int(m) % 12) + 1:02d}-15"


def _quarter_ends(last_end, n):
    import datetime as dt
    out = []
    end = dt.date.fromisoformat(last_end)
    for _ in range(n):
        y, m = (end.year, end.month - 2) if end.month > 2 else (end.year - 1, end.month + 10)
        start = dt.date(y, m, 1)
        out.append((start.isoformat(), end.isoformat()))
        end = start - dt.timedelta(days=1)
    return out


def test_synonyms_are_never_added_and_precedence_wins():
    f = Facts().quarters("PaymentsToAcquirePropertyPlantAndEquipment", [10, 10, 10, 10])
    f.quarters("PaymentsToAcquireProductiveAssets", [99, 99, 99, 99])
    assert f.company().get("capex_ttm").value == 40


def test_revenue_is_the_top_line_when_two_revenue_tags_differ():
    # Revenues 999 (total) and revenue from contracts with customers 100 (a part): the total wins
    f = Facts().quarters("RevenueFromContractWithCustomerExcludingAssessedTax", [100, 100, 100, 100])
    f.quarters("Revenues", [999, 999, 999, 999])
    assert f.company().get("revenue_ttm").value == 3996
    # ...but revenue including excise taxes only counts when nothing else is reported
    g = Facts().quarters("RevenueFromContractWithCustomerExcludingAssessedTax", [100] * 4)
    g.quarters("RevenueFromContractWithCustomerIncludingAssessedTax", [120] * 4)
    assert g.company().get("revenue_ttm").value == 400


def test_latest_report_wins_a_restatement_with_another_tag():
    f = Facts()
    f.add("RevenueFromContractWithCustomerExcludingAssessedTax", 2700.0, "2025-12-31", "2025-01-01", form="10-K", filed="2026-02-10")
    f.add("Revenues", 130.0, "2025-12-31", "2025-01-01", form="10-K", filed="2026-08-10")  # recast later
    c = f.company()
    assert annual_value(c, "revenue", "2025-12-31") == 130.0


def test_old_balance_is_stale_not_current():
    f = Facts().add("ShortTermInvestments", 50.0, "2021-03-31")
    c = f.company()
    v = c.get("short_term_investments")
    assert v.status == STALE and v.value is None


def test_sixteen_week_quarter_and_missing_quarter():
    f = Facts()
    # 52-week year: a 16-week quarter and three 12-week quarters (H13)
    for start, end, v in (("2026-06-21", "2026-09-12", 110), ("2026-03-29", "2026-06-20", 120),
                          ("2025-12-07", "2026-03-28", 160), ("2025-09-14", "2025-12-06", 130)):
        f.add("Revenues", v, end, start)
    assert f.company().get("revenue_ttm").value == 520
    g = Facts()
    for start, end, v in (("2026-07-01", "2026-09-30", 10), ("2026-04-01", "2026-06-30", 10), ("2025-10-01", "2025-12-31", 10),
                          ("2025-07-01", "2025-09-30", 10)):
        g.add("Revenues", v, end, start)
    v = g.company().get("revenue_ttm")
    assert v.status == NOT_COMPUTABLE and "missing quarter" in v.note


def test_ttm_from_fiscal_year_and_year_to_date_when_a_quarter_is_missing():
    f = Facts()
    f.add("Revenues", 400.0, "2025-12-31", "2025-01-01", form="10-K")
    f.add("Revenues", 330.0, "2026-09-30", "2026-01-01")     # 9 months 2026
    f.add("Revenues", 300.0, "2025-09-30", "2025-01-01")     # 9 months 2025
    f.add("Revenues", 120.0, "2026-09-30", "2026-07-01")     # Q3 2026
    f.add("Revenues", 110.0, "2026-06-30", "2026-04-01")     # Q2 2026 (Q1 2026 missing)
    f.add("Revenues", 100.0, "2025-09-30", "2025-07-01")
    v = f.company().get("revenue_ttm")
    assert v.ok and v.value == 430.0 and "year to date" in v.note


def test_depreciation_parts_partial_and_largest_total():
    f = Facts().quarters("Depreciation", [5, 5, 5, 5]).quarters("AmortizationOfIntangibleAssets", [1, 1, 1, 1])
    assert f.company().get("depreciation_and_amortization_ttm").value == 24
    g = Facts().quarters("Depreciation", [5, 5, 5, 5])
    v = g.company().get("depreciation_and_amortization_ttm")
    assert v.value == 20 and "partial" in v.note
    h = Facts().quarters("DepreciationDepletionAndAmortization", [2, 2, 2, 2]).quarters("DepreciationAndAmortization", [9, 9, 9, 9])
    assert h.company().get("depreciation_and_amortization_ttm").value == 36


def test_gross_profit_derived_from_revenue_minus_cost_of_revenue():
    f = Facts().quarters("Revenues", [100] * 4).quarters("CostOfRevenue", [40] * 4)
    v = f.company().get("gross_profit_ttm")
    assert v.value == 240 and "derived" in v.note


def test_operating_income_from_lines_when_they_reconcile_else_from_pretax():
    def company(pretax):
        f = Facts()
        for tag, v in (("Revenues", 1000.0), ("CostOfRevenue", 400.0), ("ResearchAndDevelopmentExpense", 100.0),
                       ("SellingGeneralAndAdministrativeExpense", 200.0), ("InterestExpenseNonoperating", 20.0),
                       ("OtherNonoperatingIncomeExpense", 10.0)):
            f.add(tag, v, "2025-12-31", "2025-01-01", form="10-K")
        f.add("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", pretax,
              "2025-12-31", "2025-01-01", form="10-K")
        return f.company()
    assert annual_value(company(290.0), "operating_income", "2025-12-31") == 300.0   # 300 + 10 - 20 = 290
    # the lines do not reconcile: backwards from pretax, 150 - 10 (non-operating) + 20 (interest) = 160
    assert annual_value(company(150.0), "operating_income", "2025-12-31") == 160.0


def _quarterly(f, tag, total, end="2026-09-30"):
    """Four quarters of `total / 4`."""
    return f.quarters(tag, [total / 4] * 4, last_end=end)


def test_operating_income_with_restructuring_and_acquired_rnd_lines():
    # LLY, 9 months 2026: 67,170 - 10,778 - 11,576 - 9,489 - 7,541 (acquired IPR&D) - 1,285 (restructuring)
    # = 26,501 against pretax 26,503: the lines reconcile, so the calculated figure is the statement's
    f = Facts()
    for tag, v in (("Revenues", 67170.0), ("CostOfGoodsAndServicesSold", 10778.0),
                   ("ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost", 11576.0),
                   ("SellingGeneralAndAdministrativeExpense", 9489.0),
                   ("ResearchAndDevelopmentAssetAcquiredOtherThanThroughBusinessCombinationWrittenOff", 7541.0),
                   ("RestructuringSettlementAndImpairmentProvisions", 1285.0),
                   ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", 26503.0),
                   ("NonoperatingIncomeExpense", 2.0)):
        _quarterly(f, tag, v)
    v = f.company().get("operating_income_ttm")
    assert v.value == pytest.approx(26501.0) and v.note.startswith("calculated: revenue")


def test_operating_income_backwards_from_pretax():
    # JNJ-like: no operating cost lines that reconcile; pretax - (other + interest income) + interest expense
    f = Facts()
    for tag, v in (("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", 12771.0),
                   ("OtherNonoperatingIncomeExpense", -6405.0), ("InvestmentIncomeInterest", 634.0),
                   ("InterestExpenseNonoperating", 770.0)):
        _quarterly(f, tag, v)
    v = f.company().get("operating_income_ttm")
    assert v.value == pytest.approx(12771.0 + 6405.0 - 634.0 + 770.0) and "pretax income" in v.note


def test_pretax_income_is_net_income_plus_tax_when_the_annual_report_omits_it():
    # CASY tags pretax income in its 10-Q only
    f = Facts()
    for tag, v in (("NetIncomeLoss", 500.0), ("IncomeTaxExpenseBenefit", 150.0), ("InterestExpense", 90.0)):
        f.add(tag, v, "2026-04-30", "2025-05-01", form="10-K")
    c = f.company()
    assert annual_value(c, "operating_income", "2026-04-30") == pytest.approx(740.0)


def test_growth_over_two_or_three_fiscal_years_only_when_the_twelve_months_cannot_be_measured():
    # CRH: 10-K filer since FY2023, no quarterly history three years back -> annual CAGR over 2 fiscal years
    f = Facts()
    for yr, v in ((2023, 1000.0), (2024, 1100.0), (2025, 1210.0)):
        f.add("Revenues", v, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
    f.quarters("Revenues", [310.0] * 4)
    c = f.company()
    assert not c.get("revenue_cagr_3y").ok
    v = c.get("revenue_cagr_3y_or_annual")
    assert v.value == pytest.approx(0.10) and "2 fiscal years" in v.note
    g = Facts().quarters("Revenues", [100.0] * 16)
    assert g.company().get("revenue_cagr_3y_or_annual").value == pytest.approx(0.0)    # 3-year TTM CAGR first


def test_yoy_growth_from_the_comparative_period_of_the_latest_report():
    # SharkNinja, first 10-Q as a domestic filer: 9 months vs the 9 months a year before, both in the report
    f = Facts()
    f.add("Revenues", 4400.0, "2026-09-30", "2026-01-01").add("Revenues", 4000.0, "2025-09-30", "2025-01-01")
    v = f.company().get("revenue_growth_ttm_yoy")
    assert v.value == pytest.approx(0.10) and "same period a year before" in v.note


def test_diluted_shares_calculated_from_net_income_and_eps():
    # STZ reports its weighted shares by class only (not in companyfacts): net income / diluted EPS
    f = Facts()
    f.add("NetIncomeLoss", 1800.0, "2026-02-28", "2025-03-01", form="10-K")
    f.add("EarningsPerShareDiluted", 10.0, "2026-02-28", "2025-03-01", form="10-K", unit="USD/shares")
    f.add("Revenues", 9000.0, "2026-02-28", "2025-03-01", form="10-K")
    from src.financials.metrics import _shares_ttm
    v = _shares_ttm(f.company(cutoff="2026-05-01"))
    assert v.value == pytest.approx(180.0) and "diluted EPS" in v.note


def test_interest_paid_is_the_fallback_of_interest_expense():
    f = Facts().quarters("InterestPaidNet", [3] * 4)
    v = f.company().get("interest_expense_ttm")
    assert v.value == 12 and "interest paid" in v.note
    g = Facts().quarters("InterestIncomeExpenseNet", [-3] * 4)  # a net amount is not an expense (H10)
    assert not g.company().get("interest_expense_ttm").ok


def _shares(f, q_val, annual_val, ni=None, eps=None):
    f.add("WeightedAverageNumberOfDilutedSharesOutstanding", q_val, "2026-09-30", "2026-07-01", unit="shares")
    f.add("WeightedAverageNumberOfDilutedSharesOutstanding", annual_val, "2025-12-31", "2025-01-01", form="10-K", unit="shares")
    if ni is not None:
        f.add("NetIncomeLoss", ni, "2026-09-30", "2026-07-01")
    if eps is not None:
        f.add("EarningsPerShareDiluted", eps, "2026-09-30", "2026-07-01", unit="USD/shares")
    return f


def test_market_cap_fallback_with_diluted_shares_and_its_controls():
    c = _shares(Facts(), 100.0, 98.0, ni=50.0, eps=0.5).company({"price": 10.0})
    v = c.get("market_cap")
    assert v.value == 1000.0 and "D1c" in v.note
    wrong_scale = _shares(Facts(), 100000.0, 98000.0, ni=50.0, eps=0.5).company({"price": 10.0})
    assert not wrong_scale.get("market_cap").ok                     # EPS does not match: rejected
    jump = _shares(Facts(), 100.0, 50.0).company({"price": 10.0})
    assert not jump.get("market_cap").ok                            # more than 30 % away from the year
    old = _shares(Facts(), 100.0, 98.0).company({"price": 10.0}, cutoff="2027-12-31")
    assert not old.get("market_cap").ok                             # quarter older than 9 months


def _debt(*tags):
    f = Facts()
    for tag, v in tags:
        f.add(tag, v, "2026-09-30")
    return f.company().get("total_financial_debt")


def test_debt_without_double_counting_with_convertibles_and_leases():
    # LongTermDebt is the total of current + noncurrent: not added again (H1)
    assert _debt(("LongTermDebt", 100.0), ("LongTermDebtCurrent", 30.0), ("LongTermDebtNoncurrent", 70.0),
                 ("CommercialPaper", 5.0)).value == 105.0
    assert _debt(("ConvertibleLongTermNotesPayable", 50.0)).value == 50.0                       # H6
    assert _debt(("LongTermDebtNoncurrent", 70.0), ("FinanceLeaseLiability", 8.0)).value == 78.0  # D1f
    assert _debt(("LongTermDebtAndCapitalLeaseObligations", 70.0), ("FinanceLeaseLiability", 8.0)).value == 70.0
    assert _debt(("DebtLongtermAndShorttermCombinedAmount", 90.0), ("LongTermDebt", 80.0)).value == 90.0
    none = _debt()
    assert none.value == 0.0 and "assumed 0" in none.note


def test_unknown_metric_stops_with_a_clear_error():
    with pytest.raises(UnknownMetricError, match="revenue_cagr_7y"):
        require(["revenue_ttm", "revenue_cagr_7y"], "Strategy TEST")


def test_strategies_only_name_catalog_metrics():
    from src.strategy import load, metric_names
    for name in ("mid-large", "small", "value-investing"):
        require(metric_names(load(name)), name)


def test_ordinary_dividends_and_dividend_cuts_with_special_dividend():
    f = Facts()
    # 4 annual years: regular dividend rises each year except a 1-year special dividend spike in 2023
    for yr, dv in ((2022, 100.0), (2023, 500.0), (2024, 110.0), (2025, 120.0)):
        f.add("Revenues", 1000.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("PaymentsOfOrdinaryDividends", dv, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("WeightedAverageNumberOfDilutedSharesOutstanding", 100.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K", unit="shares")
    f.quarters("PaymentsOfOrdinaryDividends", [30.0] * 4)
    c = f.company({"price": 10.0})
    assert c.get("dividends_paid_ttm").value == 120.0
    assert c.get("dividend_cuts_5y").value == 0.0  # special dividend reversion is not a cut

    # Real dividend cut (200 -> 100, sustained)
    g = Facts()
    for yr, dv in ((2023, 200.0), (2024, 200.0), (2025, 100.0)):
        g.add("Revenues", 1000.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        g.add("PaymentsOfDividends", dv, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        g.add("WeightedAverageNumberOfDilutedSharesOutstanding", 100.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K", unit="shares")
    assert g.company().get("dividend_cuts_5y").value == 1.0


def test_ttm_when_a_whole_report_is_missing_from_companyfacts():
    # EIX at 2026-11-22: the Q2 2026 10-Q is not in companyfacts, so Q2 and Q3 cannot be isolated; the
    # twelve months come from FY2025 + 9 months 2026 - 9 months 2025 (and a year back the same way)
    f = Facts()
    f.add("NetCashProvidedByUsedInOperatingActivities", 1427.0, "2026-03-31", "2026-01-01")
    f.add("NetCashProvidedByUsedInOperatingActivities", 5393.0, "2026-09-30", "2026-01-01")
    f.add("NetCashProvidedByUsedInOperatingActivities", 4228.0, "2025-09-30", "2025-01-01")
    f.add("NetCashProvidedByUsedInOperatingActivities", 5800.0, "2025-12-31", "2025-01-01", form="10-K")
    for end, start, v in (("2025-03-31", "2025-01-01", 1224.0), ("2025-06-30", "2025-01-01", 2106.0)):
        f.add("NetCashProvidedByUsedInOperatingActivities", v, end, start)
    v = f.company().get("operating_cash_flow_ttm")
    assert v.ok and v.value == pytest.approx(6965.0) and v.as_of == "2026-09-30"


def test_maintenance_cash_uses_depreciation_when_capex_is_not_reported():
    # NEE: no capex line in companyfacts -> maintenance capex = D&A (the prudent choice), flagged
    f = Facts()
    f.quarters("NetCashProvidedByUsedInOperatingActivities", [250.0] * 4)
    f.quarters("DepreciationAndAmortization", [50.0] * 4)
    f.quarters("Revenues", [1000.0] * 4)
    for yr in (2023, 2024, 2025):
        f.add("NetCashProvidedByUsedInOperatingActivities", 900.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("DepreciationAndAmortization", 1000.0 if yr == 2023 else 200.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
    c = f.company()
    v = c.get("maintenance_fcf_ttm")
    assert v.value == pytest.approx(800.0) and "D&A used" in v.note
    share = c.get("maintenance_fcf_positive_years_share")
    assert share.value == pytest.approx(2 / 3) and "3 FYs: calculated: D&A used" in share.note
    assert not c.get("capex_ttm").ok and not c.get("fcf_ttm").ok


def test_maintenance_fcf_and_normalized_prudent_cash_flow():
    f = Facts()
    # Growth-capex company: CFO=1000, Capex=600, D&A=200, SBC=100 -> maint FCF = 1000 - 200 - 100 = 700
    f.quarters("NetCashProvidedByUsedInOperatingActivities", [250.0] * 4)
    f.quarters("PaymentsToAcquirePropertyPlantAndEquipment", [150.0] * 4)
    f.quarters("DepreciationAndAmortization", [50.0] * 4)
    f.quarters("ShareBasedCompensation", [25.0] * 4)
    f.quarters("Revenues", [1000.0] * 4)
    # Historical 3 FYs had lower margin (10% vs TTM 17.5%): normalized caps TTM at 4000 * 10% = 400
    for yr in (2023, 2024, 2025):
        f.add("Revenues", 3000.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("NetCashProvidedByUsedInOperatingActivities", 600.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("PaymentsToAcquirePropertyPlantAndEquipment", 300.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("DepreciationAndAmortization", 200.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("ShareBasedCompensation", 100.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
    f.quarters("PaymentsOfDividends", [50.0] * 4)
    c = f.company()
    assert c.get("maintenance_fcf_ttm").value == pytest.approx(700.0)
    assert c.get("normalized_maintenance_fcf_ttm").value == pytest.approx(400.0)
    assert c.get("fcf_positive_years_share").value == pytest.approx(1.0)
    assert c.get("dividend_coverage_ttm").value == pytest.approx(3.5)


def test_coverage_counts_reasons():
    c = Facts().quarters("Revenues", [100] * 8).company()
    out = count([statuses(c.all_values(["revenue_ttm", "gross_profit_ttm"]))] * 2)
    assert out["companies"] == 2
    assert out["metrics"]["revenue_ttm"] == {OK: 2}
    assert out["metrics"]["gross_profit_ttm"] == {"NOT_REPORTED": 2}


def test_year_to_date_of_two_different_lines_is_never_subtracted():
    # The 10-K gives the year with one tag, the 10-Q the nine months with another and different values:
    # the fourth quarter is not derived from them (it would mix two lines).
    f = Facts()
    f.add("RevenueFromContractWithCustomerIncludingAssessedTax", 3000.0, "2025-12-31", "2025-01-01", form="10-K")
    f.add("RevenueFromContractWithCustomerExcludingAssessedTax", 900.0, "2025-09-30", "2025-01-01")
    c = f.company()
    assert not [q for q in c.facts.quarters.get("revenue", []) if q.end == "2025-12-31"]
    # With a period both tags report with the same value, they are the same line for the company
    g = Facts()
    g.add("RevenueFromContractWithCustomerIncludingAssessedTax", 3000.0, "2025-12-31", "2025-01-01", form="10-K")
    g.add("RevenueFromContractWithCustomerExcludingAssessedTax", 2200.0, "2025-09-30", "2025-01-01")
    g.add("RevenueFromContractWithCustomerIncludingAssessedTax", 2800.0, "2024-12-31", "2024-01-01", form="10-K")
    g.add("RevenueFromContractWithCustomerExcludingAssessedTax", 2800.0, "2024-12-31", "2024-01-01", form="10-K", filed="2025-02-01")
    q4 = [q for q in g.company().facts.quarters["revenue"] if q.end == "2025-12-31"]
    assert q4 and q4[0].val == 800.0


def test_value_v2_rnd_valuation_and_capital_discipline_metrics():
    f = Facts()
    # High-R&D software-like business: CFO=1000, Capex=100, D&A=300, SBC=100, R&D=600, OI=700, Rev=4000
    f.quarters("NetCashProvidedByUsedInOperatingActivities", [250.0] * 4)
    f.quarters("PaymentsToAcquirePropertyPlantAndEquipment", [25.0] * 4)
    f.quarters("DepreciationAndAmortization", [75.0] * 4)
    f.quarters("ShareBasedCompensation", [25.0] * 4)
    f.quarters("ResearchAndDevelopmentExpense", [150.0] * 4)
    f.quarters("OperatingIncomeLoss", [175.0] * 4)
    f.quarters("Revenues", [1000.0] * 4)
    f.quarters("PaymentsOfDividends", [500.0] * 4)
    f.add("CashAndCashEquivalentsAtCarryingValue", 200.0, "2026-09-30", form="10-Q")
    f.add("LongTermDebtNoncurrent", 2200.0, "2026-09-30", form="10-Q")
    f.add("EntityCommonStockSharesOutstanding", 100.0, "2026-09-30", form="10-Q", unit="shares", tax="dei")
    for yr in (2023, 2024, 2025):
        f.add("Revenues", 3000.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("OperatingIncomeLoss", 600.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("NetCashProvidedByUsedInOperatingActivities", 900.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("PaymentsToAcquirePropertyPlantAndEquipment", 100.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("DepreciationAndAmortization", 300.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("ShareBasedCompensation", 100.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K")
        f.add("WeightedAverageNumberOfDilutedSharesOutstanding", 100.0, f"{yr}-12-31", f"{yr}-01-01", form="10-K", unit="shares")
        f.add("CashAndCashEquivalentsAtCarryingValue", 200.0, f"{yr}-12-31", form="10-K")
        f.add("LongTermDebtNoncurrent", 2200.0, f"{yr}-12-31", form="10-K")
    # Market cap = 100 * 80 = 8000; net debt = 2000; EV = 10000
    c = f.company(market={"price": 80.0, "price_effective_at": "2026-07-01"})
    # maintenance_fcf_ttm = 1000 - min(100,300) - 100 = 800 -> margin = 800/4000 = 0.20
    assert c.get("maintenance_fcf_margin").value == pytest.approx(0.20)
    assert c.get("maintenance_fcf_positive_years_share").value == pytest.approx(1.0)
    # economic_fcf_after_sbc_rnd_to_ev = (1000 - 300 - 100 + 0.5*600) / 10000 = 900 / 10000 = 0.09
    assert c.get("economic_fcf_after_sbc_rnd_to_ev").value == pytest.approx(0.09)
    # normalized_operating_income_rnd_to_ev: 5y med op margin = 600/3000 = 20% -> 4000*0.20 + 300 = 1100 / 10000 = 0.11
    assert c.get("normalized_operating_income_rnd_to_ev").value == pytest.approx(0.11)
    # reinvestment_to_da_ttm = (100 + 600) / 300 = 2.333 (R&D counts as reinvestment -> NOT underinvesting!)
    assert c.get("reinvestment_to_da_ttm").value == pytest.approx(700.0 / 300.0)
    # debt_funded_payout_excess: net_debt/OI = 2000/600 = 3.33x > 1.5x; payout=2000, FCF=900 -> 2000/900 = 2.222
    assert c.get("debt_funded_payout_excess").value == pytest.approx(2000.0 / 900.0)
    # fcf_per_share_annual: (900 - 100) / 100 = 8.0 per FY
    fps = c.get("fcf_per_share_annual")
    assert fps.ok and fps.value[0][2] == pytest.approx(8.0)


def test_a_calculated_value_that_is_impossible_is_left_out():
    # backwards from pretax: 300 - (-500) + 0 = 800, above gross profit (1,000 - 400): incoherent
    f = Facts()
    for tag, v in (("Revenues", 1000.0), ("CostOfRevenue", 400.0), ("OtherNonoperatingIncomeExpense", -500.0),
                   ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", 300.0)):
        _quarterly(f, tag, v)
    v = f.company().get("operating_income_ttm")
    assert v.status == "IMPLAUSIBLE" and "gross profit" in v.note


def test_calculated_shares_must_match_the_cover():
    from src.financials.metrics import _shares_ttm
    f = Facts()
    f.add("NetIncomeLoss", 1800.0, "2026-02-28", "2025-03-01", form="10-K")
    f.add("EarningsPerShareDiluted", 10.0, "2026-02-28", "2025-03-01", form="10-K", unit="USD/shares")
    f.add("EntityCommonStockSharesOutstanding", 400.0, "2026-04-15", form="10-K", unit="shares", tax="dei", filed="2026-04-20")
    v = _shares_ttm(f.company(cutoff="2026-05-01"))      # 180 calculated against 400 on the cover
    assert v.status == "IMPLAUSIBLE" and "cover shares" in v.note


def test_eps_checks_bring_the_reported_eps_to_the_basis_of_the_cutoff(tmp_path, monkeypatch):
    # The quarter's EPS (0.50) was reported before a 2:1 split effective 2026-11-20: the shares are already doubled
    # (100 -> 200), so the reported EPS is 0.25 in the basis of the cutoff. The fallback is not rejected for that.
    import json
    from src.financials import splits

    path = tmp_path / "splits.json"
    path.write_text(json.dumps({"version": 1, "complete": True, "by_cik": {"0000000001": {
        "ticker": "TST", "ipo_date": None, "discrepancies": [],
        "events": [{"effective_date": "2026-11-20", "ratio": 2.0, "event_type": "split", "source": "yahoo"}]}}}),
        encoding="utf-8")
    monkeypatch.setenv("FEDERALES_SPLITS_PATH", str(path))
    splits.clear_cache()
    try:
        c = _shares(Facts(), 100.0, 98.0, ni=50.0, eps=0.5).company({"price": 10.0}, cutoff="2026-12-01")
        v = c.get("market_cap")
        assert v.ok and v.value == pytest.approx(200.0 * 10.0) and "D1c" in v.note
        # calculated shares (net income / diluted EPS of the year) follow the same split
        from src.financials.metrics import _shares_ttm
        f = Facts()
        f.add("NetIncomeLoss", 1800.0, "2026-02-28", "2025-03-01", form="10-K")
        f.add("EarningsPerShareDiluted", 10.0, "2026-02-28", "2025-03-01", form="10-K", unit="USD/shares")
        assert _shares_ttm(f.company(cutoff="2026-12-01")).value == pytest.approx(360.0)
    finally:
        splits.clear_cache()
