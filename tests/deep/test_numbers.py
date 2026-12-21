"""Implied return, sensitivity, EPS, coherence of the DCF and base rates, with hand-checked cases."""
import re
from pathlib import Path

import pytest

from src.deep import base_rates as BR
from src.deep import valuation as V

POL = V.Policy(discount_rate=0.09, terminal_growth=0.025, explicit_years=5, fade_years=5)


def test_implied_return_of_a_perpetuity_is_its_yield():
    # zero growth, terminal 0, constant margin: value = cash flow / r, so at a price of 1000 for 100 a year, r = 10 %
    p = V.Policy(0.09, 0.0, 5, 5)
    b = V.Base(revenue=1000, margin=0.1, net_debt=0, shares=1, price=1000)
    assert V.implied_return(b, {"base": (0.0, 0.1)}, p) == pytest.approx(0.10, abs=1e-6)


def test_implied_return_recovers_the_rate_used_to_price():
    b = V.Base(revenue=1000, margin=0.2, net_debt=100, shares=10, price=1)
    for r in (0.07, 0.09, 0.15):
        price = V.value_per_share(b, 0.06, 0.25, V.Policy(r, 0.025, 5, 5))
        priced = V.Base(1000, 0.2, 100, 10, price)
        assert V.implied_return(priced, {"base": (0.06, 0.25)}, POL) == pytest.approx(r, abs=1e-6)


def test_weighted_implied_return_lies_between_the_scenarios():
    b = V.Base(revenue=1000, margin=0.2, net_debt=0, shares=10, price=300)
    sc = {"bear": (-0.02, 0.15), "base": (0.04, 0.2), "bull": (0.08, 0.22)}
    probs = {"bear": 0.25, "base": 0.5, "bull": 0.25}
    single = {k: V.implied_return(b, {k: v}, POL) for k, v in sc.items()}
    w = V.implied_return(b, sc, POL, probs)
    assert single["bear"] < w < single["bull"]


def test_reverse_dcf_by_rate_falls_with_a_lower_rate():
    b = V.Base(revenue=1000, margin=0.2, net_debt=0, shares=10, price=300)
    by = V.reverse_dcf_by_rate(b, POL, 0.01)
    assert list(by) == [0.08, 0.09, 0.10]
    assert by[0.08] < by[0.09] < by[0.10]


def test_sensitivity_moves_one_assumption_at_a_time_and_sorts_by_effect():
    b = V.Base(revenue=1000, margin=0.2, net_debt=0, shares=10, price=300)
    steps = {"revenue_growth": 0.02, "fcf_margin": 0.02, "discount_rate": 0.01, "terminal_growth": 0.01}
    out = V.sensitivity(b, 0.05, 0.2, POL, steps)
    assert [x["effect"] for x in out] == sorted((x["effect"] for x in out), reverse=True)
    m = next(x for x in out if x["variable"] == "fcf_margin")
    assert m["up"] == pytest.approx(V.value_per_share(b, 0.05, 0.22, POL))
    assert m["down"] < m["mid"] < m["up"]
    r = next(x for x in out if x["variable"] == "discount_rate")
    assert r["down"] > r["mid"] > r["up"]      # a lower rate is worth more


def test_eps_uses_the_net_margin_gap_and_the_pace_of_the_shares():
    b = V.Base(revenue=100, margin=0.10, net_debt=0, shares=10, price=1, as_of="2026-08-28", net_margin_gap=0.05, share_change=-0.02)
    r = V.project(b, 0.10, 0.10, POL)[0]
    assert r["period_end"] == "2027-08-28"
    assert r["net_margin"] == pytest.approx(0.15)
    assert r["shares"] == pytest.approx(9.8)
    assert r["eps"] == pytest.approx(110 * 0.15 / 9.8)


def test_implied_sales_to_capital():
    # reinvests 10 % of revenue; grows 10 % a year: revenue 110..161.05, reinvested 0.1 × sum, gained 61.05
    b = V.Base(revenue=100, margin=0.1, net_debt=0, shares=1, price=1, reinvestment_rate=0.10)
    revs = [100 * 1.1 ** t for t in range(1, 6)]
    assert V.implied_sales_to_capital(b, 0.10, 0.1, POL) == pytest.approx((revs[-1] - 100) / (0.1 * sum(revs)))
    assert V.implied_sales_to_capital(V.Base(100, 0.1, 0, 1, 1, reinvestment_rate=-0.02), 0.1, 0.1, POL) is None


def test_base_rate_buckets_and_percentiles():
    edges = [-1.0, 0.0, 0.05, 0.10, 10.0]
    assert BR.bucket(0.07, edges) == "[0.05, 0.1)"
    assert BR.bucket(-5, edges) == "[-1, 0)"
    rows = [{"g0": 0.07, "g_prev": 0.2, "m0": 0.1, "stopped": i % 4 == 0, "g5": i / 100, "dm5": 0.0, "g3": 0.12 if i < 10 else 0.0}
            for i in range(40)]
    cfg = {"growth_buckets": edges, "margin_buckets": [-10.0, 0.0, 0.2, 10.0], "min_observations": 30}
    out = {(n, b): c for n, b, k, c in BR.compute(rows, cfg)}
    g = out[("growth", "[0.05, 0.1)")]
    assert g["stopped"] == pytest.approx(0.25)
    assert g["p50"] == pytest.approx(0.20)
    assert BR.percentile(g, 0.39) == pytest.approx(39 / 40)
    assert out[("reacceleration", "[0.1, 10) → [0.05, 0.1)")]["share_above_10pct"] == pytest.approx(10 / 40)


def test_repurchase_table_average_price():
    from src.deep.capital import repurchase_rows

    text = ("Period Total Number of Shares Repurchased\nAverage Price Paid Per Share\nTotal Number of Shares Purchased as Part of "
            "Publicly Announced Plans\n(in millions, except average price per share)\nMay 30—June 26, 2026 2.9 $ 221.95 2.9 $ 26,146\n"
            "June 27—July 24, 2026 3.1 $ 219.90 3.1 $ 25,456\nShares repurchased — $ — — $ —\nTotal 6.0 6.0\nJuly 1, 2027 9.9 $ 1.00")
    assert repurchase_rows(text) == [("May 30—June 26, 2026", 2.9, 221.95), ("June 27—July 24, 2026", 3.1, 219.90)]
    one_per_line = ("Total Number of\nShares\nRepurchased (1)\nWeighted\nAverage Price per\nShare\nDollar Value of\nShares\n"
                    "July 1 - July 31, 2026\n1,240,372\n$ 102.52\n$ 127,167\nAugust 1 - August 31, 2026\n1,214,678\n92.30\n112,111\n"
                    "Total\n3,195,823\n93.65\n")
    assert repurchase_rows(one_per_line) == [("July 1 - July 31, 2026", 1240372.0, 102.52), ("August 1 - August 31, 2026", 1214678.0, 92.30)]


def test_numbers_of_a_datum_must_be_in_its_quote():
    from src.deep.read import number_in

    q = "Fiscal 2027 revenue of $6.075 to $6.125 billion and GAAP EPS of $(0.12) to $3.40; gross margin down 120 basis points"
    assert number_in(6.075e9, q) and number_in(6125000000, q) and number_in(3.40, q) and number_in(-0.12, q)
    assert number_in(0.012, q) and number_in(None, q)
    assert not number_in(7.2e9, q)
    assert not number_in(6.075e9, "Revenue for the year was 6.075.")
    assert not number_in(0.12, "The company has 12 employees.")
    assert not number_in(True, "Net income was $1 per share.")
    assert not number_in(0.12, "GAAP loss was $(0.12).")
    assert number_in(61e9, "Quarterly revenue of $58-61 billion.")
    assert not number_in(61, "Quarterly revenue of $58-61 billion.")
    assert number_in(61e9, "Quarterly revenue of $58-61 billion.", "usd")
    assert not number_in(2026, "In 2026 revenue rose to $25 million.", "usd")
    assert number_in(-2.4e6, "(in millions) Allocation of 2025 Amount $ (2.4 )", "usd")
    assert not number_in(4900, "(in thousands) Amount $ 4,900", "usd")
    assert number_in(4.9e6, "(in thousands) Amount $ 4,900", "usd")


def test_heading_of_the_scenario_signposts():
    from src.deep.invalidation import heading

    assert heading({"bear": ["TRIGGERED", "OK"], "base": ["OK", "OK"], "bull": ["OK"]}) == "bear"
    assert heading({"bear": ["TRIGGERED"], "base": ["TRIGGERED"]}) is None
    assert heading({"bear": ["OK"], "base": ["NO_DATA"]}) is None


def test_every_signal_of_the_code_serves_a_question():
    """Every signal DEEP produces must exist in config/deep.json['variables'], every catalog variable
    must be referenced by at least one strategy profile in config/deep_strategies/, and every
    checklist test signal in every profile must exist in the catalog."""
    from src.deep.config import all_profiles, load, profile_signals

    catalog = load()["variables"]
    profiles = all_profiles()
    assert profiles, "no hay perfiles de estrategia en config/deep_strategies/"
    names = set()
    for f in Path("src/deep").glob("*.py"):
        names |= set(re.findall(r'Signal\(\s*"([a-z_0-9]+)"', f.read_text(encoding="utf-8")))
        names |= set(re.findall(r'\(\s*"([a-z_0-9]+)", sig', f.read_text(encoding="utf-8")))
    names |= {"risk_factors_changed_share", "mdna_changed_share", "industry_book_to_revenue_change",
              "industry_inventory_to_revenue_change", "customer_max_revenue_share", "customer_max_receivables_share"}
    missing = sorted(n for n in names if n not in catalog)
    assert not missing, f"variables sin definir en config/deep.json: {missing}"
    used_anywhere = set().union(*(profile_signals(p) for p in profiles.values()))
    unused = sorted(v for v in catalog if v not in used_anywhere)
    assert not unused, f"variables sin uso en ningún perfil de config/deep_strategies/: {unused}"
    for sid, prof in profiles.items():
        for t in ((prof.get("checklist") or {}).get("tests") or {}).values():
            assert t["signal"] in catalog, f"{sid}: señal de checklist desconocida {t['signal']}"
            assert t.get("label"), f"{sid}: falta label en test de checklist {t}"


def test_one_off_amounts_read_from_tables_in_thousands_are_scaled():
    from src.deep.stated import GAIN, scaled

    assert scaled(87_900, 1.48e9) == 87_900_000          # a quarter of 1,480 M$: 87,900 is «in thousands»
    assert scaled(70e6, 6.6e9) == 70e6
    assert GAIN.search("IEEPA tariff net refunds") and not GAIN.search("Acquisition-related expenses")


def test_base_rates_keep_each_52_53_week_year_apart(tmp_path):
    """A year ending on 1 January 2022 and the next one ending on 31 December 2022 are two observations."""
    import json
    import zipfile
    from datetime import date, timedelta

    ends = [("2017-01-01", 100.0), ("2017-12-31", 110.0), ("2018-12-30", 121.0), ("2019-12-29", 133.1),
            ("2021-01-02", 146.41), ("2022-01-01", 161.05), ("2022-12-31", 177.16), ("2023-12-30", 194.87)]
    rows = []
    for end, val in ends:
        e = date.fromisoformat(end)
        rows.append({"start": (e - timedelta(days=363)).isoformat(), "end": end, "val": val * 1e6, "form": "10-K",
                     "filed": (e + timedelta(days=50)).isoformat()})
    zp = tmp_path / "facts.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("CIK0000000001.json", json.dumps({"facts": {"us-gaap": {"Revenues": {"units": {"USD": rows}}}}}))
    cfg = {"horizon_years": 5, "first_year": 2010, "min_revenue_usd": 1e6}
    obs = BR.company_rows((str(zp), "CIK0000000001.json", "2026-06-30", cfg, ["Revenues"]))
    # FY2017-FY2020 have a prior year; only FY2017-FY2018 reach FY+5 before filings stop (the others are `stopped`)
    assert [r["g0"] for r in obs] == pytest.approx([0.10] * 4, abs=1e-4)
    assert [r.get("g5") for r in obs if not r["stopped"]] == pytest.approx([0.10] * 2, abs=1e-4)
    pit = BR._pit_company_chunk((str(zp), ["CIK0000000001.json"], ["2026-06-30"], cfg, ["Revenues"]))["2026-06-30"]
    assert [r["g0"] for r in pit] == pytest.approx([0.10] * 4, abs=1e-4)
    assert [r.get("g5") for r in pit if not r["stopped"]] == pytest.approx([0.10] * 2, abs=1e-4)
