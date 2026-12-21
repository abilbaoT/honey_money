"""The one rule engine of the filter (src/screening/rules.py) and the strategy loader (src/strategy.py)."""
import json

import pytest

from src.financials.catalog import NOT_APPLICABLE, NOT_REPORTED, OK, Value
from src.screening import rules
from src.screening.filter import decide
from src.screening.sectors import profile_names, profile_of
from src.strategy import StrategyError, load


class Stub:
    """A company of the catalog with given metric values (None = not reported)."""

    def __init__(self, foreign=False, cik=None, **values):
        self.values = values
        self.facts = type("F", (), {"is_foreign": foreign, "cik": cik})()

    def get(self, name):
        v = self.values.get(name)
        if isinstance(v, Value):
            return v
        return Value(v, OK) if v is not None else Value(None, NOT_REPORTED)

    def value(self, name):
        v = self.get(name)
        return v.value if v.ok else None

    def annual_latest(self, concept):
        return Value(None, NOT_REPORTED)


def r(metric, op, value, **kw):
    return {"id": metric, "metric": metric, "op": op, "value": value, "reason": f"{metric} bad", **kw}


def test_all_any_not_and_missing_data():
    tree = {"id": "root", "all": [r("a", "GTE", 1), {"id": "x", "any": [r("b", "GT", 0), r("c", "LT", 5)]}]}
    assert rules.evaluate(tree, Stub(a=1, b=-1, c=4), "DEFAULT").passed
    out = rules.evaluate(tree, Stub(a=0, b=-1, c=9), "DEFAULT")
    assert out.status == rules.FAIL and out.failed == ["a bad", "b bad", "c bad"]
    out = rules.evaluate(tree, Stub(a=2, c=9), "DEFAULT")       # b missing, c fails: the ANY cannot decide
    assert out.status == rules.INSUFFICIENT and "b missing" in out.missing[0]
    assert rules.evaluate({"id": "n", "not": r("a", "GT", 0)}, Stub(a=1), "DEFAULT").status == rules.FAIL
    assert rules.evaluate(r("a", "GT", 0, if_missing="pass"), Stub(), "DEFAULT").passed


def test_if_then_else_and_profiles():
    tree = {"id": "s", "if": r("ebitda", "GT", 0, if_missing="fail"), "then": r("lev", "LTE", 3),
            "else": r("net_debt", "LTE", 0)}
    assert rules.evaluate(tree, Stub(ebitda=10, lev=2), "DEFAULT").passed
    assert rules.evaluate(tree, Stub(net_debt=-5), "DEFAULT").passed           # no EBITDA: the else branch
    assert not rules.evaluate(tree, Stub(ebitda=-1, net_debt=5), "DEFAULT").passed
    by = {"id": "p", "by_profile": {"BIOTECH": r("rnd", "GT", 0), "COMMODITY,CYCLICAL": None, "DEFAULT": r("g", "GT", 0.15)}}
    assert rules.evaluate(by, Stub(), "CYCLICAL").passed
    assert rules.evaluate(by, Stub(g=0.2), "BANK").passed
    assert not rules.evaluate(by, Stub(rnd=-1), "BIOTECH").passed


def test_a_branch_chosen_because_a_value_is_missing_says_so_first():
    """The first reason of an exclusion must be true: a missing operating income that the rule treats as a loss is
    reported as missing, not as a loss."""
    tree = {"id": "s", "if": r("ebit", "GT", 0, if_missing="fail", reason="EBIT <= 0"),
            "then": r("lev", "LTE", 4), "else": r("net_debt", "LTE", 0, reason="Net debt > 0 (EBIT <= 0)")}
    missing = rules.evaluate(tree, Stub(net_debt=5), "DEFAULT")
    assert missing.status == rules.FAIL
    assert missing.failed[0].startswith("EBIT <= 0 (ebit: ") and len(missing.failed) == 2
    loss = rules.evaluate(tree, Stub(ebit=-1, net_debt=5), "DEFAULT")
    assert loss.failed == ["Net debt > 0 (EBIT <= 0)"]


def test_not_applicable_metric_counts_as_missing():
    v = Value(None, NOT_APPLICABLE, note="EBITDA <= 0")
    assert rules.evaluate(r("nd", "LTE", 3), Stub(nd=v), "DEFAULT").status == rules.INSUFFICIENT


def test_validation_errors():
    with pytest.raises(rules.RuleError, match="operator"):
        rules.validate({"id": "x", "metric": "a", "op": "ABOUT", "value": 1}, profile_names())
    with pytest.raises(rules.RuleError, match="DEFAULT"):
        rules.validate({"id": "x", "by_profile": {"BIOTECH": r("a", "GT", 0)}}, profile_names())
    with pytest.raises(rules.RuleError, match="unknown"):
        rules.validate({"id": "x", "by_profile": {"BANKS": None, "DEFAULT": None}}, profile_names())


def test_hygiene_excludes_profiles_foreign_issuers_and_missing_required_metrics():
    strat = {"hygiene": {"exclude_profiles": ["BANK"], "exclude_foreign_issuers": True, "required_metrics": ["fcf_ttm"]},
             "mandate": r("revenue_ttm", "GT", 0), "inputs": {}, "recency": {},
             "business_model": {"capital_intensive_capex_to_revenue": 0.1, "high_turnover_min": 1.0}}
    assert decide(Stub(revenue_ttm=5e9), "6022", strat)["failure_type"] == "HYGIENE"
    assert decide(Stub(foreign=True, revenue_ttm=5e9, fcf_ttm=1), "7372", strat)["failure_type"] == "HYGIENE"
    assert decide(Stub(revenue_ttm=5e9), "7372", strat)["failure_type"] == "DATA_QUALITY"
    ok = decide(Stub(revenue_ttm=5e9, fcf_ttm=1), "7372", strat)
    assert ok["passed"] and ok["profile"] == "DEFAULT"


def test_one_sector_definition():
    assert profile_of("6022") == "BANK" and profile_of("6712") == "BANK"
    assert profile_of("1040") == "COMMODITY" and profile_of("2911") == "COMMODITY" and profile_of("2990") == "CYCLICAL"
    assert profile_of("2834", 5e6) == "BIOTECH" and profile_of("2834", 5e9) == "DEFAULT"
    assert profile_of("7372") == "DEFAULT"


def test_vehicles_without_their_sic_are_detected_by_name_and_data():
    assert profile_of("7373", None, "ACP Holdings Acquisition Corp.") == "SPAC"           # no SIC 6770
    assert profile_of("7373", 5e8, "Cayson Acquisition Corp") == "DEFAULT"                # it has a business
    assert profile_of("6221", None, "iShares Bitcoin Trust ETF") == "FUND"
    assert profile_of("", 4e9, "ARES CAPITAL CORP") == "FUND"                             # BDC: the SEC gives no SIC
    assert profile_of("6726") == "FUND" and profile_of(None) == "FUND"
    assert profile_of("4899", None, "Black Spade Acquisition III Co") == "SPAC"

    assert profile_of("6510", 2e9, "Invitation Homes Inc.", Annual(real_estate_schedule_iii=1.2)) == "REIT"   # INVH
    assert profile_of("6531", 2e10, "JONES LANG LASALLE INC", Annual()) == "DEFAULT"     # services, no Schedule III
    assert profile_of("7990", 1e8, "Seaport Entertainment", Annual(real_estate_schedule_iii=1.0)) == "DEFAULT"


class Annual:
    """A company of the catalog with the given latest fiscal year figures, as shares of total assets = 1."""

    def __init__(self, **v):
        self.v = dict({"total_assets": 1.0, "revenue": 1.0}, **v)

    def annual_latest(self, concept):
        from src.financials.catalog import NOT_REPORTED, OK, Value
        return Value(self.v[concept], OK, "2025-12-31") if concept in self.v else Value(None, NOT_REPORTED)

    def annual(self, concept, end):
        return type("Fact", (), {"val": self.v[concept]})() if concept in self.v else None


def test_brokers_with_a_bank_balance_sheet_and_insurers_inside_other_sic():
    # MS: net interest income 14% of revenue, assets 12.7x equity -> bank; CME: clearing balance, no interest margin
    assert profile_of("6211", 6e10, "MORGAN STANLEY", Annual(net_interest_income=0.14, stockholders_equity=1 / 12.7)) == "BANK"
    assert profile_of("6200", 6e9, "CME GROUP INC.", Annual(stockholders_equity=1 / 6.9)) == "DEFAULT"
    assert profile_of("6211", 5e9, "Robinhood", Annual(net_interest_income=0.34, stockholders_equity=1 / 4.2)) == "DEFAULT"
    # insurance brokers do not underwrite (AON); the ones that do, and asset managers with an insurer, are insurers
    assert profile_of("6411", 1.6e10, "Aon plc", Annual(stockholders_equity=0.2)) == "DEFAULT"
    assert profile_of("6411", 1e9, "Brown & Brown", Annual(premiums_earned=0.01)) == "DEFAULT"
    assert profile_of("6411", 1e10, "Equitable Holdings", Annual(future_policy_benefits=0.06)) == "INSURANCE"
    assert profile_of("6282", 2e10, "Apollo Global Management", Annual(premiums_earned=0.08, future_policy_benefits=0.11)) == "INSURANCE"
    assert profile_of("6331", 1e10, "an underwriter") == "INSURANCE"


def test_non_positive_growth_fails_the_rule_instead_of_missing():
    from src.financials.catalog import NOT_COMPUTABLE, NOT_REPORTED, Value
    node = dict(r("g", "GTE", 0), if_non_positive="fail")
    neg = Value(None, NOT_COMPUTABLE, note="non-positive value")
    assert rules.evaluate(node, Stub(g=neg), "DEFAULT").status == rules.FAIL                     # OGE: FCF < 0
    assert rules.evaluate(r("g", "GTE", 0), Stub(g=neg), "DEFAULT").status == rules.INSUFFICIENT
    gap = Value(None, NOT_COMPUTABLE, note="capex: missing quarter before 2026-03-31")
    assert rules.evaluate(node, Stub(g=gap), "DEFAULT").status == rules.INSUFFICIENT             # a data gap stays one
    assert rules.evaluate(node, Stub(g=Value(None, NOT_REPORTED)), "DEFAULT").status == rules.INSUFFICIENT


def test_strategy_file_errors_stop_the_run(tmp_path):
    good = json.loads(json.dumps(load("mid-large")))
    bad_metric = dict(good, mandate=r("revenue_cagr_7y", "GT", 0))
    p = tmp_path / "bad_metric.json"
    p.write_text(json.dumps(bad_metric), encoding="utf-8")
    with pytest.raises(ValueError, match="revenue_cagr_7y"):
        load(str(p))
    p2 = tmp_path / "bad_hygiene.json"
    p2.write_text(json.dumps(dict(good, hygiene={"exclude_profile": ["BANK"]})), encoding="utf-8")
    with pytest.raises(StrategyError, match="unknown keys"):
        load(str(p2))


def test_transition_zone_passes_with_a_penalty():
    rule = r("dilution", "LTE", 0.02, transition={"band": 0.02, "factor_at_band": 0.6})
    assert rules.evaluate(rule, Stub(dilution=0.01), "DEFAULT").soft == []
    mid = rules.evaluate(rule, Stub(dilution=0.03), "DEFAULT")
    assert mid.passed and mid.soft[0][1] == pytest.approx(0.8)
    assert not rules.evaluate(rule, Stub(dilution=0.045), "DEFAULT").passed
    # an "any" keeps the branch that passes with the smallest penalty
    tree = {"id": "x", "any": [rule, r("fcf", "GTE", 0.1)]}
    assert rules.evaluate(tree, Stub(dilution=0.03, fcf=0.2), "DEFAULT").soft == []
    with pytest.raises(rules.RuleError, match="transition"):
        rules.validate(r("a", "EQ", 1, transition={"band": 1, "factor_at_band": 0.5}), profile_names())


def test_issuers_without_listed_common_stock():
    from tests.financials.test_extraction_and_catalog import Facts
    # CHS: cover with 0 common shares and no weighted average shares (it lists preferred stock)
    f = Facts()
    f.add("EntityCommonStockSharesOutstanding", 0.0, "2026-11-04", form="10-K", unit="shares", tax="dei", filed="2026-11-05")
    f.add("Revenues", 39e9, "2026-08-31", "2025-09-01", form="10-K")
    chs = f.company()
    assert profile_of("5150", 39e9, "CHS INC", chs) == "NO_COMMON"
    # Rockwell Medical also shows 0 on a cover, but reports weighted average shares: it lists common stock
    f.add("WeightedAverageNumberOfDilutedSharesOutstanding", 34e6, "2026-08-31", "2025-09-01", form="10-K", unit="shares")
    assert profile_of("2834", 1e8, "ROCKWELL MEDICAL", f.company()) == "DEFAULT"


def test_exclude_sic_when_filters_loss_or_volatile_biotech_only():
    from src.screening.filter import decide

    strat = load("small")
    spec = {"hygiene": strat["hygiene"], "mandate": strat["mandate"], "inputs": {}, "recency": strat["quality"]["recency"],
            "business_model": strat["quality"]["business_model"]}
    base = {"market_cap": 5e8, "revenue_ttm": 5e7, "revenue_growth_ttm_yoy": 0.25, "diluted_shares_growth_yoy": 0.02,
            "operating_margin_ttm": 0.12, "maintenance_fcf_margin": 0.10, "operating_income_ttm": 6e6,
            "net_debt_to_operating_income": 0.5, "revenue_growth_volatility": 0.15}
    # Commercial profitable biotech (steady revenue) stays inside the universe and passes
    assert decide(Stub(**base), "2834", spec)["passed"] is True
    # Loss-making biotech above 10M$ revenue is excluded by hygiene (exclude_sic_when)
    d_loss = decide(Stub(**dict(base, operating_income_ttm=-2e6, operating_margin_ttm=-0.04)), "2834", spec)
    assert d_loss["failure_type"] == "HYGIENE" and not d_loss["universe"]
    # Milestone spike biotech (>150% YoY) is excluded by hygiene
    d_spike = decide(Stub(**dict(base, revenue_growth_ttm_yoy=3.5)), "2836", spec)
    assert d_spike["failure_type"] == "HYGIENE" and not d_spike["universe"]
    # Non-biotech (e.g. software 7372) with operating loss near breakeven and net cash IS allowed!
    d_saas = decide(Stub(**dict(base, operating_income_ttm=-2e6, operating_margin_ttm=-0.04, net_debt=-5e7)), "7372", spec)
    assert d_saas["passed"] is True


def test_small_cap_excludes_real_estate_sics_rmr_cik_and_revenue_spikes():
    from src.financials.metrics import _rev_growth_spike_ratio

    sm = load("small")
    ml = load("mid-large")
    assert ml["selection"]["auto_threshold"] == 85 and ml["selection"]["manual_threshold"] == 75
    assert sm["selection"]["auto_threshold"] == 85 and sm["selection"]["manual_threshold"] == 75
    spec = {"hygiene": sm["hygiene"], "mandate": sm["mandate"], "inputs": {}, "recency": sm["quality"]["recency"],
            "business_model": sm["quality"]["business_model"]}
    base = {"market_cap": 5e8, "revenue_ttm": 5e7, "revenue_growth_ttm_yoy": 0.25, "diluted_shares_growth_yoy": 0.02,
            "operating_margin_ttm": 0.12, "maintenance_fcf_margin": 0.10, "operating_income_ttm": 6e6,
            "net_debt_to_operating_income": 0.5, "revenue_growth_volatility": 0.15}

    # SIC 65xx (e.g. MLP 6500, AXR 6552) excluded by hygiene in small_cap only
    assert decide(Stub(**base), "6500", spec)["failure_type"] == "HYGIENE"
    assert decide(Stub(**base), "6552", spec)["failure_type"] == "HYGIENE"
    assert "6500" not in (ml["hygiene"].get("exclude_sic_codes") or [])
    # RMR (CIK 0001644378, SIC 8742) excluded by CIK, while legitimate SIC 8742 consultancy passes
    assert decide(Stub(cik="0001644378", **base), "8742", spec)["failure_type"] == "HYGIENE"
    assert decide(Stub(cik="0000851520", **base), "8742", spec)["passed"] is True

    # revenue_growth_spike_ratio calculation: floor 5%, normal case, negative 3Y, missing 3Y
    assert _rev_growth_spike_ratio(Stub(revenue_growth_ttm_yoy=0.60, revenue_per_share_cagr_3y_or_annual=0.20)).value == pytest.approx(3.0)
    assert _rev_growth_spike_ratio(Stub(revenue_growth_ttm_yoy=0.12, revenue_per_share_cagr_3y_or_annual=0.01)).value == pytest.approx(2.4)
    assert _rev_growth_spike_ratio(Stub(revenue_growth_ttm_yoy=0.15, revenue_per_share_cagr_3y_or_annual=-0.05)).value == pytest.approx(3.0)
    assert not _rev_growth_spike_ratio(Stub(revenue_growth_ttm_yoy=0.30)).ok

    # Mandate rule sm_no_revenue_spike: <= 2.5 passes, > 2.5 fails ECONOMIC, missing passes
    assert decide(Stub(**dict(base, revenue_growth_spike_ratio=2.4)), "7372", spec)["passed"] is True
    assert decide(Stub(**dict(base, revenue_growth_spike_ratio=2.6)), "7372", spec)["failure_type"] == "ECONOMIC"
    assert decide(Stub(**base), "7372", spec)["passed"] is True


def test_strategy_hygiene_exclusion_schema_validation(tmp_path):
    good = json.loads(json.dumps(load("small")))
    bad_sic = dict(good, hygiene=dict(good["hygiene"], exclude_sic_codes="6500"))
    p1 = tmp_path / "bad_sic.json"
    p1.write_text(json.dumps(bad_sic), encoding="utf-8")
    with pytest.raises(StrategyError, match="exclude_sic_codes"):
        load(str(p1))
    bad_cik = dict(good, hygiene=dict(good["hygiene"], exclude_ciks=["0001644378"]))
    p2 = tmp_path / "bad_cik.json"
    p2.write_text(json.dumps(bad_cik), encoding="utf-8")
    with pytest.raises(StrategyError, match="exclude_ciks"):
        load(str(p2))
