"""Behaviour of the historical study: statistics, labels, point-in-time size and the loss-inclusive ROIC."""
import numpy as np
import pandas as pd
import pytest

from src.financials.catalog import Company
from src.financials.facts import extract
from src.study import stats as S
from src.study.analysis import label
from src.study.panel import float_at, size_threshold
from tests.financials.test_extraction_and_catalog import Facts


def test_auc_perfect_inverse_and_ties():
    assert S.auc([1, 2, 3, 4], [False, False, True, True]) == 1.0
    assert S.auc([4, 3, 2, 1], [False, False, True, True]) == 0.0
    assert S.auc([1, 1, 1, 1], [False, True, False, True]) == 0.5
    assert S.auc([1, np.nan, 3], [False, True, True]) == 1.0          # NaN left out


def test_stratified_auc_ignores_level_differences_between_strata():
    # Inside each stratum the variable separates perfectly; pooled, the levels would mix the strata.
    score = [10, 11, 1, 2]
    lab = [False, True, False, True]
    assert S.auc(score, lab) == 0.75
    assert S.stratified_auc(score, lab, ["a", "a", "b", "b"]) == 1.0


def test_spearman_and_percentiles():
    assert S.spearman(list(range(20)), [x * x for x in range(20)]) == pytest.approx(1.0)
    p = S.percentile_within([5, 1, 3, 100, 200], ["x", "x", "x", "y", "y"])
    assert list(p) == [1.0, 0.0, 0.5, 0.0, 1.0]


def test_logistic_recovers_the_sign():
    rng = np.random.default_rng(0)
    x = rng.normal(size=(400, 2))
    y = (x[:, 0] - 0.5 * x[:, 1] + rng.normal(scale=0.5, size=400) > 0).astype(float)
    w = S.logistic_fit(x, y, l2=1.0)
    assert w[1] > 0 > w[2]
    assert S.auc(S.logistic_predict(w, x), y.astype(bool)) > 0.9


def test_labels_are_unknown_when_the_outcome_cannot_decide():
    df = pd.DataFrame({
        "h5_alive": [True, True, True, False, True],
        "h5_rev_cagr": [0.15, 0.15, 0.05, 0.20, 0.15],
        "h5_roic_end": [0.20, 0.08, np.nan, 0.30, np.nan],
        "h5_roic_change": [0.01, -0.05, np.nan, 0.05, np.nan],
    })
    spec = {"rev_cagr_min": 0.10, "roic_end_min": 0.12, "roic_change_min": -0.02}
    y = label(df, 5, spec)
    assert y[0] is True and y[1] is False
    assert y[2] is False                     # growth alone already fails: known even without ROIC
    assert pd.isna(y[3])                     # gone before the horizon
    assert pd.isna(y[4])                     # grew, but ROIC unknown
    fade = label(df, 5, {"rev_cagr_below": 0.03, "roic_end_below": 0.05})
    assert fade[0] is False and pd.isna(fade[4])


def test_public_float_is_point_in_time():
    floats = [("2014-06-30", "2015-02-20", 5e9), ("2015-06-30", "2016-02-20", 9e9)]
    assert float_at(floats, "2015-06-30", 550) == ("2014-06-30", 5e9)      # the 2016 cover is not filed yet
    assert float_at(floats, "2016-06-30", 550) == ("2015-06-30", 9e9)
    assert float_at(floats, "2018-06-30", 550) is None                    # too old
    floats.append(("2015-06-30", "2016-07-01", 7e9))
    assert float_at(floats, "2016-06-30", 550) == ("2015-06-30", 9e9)
    assert float_at(floats, "2016-07-01", 550) == ("2015-06-30", 7e9)


def test_size_threshold_follows_the_market_level():
    spy = pd.Series([100.0, 400.0], index=pd.to_datetime(["2012-06-29", "2026-11-20"]))
    pop = {"min_market_cap_usd": 4e9, "reference_date": "2026-11-20"}
    assert size_threshold(spy, "2012-06-30", pop) == pytest.approx(1e9)


def _annual(f, tag, vals, start_year=2021, form="10-K"):
    for i, v in enumerate(vals):
        y = start_year + i
        f.add(tag, v, f"{y}-12-31", f"{y}-01-01", form=form, filed=f"{y + 1}-02-20")


def _instant(f, tag, vals, start_year=2021):
    for i, v in enumerate(vals):
        y = start_year + i
        f.add(tag, v, f"{y}-12-31", form="10-K", filed=f"{y + 1}-02-20")


def _company(f, cutoff="2025-06-30"):
    return Company(extract(f.root, cutoff, "0000000001"), {}, "TST", cutoff)


def _growing_from_losses():
    f = Facts()
    _annual(f, "Revenues", [100.0, 150.0, 220.0, 300.0])
    _annual(f, "OperatingIncomeLoss", [-20.0, -5.0, 10.0, 40.0])
    _annual(f, "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", [-20.0, -5.0, 10.0, 40.0])
    _instant(f, "Assets", [200.0, 220.0, 240.0, 260.0])
    _instant(f, "LiabilitiesCurrent", [20.0, 20.0, 20.0, 20.0])
    return f


def test_roic_with_losses_gives_a_rising_trend_from_losses():
    c = _company(_growing_from_losses())
    s = [v for _, _, v in c.get("roic_with_losses_annual").value]
    assert s[-1] is None                                   # the first year has no previous capital
    vals = [v for v in s if v is not None]
    assert vals[-1] < 0 < vals[0]                          # from losses (oldest) to profit (latest)
    assert vals == sorted(vals, reverse=True)
    assert c.get("nopat_with_losses_annual").value[-1][2] == pytest.approx(-20.0 * 0.79)


def test_leverage_with_losses_and_acquisitions():
    f = _growing_from_losses()
    _annual(f, "PaymentsToAcquireBusinessesNetOfCashAcquired", [0.0, 30.0, 0.0, 15.0])
    c = _company(f)
    assert c.value("acquisitions_to_revenue_3y") == pytest.approx(45.0 / 300.0)
    _instant(f, "LongTermDebtNoncurrent", [60.0, 70.0, 80.0, 80.0])
    _instant(f, "CashAndCashEquivalentsAtCarryingValue", [0.0, 0.0, 0.0, 0.0])
    assert _company(f).value("net_debt_to_operating_income_or_loss") == pytest.approx(80.0 / 40.0)   # profitable: the ratio
    g = Facts()
    _annual(g, "Revenues", [100.0, 120.0])
    _annual(g, "OperatingIncomeLoss", [-10.0, -5.0])
    _instant(g, "Assets", [200.0, 210.0])
    _instant(g, "LongTermDebtNoncurrent", [80.0, 90.0])
    assert _company(g).value("net_debt_to_operating_income_or_loss") == 10.0       # debt and losses: the worst
    h = Facts()
    _annual(h, "Revenues", [100.0, 120.0])
    _annual(h, "OperatingIncomeLoss", [-10.0, -5.0])
    _instant(h, "Assets", [200.0, 210.0])
    _instant(h, "CashAndCashEquivalentsAtCarryingValue", [50.0, 60.0])
    assert _company(h).value("net_debt_to_operating_income_or_loss") == -1.0       # losses but net cash


def test_growth_volatility_aggregate():
    from src.scoring.aggregate import change_std

    steady = [(2025, "2025-12-31", 121.0), (2024, "2024-12-31", 110.0), (2023, "2023-12-31", 100.0), (2022, "2022-12-31", 100.0 / 1.1)]
    assert change_std(steady, {})[0] == pytest.approx(0.0, abs=1e-9)
    bumpy = [(2025, "", 150.0), (2024, "", 100.0), (2023, "", 110.0), (2022, "", 100.0)]
    assert change_std(bumpy, {})[0] > 0.2
    assert change_std(bumpy[:3], {})[0] is None            # fewer than 3 changes


def test_implied_return_rises_with_growth_and_falls_with_price():
    from src.scoring.valuation import implied_return

    base = implied_return(5.0, 100.0, 0.0, 0.025, 10, 0.25)
    assert 0.06 < base < 0.08
    assert implied_return(5.0, 100.0, 0.15, 0.025, 10, 0.25) > base
    assert implied_return(5.0, 200.0, 0.0, 0.025, 10, 0.25) < base
    assert implied_return(5.0, 100.0, 0.60, 0.025, 10, 0.25) == implied_return(5.0, 100.0, 0.25, 0.025, 10, 0.25)
    assert implied_return(-1.0, 100.0, 0.1, 0.025, 10, 0.25) is None


def test_traded_price_undoes_later_splits_and_total_return_uses_adjusted_close():
    from src.study.prices import Prices, total_return, traded_price

    long = pd.DataFrame({"date": pd.to_datetime(["2020-06-30", "2021-06-30", "2021-07-20", "2022-06-30"]),
                         "ticker": "X", "close": [25.0, 50.0, 52.0, 60.0], "adj": [24.0, 48.0, 50.0, 60.0],
                         "split": [0.0, 0.0, 4.0, 0.0]})
    px = Prices(long)
    assert traded_price(px, "X", "2021-06-30") == ("2021-06-30", 200.0)          # before the 4:1 split
    assert traded_price(px, "X", "2022-06-30") == ("2022-06-30", 60.0)
    assert traded_price(px, "X", "2023-06-30") is None                           # no recent close
    assert total_return(px, "X", "2020-06-30", "2022-06-30") == pytest.approx(1.5)


def test_inflection_variables_work_with_operating_losses():
    from src.study.variables import VARIABLES

    f = Facts()
    _annual(f, "Revenues", [100.0, 140.0])
    _annual(f, "GrossProfit", [70.0, 105.0])              # +50 % gross profit
    _annual(f, "OperatingIncomeLoss", [-30.0, -15.0])     # opex: 100 -> 120 (+20 %), operating margin: -30 % -> -10.7 %
    _instant(f, "Assets", [200.0, 220.0])
    _instant(f, "CashAndCashEquivalentsAtCarryingValue", [80.0, 90.0])
    _instant(f, "LongTermDebtNoncurrent", [20.0, 20.0])
    c = _company(f, cutoff="2023-06-30")
    assert VARIABLES["opex_leverage_1y"](c, {}) == pytest.approx(0.50 - 0.20, abs=1e-6)
    assert VARIABLES["net_cash_to_assets"](c, {}) == pytest.approx(70.0 / 220.0, abs=1e-6)
    assert VARIABLES["op_margin_latest"](c, {}) == pytest.approx(-15.0 / 140.0, abs=1e-3)


def test_inflection_label_and_multicondition_gate():
    from src.study.returns import apply_gate

    df = pd.DataFrame({
        "h3_alive": [True, True, True, True],
        "h3_rev_per_share_cagr": [0.18, 0.20, 0.15, 0.25],
        "h3_rev_cagr": [0.20, 0.22, 0.16, 0.30],
        "h3_roic_end": [0.06, 0.18, 0.04, 0.15],
        "h3_roic_change": [0.10, 0.01, -0.05, 0.02],
        "h3_op_margin_end": [0.05, 0.15, -0.02, 0.12],
        "h3_op_margin_change": [0.12, 0.01, -0.04, 0.02],
        "h3_shares_cagr": [0.02, 0.01, 0.03, 0.15],
        "profile": ["DEFAULT", "CYCLICAL", "DEFAULT", "DEFAULT"],
        "deflated_float": [120e6, 500e6, 200e6, 900e6],
    })
    spec = {
        "use_per_share_growth": True,
        "rev_cagr_min": 0.12,
        "roic_or_margin_inflection": {
            "roic_high_min": 0.14, "roic_high_change_min": -0.02,
            "roic_inflect_end_min": 0.10, "roic_inflect_change_min": 0.04,
            "op_margin_change_min": 0.05, "op_margin_end_min": 0.02,
        },
    }
    y = label(df, 3, spec)
    assert y[0] is True        # operating margin inflected +12 pts to +5 %
    assert y[1] is True        # already high ROIC 18 %
    assert y[2] is False       # neither high ROIC nor inflection
    fade = label(df, 3, {"rev_cagr_below": 0.03, "roic_end_below": 0.03, "shares_cagr_above": 0.10})
    assert fade[0] is False and fade[3] is True     # heavy 15%/yr dilution fails
    sub = apply_gate(df, {"all": [{"variable": "profile", "not_in": ["CYCLICAL"]}, {"variable": "deflated_float", "max": 300e6}]})
    assert list(sub.index) == [0, 2]


def test_small_cap_catalog_metrics():
    f = Facts()
    _annual(f, "Revenues", [100.0, 120.0, 150.0, 180.0])
    f.quarters("Revenues", [45.0, 45.0, 45.0, 45.0], last_end="2024-12-31")
    f.quarters("GrossProfit", [31.5, 31.5, 31.5, 31.5], last_end="2024-12-31")
    f.quarters("OperatingIncomeLoss", [4.5, 4.5, 4.5, 4.5], last_end="2024-12-31")
    f.quarters("ResearchAndDevelopmentExpense", [9.0, 9.0, 9.0, 9.0], last_end="2024-12-31")
    f.quarters("ShareBasedCompensation", [1.575, 1.575, 1.575, 1.575], last_end="2024-12-31")
    f.quarters("NetCashProvidedByUsedInOperatingActivities", [7.5, 7.5, 7.5, 7.5], last_end="2024-12-31")
    f.quarters("PaymentsToAcquirePropertyPlantAndEquipment", [2.5, 2.5, 2.5, 2.5], last_end="2024-12-31")
    f.quarters("DepreciationAndAmortization", [1.75, 1.75, 1.75, 1.75], last_end="2024-12-31")
    _instant(f, "Assets", [150.0, 170.0, 200.0, 220.0])
    _instant(f, "CashAndCashEquivalentsAtCarryingValue", [60.0, 70.0, 80.0, 90.0])
    _instant(f, "LongTermDebtNoncurrent", [20.0, 20.0, 20.0, 20.0])
    c = _company(f, cutoff="2025-03-15")
    # TTM: rev=180, gp=126, oi=18, rnd=36, sbc=6.3, ocf=30, capex=10, da=7 -> maint_fcf = 30 - 7 - 6.3 = 16.7
    assert c.value("pre_rnd_operating_margin_ttm") == pytest.approx((18.0 + 36.0) / 180.0, abs=1e-4)
    assert c.value("pre_rnd_maintenance_fcf_ttm") == pytest.approx(16.7 + 36.0, abs=1e-4)
    assert c.value("sbc_to_gross_profit_ttm") == pytest.approx(6.3 / 126.0, abs=1e-4)
    assert c.value("net_cash_to_assets") == pytest.approx((90.0 - 20.0) / 220.0, abs=1e-4)
    assert c.value("revenue_growth_volatility") is not None and c.value("revenue_growth_volatility") < 0.05


def test_outcome_adjusts_shares_cagr_for_split_between_cohorts(tmp_path, monkeypatch):
    import json
    from src.financials import splits as fin_splits
    from src.study import panel as P

    cik = "0009990077"
    reg = tmp_path / "splits.json"
    reg.write_text(json.dumps({
        "version": 1,
        "complete": True,
        "by_cik": {
            cik: {
                "events": [
                    {"effective_date": "2023-01-15", "ratio": 2.0, "event_type": "split", "source": "yahoo"},
                ],
                "ipo_date": None,
                "discrepancies": [],
            }
        },
    }), encoding="utf-8")
    monkeypatch.setenv("FEDERALES_SPLITS_PATH", str(reg))
    fin_splits.clear_cache()

    f = Facts()
    # 2022 pre-split: 100M shares, $200M rev; 2024 post-split: 200M shares (same real count), $242M rev (+10%/yr)
    f.quarters("Revenues", [50.0, 50.0, 50.0, 50.0], last_end="2022-03-31")
    f.quarters("WeightedAverageNumberOfDilutedSharesOutstanding", [100.0, 100.0, 100.0, 100.0], last_end="2022-03-31", unit="shares")
    f.quarters("Revenues", [60.5, 60.5, 60.5, 60.5], last_end="2024-03-31")
    f.quarters("WeightedAverageNumberOfDilutedSharesOutstanding", [200.0, 200.0, 200.0, 200.0], last_end="2024-03-31", unit="shares")
    data = f.root

    old_end = P._W.get("data_end")
    P._W["data_end"] = "2025-12-31"
    try:
        memo = {}
        c0 = P._company(data, cik, "2022-06-30", memo)
        out = P._outcome(data, cik, c0, "2022-06-30", 2, {"population": {"active_max_days": 450}}, memo)
        assert out["h2_alive"] is True
        assert out["h2_shares_cagr"] == pytest.approx(0.0, abs=1e-3)
        assert out["h2_rev_per_share_cagr"] == pytest.approx(0.10, abs=1e-2)
    finally:
        if old_end is None:
            P._W.pop("data_end", None)
        else:
            P._W["data_end"] = old_end
        fin_splits.clear_cache()


def test_unavailable_future_return_never_promotes_a_lower_ranked_company():
    from src.study.returns import portfolio

    df = pd.DataFrame({"t0": ["2022-06-30"] * 3, "cik": ["A", "B", "C"],
                       "ret_1y": [None, 0.1, 0.5], "excess_1y": [None, 0.05, 0.45]})
    result = portfolio(df, np.array([3, 2, 1]), 2, ["2022-06-30"])
    assert result["picks"]["cik"].tolist() == ["A", "B"]
    assert result["missing_returns"] == 1
    assert result["n_years"] == 0 and result["cagr"] is None


def test_later_float_cannot_promote_company_into_backtest_history(monkeypatch):
    from types import SimpleNamespace
    from src.study import backtest, panel, prices
    from src.screening import parallel
    from src.fetch import sec_universe

    dates = ["2020-06-30", "2021-06-30"]
    cfg = {"population": {"reference_date": dates[-1], "max_float_age_days": 365},
           "backtest": {"cohorts": dates, "candidate_min_market_cap_usd": 100}}
    scan = pd.DataFrame([dict(cik="1", name="Test", us_gaap=True,
                              floats='[["2020-03-31","2020-05-01",99],["2021-03-31","2021-05-01",100]]')])
    spy = pd.Series([100, 100], index=pd.to_datetime(dates))
    monkeypatch.setattr(panel, "scan", lambda cfg, rebuild: scan)
    monkeypatch.setattr(panel, "spy_close", lambda until, offline: spy)
    monkeypatch.setattr(panel, "universe_tickers", lambda: {"1": "ABC"})
    monkeypatch.setattr(panel, "price_history", lambda *args, **kwargs: SimpleNamespace(last_date=lambda: dates[-1]))
    monkeypatch.setattr(sec_universe, "load_sic_codes", lambda: {})
    monkeypatch.setattr(prices, "traded_price", lambda px, ticker, when: (when, 100))
    processed = []

    def capture(fn, tasks, **kwargs):
        for chunk, _, _ in tasks:
            processed.extend(d for company in chunk for d in company["prices"])
        return []

    monkeypatch.setattr(parallel, "parallel_map", capture)
    backtest.run(cfg, [], 1, offline=True, rebuild=True)
    assert processed == [dates[-1]]


def test_spy_offline_refuses_insufficient_history_without_downloading(tmp_path, monkeypatch):
    from src.study import panel

    monkeypatch.setattr(panel.settings, "CACHE_DIR", tmp_path)
    (tmp_path / "study").mkdir()
    (tmp_path / "study" / "spy_close.csv").write_text("date,spy_close\n2026-01-02,100\n")
    assert panel.spy_close("2026-01-02", offline=True).iloc[0] == 100
    with pytest.raises(FileNotFoundError):
        panel.spy_close("2026-02-02", offline=True)


def test_scan_follows_zip_content_and_explicit_rebuild(tmp_path, monkeypatch):
    import zipfile
    from src.study import panel
    from src.screening import parallel

    path = tmp_path / "facts.zip"
    monkeypatch.setattr(panel.settings, "FACTS_ZIP_PATH", path)
    monkeypatch.setattr(panel.settings, "CACHE_DIR", tmp_path)
    calls = []

    def fake_scan(fn, tasks, **kwargs):
        calls.append(path.stat().st_size)
        with zipfile.ZipFile(path) as z:
            yield [{"cik": z.namelist()[0][3:13]}]

    monkeypatch.setattr(parallel, "parallel_map", fake_scan)
    for cik in ("0000000001", "0000000002"):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr(f"CIK{cik}.json", "{}")
        assert panel.scan({"study_id": "TEST"}).cik.tolist() == [cik]
    panel.scan({"study_id": "TEST"})
    panel.scan({"study_id": "TEST"}, rebuild=True)
    assert len(calls) == 3 and len(set(calls)) == 1


def test_proposed_variables_use_training_period_coverage_only():
    from src.study.analysis import add_percentiles, variable_table

    df = pd.DataFrame({"t0": ["2011-06-30"] * 60 + ["2017-06-30"] * 60,
                       "rev_cagr_3y": [0.2] * 120, "roic_latest": [0.1] * 120, "ff12": ["Tech"] * 120,
                       "growth": [None] * 30 + list(range(90))})
    cfg = {"cohorts": {"train": ["2011-06-30"], "test": ["2017-06-30"], "regimes": {}},
           "analysis": {"quantiles": 5}, "variables": {"items": {"growth": {"group": "g", "label": "g"}}}}
    y = pd.Series([True, False] * 60)
    row = variable_table(add_percentiles(df, ["growth"]), cfg, y, ~y).iloc[0]
    assert row.coverage == 0.75
    assert row.train_coverage == 0.5


@pytest.mark.parametrize("enterprise", [-1, 0, 1])
def test_nonpositive_ev_cannot_be_floored_into_an_investable_multiple(enterprise):
    from types import SimpleNamespace
    from src.study import variables

    class Balance:
        def get(self, key):
            return SimpleNamespace(ok=True, value=enterprise if key == "enterprise_value" else 100)

        def value(self, key):
            return 100

    value = variables._sales_to_ev(Balance(), {})
    assert value == (2 if enterprise > 0 else None)
