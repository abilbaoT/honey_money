"""Behaviour of the score engine with known cases, and proof that every parameter of a strategy has an effect.

The synthetic companies are stubs of the catalog (src/financials/catalog.Company): they return given values for
the metrics a strategy names, so the inputs go through the same code as a real run (src/scoring/inputs.py).
"""
import copy
import json
import math
import random

import pytest

from src.financials.catalog import NOT_APPLICABLE, NOT_COMPUTABLE, NOT_REPORTED, OK, Value
from src.scoring import integrity, penalties, quality, selection
from src.scoring.engine import score_universe
from src.scoring.inputs import compute_all, specs
from src.screening.filter import decide
from src.strategy import load

INDUSTRIES = ["BusEq", "Shops", "Manuf", "Hlth", "Other"]
SICS = ["7372", "5311", "3560", "2834", "2836", "1311", "4911", "7389"]


# ---------------------------------------------------------------------------
# Synthetic universe
# ---------------------------------------------------------------------------

class Stub:
    def __init__(self, values, foreign=False, cik=None):
        self.values = values
        self.facts = type("F", (), {"is_foreign": foreign, "cik": cik})()

    def get(self, name):
        v = self.values.get(name)
        if isinstance(v, Value):
            return v
        return Value(v, OK, "2026-06-30") if v is not None else Value(None, NOT_REPORTED)

    def value(self, name):
        v = self.get(name)
        return v.value if v.ok else None

    def annual_latest(self, concept):
        return Value(None, NOT_REPORTED)


def _series(level, growth, noise, rnd, n=6, positive=False):
    out, v = [], level
    for i in range(n):
        year = 2026 - i
        x = v * (1 + rnd.gauss(0, noise)) if positive else v + rnd.gauss(0, noise)
        out.append((year, f"{year}-06-30", x))
        v = v / (1 + growth) if positive else v - growth * 0.02
    return out


def synthetic_company(i, names, rnd):
    """Values for every catalog metric in `names`; a latent quality drives margins, growth and multiples."""
    latent = rnd.random()
    vals = {}
    for n in names:
        if n.endswith("_annual") and rnd.random() < 0.06:
            vals[n] = None
        elif n.endswith("_annual") and not n.endswith("_or_annual"):
            if n in ("revenue_annual", "shares_diluted_weighted_avg_annual", "cfo_before_working_capital_annual",
                     "revenue_per_share_annual", "fcf_per_share_annual"):
                g = rnd.uniform(-0.1, 0.4) * (latent if n != "shares_diluted_weighted_avg_annual" else rnd.uniform(-0.2, 0.3))
                vals[n] = _series(1e9 * rnd.uniform(0.5, 5), g, rnd.uniform(0.0, 0.15), rnd, positive=True)
            else:
                vals[n] = _series(0.05 + 1.0 * latent + rnd.gauss(0, 0.08), rnd.uniform(-1, 1), rnd.uniform(0.0, 0.12), rnd)
        elif n == "piotroski_f_score":
            vals[n] = float(rnd.randint(0, 9)) if rnd.random() < 0.9 else None
        elif n in ("ebitda_ttm", "operating_income_ttm"):
            vals[n] = rnd.uniform(-0.6, 1.0) if rnd.random() < 0.9 else None
        elif n in ("fcf_positive_years_share", "maintenance_fcf_positive_years_share"):
            vals[n] = rnd.choice([0.0, 0.2, 0.4, 0.6, 0.8, 1.0]) if rnd.random() < 0.95 else None
        elif n == "debt_funded_payout_excess":
            vals[n] = rnd.uniform(1.1, 2.5) if rnd.random() < 0.25 else 0.0
        elif n == "reinvestment_to_da_ttm":
            vals[n] = rnd.uniform(0.2, 2.0) if rnd.random() < 0.9 else Value(None, NOT_APPLICABLE)
        elif n == "dividend_coverage_ttm":
            r = rnd.random()
            vals[n] = rnd.uniform(0.3, 4.5) if r < 0.55 else (Value(None, NOT_REPORTED) if r < 0.7 else Value(None, NOT_APPLICABLE))
        elif n == "dividend_cuts_5y":
            r = rnd.random()
            vals[n] = float(rnd.choices([0, 1, 2], weights=[0.75, 0.18, 0.07])[0]) if r < 0.55 else (Value(None, NOT_REPORTED) if r < 0.7 else Value(None, NOT_APPLICABLE))
        elif n == "shareholder_yield_ttm":
            vals[n] = rnd.uniform(-0.04, 0.12) if rnd.random() < 0.8 else Value(None, NOT_REPORTED)
        elif n == "operating_income_latest_fy_positive":
            vals[n] = float(rnd.random() < 0.85)
        elif n == "cash_runway_months":
            vals[n] = rnd.uniform(3, 70) if rnd.random() < 0.4 else Value(None, NOT_APPLICABLE, note="does not burn cash")
        elif n == "ev_to_gross_profit":
            vals[n] = math.exp(1.0 + 2.5 * latent + rnd.gauss(0, 0.25))
        elif n.endswith("_to_ev"):
            vals[n] = rnd.uniform(-0.05, 0.12) * (1.2 - latent)
        elif n == "net_debt_to_operating_income_or_loss":
            vals[n] = rnd.choice([-1.0, 10.0]) if rnd.random() < 0.15 else rnd.uniform(-5, 9)
        elif n in ("net_debt_to_operating_income", "net_debt_to_ebitda"):
            vals[n] = rnd.uniform(-1.5, 8) if rnd.random() < 0.9 else None
        elif n == "interest_coverage":
            vals[n] = rnd.uniform(0.5, 40) if rnd.random() < 0.8 else None
        elif n == "net_cash_to_assets":
            vals[n] = rnd.uniform(-0.6, 0.6) if rnd.random() < 0.95 else None
        elif n == "revenue_growth_ttm_yoy":
            vals[n] = (rnd.uniform(0.7, 1.5) if rnd.random() < 0.08 else (-0.05 + 0.4 * latent + rnd.gauss(0, 0.08))) if rnd.random() < 0.9 else None
        elif n == "revenue_growth_spike_ratio":
            vals[n] = rnd.uniform(0.3, 4.5) if rnd.random() < 0.9 else None
        elif n == "accruals_to_assets":
            vals[n] = rnd.uniform(-0.15, 0.2)
        elif n == "market_cap":
            vals[n] = 10 ** rnd.uniform(8, 11.5)
        elif n.startswith("fcf_share_cagr_3y") and rnd.random() < 0.15:   # negative cash flow at one end: data exist
            vals[n] = Value(None, NOT_COMPUTABLE, note="non-positive value")
        else:
            vals[n] = -0.05 + 0.4 * latent + rnd.gauss(0, 0.08) if rnd.random() < 0.9 else None
    vals["market_cap"] = 10 ** rnd.uniform(8, 11.5)
    vals["enterprise_value"] = vals["market_cap"] * rnd.uniform(0.2, 1.5)
    if "owner_earnings_ttm" in names:          # a cash flow in dollars, on the scale of the company's value
        vals["owner_earnings_ttm"] = vals["market_cap"] * rnd.uniform(-0.02, 0.10) if rnd.random() < 0.9 else None
    if "pre_rnd_maintenance_fcf_ttm" in names:
        vals["pre_rnd_maintenance_fcf_ttm"] = vals["market_cap"] * rnd.uniform(-0.02, 0.12) if rnd.random() < 0.9 else None
    vals["revenue_ttm"] = 10 ** rnd.uniform(6, 10)
    vals["cash_burning"] = rnd.random() < (0.8 if (vals.get("ebitda_ttm") or 0) <= 0 else 0.1)
    if "fcf_ttm" in names:                     # the sign follows the cash burn, as in the catalog
        sign = -1.0 if vals["cash_burning"] else 1.0
        vals["fcf_ttm"] = sign * rnd.uniform(0.01, 0.5) if rnd.random() < 0.9 else None
    if vals.get("fcf_ttm", 0.0) is None:       # the runway needs the cash flow
        vals["cash_runway_months"] = Value(None, NOT_COMPUTABLE, note="fewer than 3 quarters with cash flow and capex")
    elif vals["cash_burning"]:
        vals["cash_runway_months"] = rnd.uniform(3, 70)
    vals["asset_turnover"] = rnd.uniform(0.2, 3)
    vals["capex_to_revenue"] = rnd.uniform(0, 0.25)
    return vals


def universe_of(strat, n=600, seed=7):
    from src.strategy import metric_names
    rnd = random.Random(seed)
    names = sorted(set(metric_names(strat)) | {"revenue_ttm"})
    rows = []
    for i in range(n):
        vals = synthetic_company(i, names, rnd)
        rows.append({"ticker": f"T{i:03d}", "cik": f"{i:010d}", "name": f"Company {i}", "sic": SICS[i % len(SICS)],
                     "foreign": rnd.random() < 0.05,
                     "vals": vals, "industry": INDUSTRIES[i % len(INDUSTRIES)],
                     "signals": {k: (f"10-K 2026-0{rnd.randint(1, 9)}-01" if rnd.random() < 0.08 else "")
                                 for k in integrity.SIGNALS}})
    return rows


def run_score(strat, base):
    """Inputs (as in the workers), quality, valuation and selection of the synthetic universe."""
    sp = specs(strat)
    rec = strat["quality"]["recency"]
    uni, survivors, signals = [], [], {}
    filt = {"hygiene": strat["hygiene"], "mandate": strat["mandate"], "inputs": sp, "recency": rec,
            "business_model": strat["quality"]["business_model"]}
    decisions = {}
    for r in base:
        c = Stub(r["vals"], foreign=r["foreign"])
        d = decide(c, r["sic"], filt)
        decisions[r["ticker"]] = (d["passed"], d["failure_type"])
        cls = {"industry": r["industry"], "profile": d["profile"],
               "business_model": quality.business_model(c.value("asset_turnover"), c.value("capex_to_revenue"),
                                                        strat["quality"]["business_model"])}
        uni.append({"ticker": r["ticker"], "cik": r["cik"], "name": r["name"], "sic": r["sic"],
                    "classification": cls, "inputs": compute_all(c, sp, rec)})
        survivors.append(r["ticker"])
        signals[r["ticker"]] = r["signals"]
    records, fit = score_universe(uni, strat, survivors, signals)
    return {"records": records, "fit": {k: v for k, v in fit.items() if k != "coefficients"}, "filter": decisions}


def fingerprint(out):
    return json.dumps(out, sort_keys=True, default=str)


# ---------------------------------------------------------------------------
# Known cases
# ---------------------------------------------------------------------------

def test_a_penalty_is_not_offset_by_good_grades():
    rules = {"floor": 0.5, "rules": [{"id": "lev", "input": {"metric": "x"}, "ramp": {"from": 3, "to": 6, "factor_at_to": 0.6}},
                                     {"id": "restatement", "signal": "restatement_material", "factor": 0.85}]}
    excellent = penalties.apply(98.0, rules, {"penalty:lev": (6.5, OK, "")}, {"restatement_material": "8-K 4.02"})
    good = penalties.apply(70.0, rules, {"penalty:lev": (1.0, OK, "")}, {"restatement_material": ""})
    assert excellent["quality"] == round(98.0 * 0.6 * 0.85, 2) < good["quality"] == 70.0
    assert sum(p.get("points", 0) for p in excellent["penalties"]) == pytest.approx(98.0 - excellent["quality"], abs=0.02)
    # with every penalty, the floor limits the loss
    worst = penalties.apply(100.0, {"floor": 0.55, "rules": rules["rules"]}, {"penalty:lev": (9, OK, "")},
                            {"restatement_material": "x"})
    assert worst["quality"] == 55.0


def _q(strat_quality, rows):
    peers = quality.PeerTable(rows, strat_quality)
    return {r["ticker"]: quality.score(r, strat_quality, peers) for r in rows}


def _row(t, inputs, industry="BusEq"):
    return {"ticker": t, "classification": {"industry": industry}, "inputs": inputs}


Q = {"peers": {"group_by": "industry", "min_group_size": 3}, "min_pillar_coverage": 0.5,
     "pillars": {"p": {"weight": 1.0, "metrics": {
         "a": {"weight": 0.5, "input": {}, "score": {"normalization": "absolute", "curve": [[0, 0], [1, 100]]}},
         "b": {"weight": 0.5, "input": {}, "score": {"normalization": "absolute", "curve": [[0, 0], [1, 100]]}}}}}}


def test_missing_data_does_not_count_as_bad():
    rows = [_row("MISSING_B", {"a": (0.8, OK, ""), "b": (None, NOT_REPORTED, "")}),
            _row("WORST_B", {"a": (0.8, OK, ""), "b": (0.0, OK, "")})]
    out = _q(Q, rows)
    assert out["MISSING_B"]["quality_before_penalties"] == 80.0      # its weight went to a
    assert out["WORST_B"]["quality_before_penalties"] == 40.0
    assert out["MISSING_B"]["covered"]
    # below the minimum coverage of its pillar the company is not covered (and cannot go to DEEP)
    q2 = dict(Q, min_pillar_coverage=0.6)
    assert not _q(q2, rows)["MISSING_B"]["covered"]
    # a metric that means "does not do it" counts as a value: no buybacks reported = 0
    q3 = copy.deepcopy(Q)
    q3["pillars"]["p"]["metrics"]["b"]["missing"] = {"value": 0.5}
    assert _q(q3, rows)["MISSING_B"]["quality_before_penalties"] == 65.0
    assert _q(q3, [_row("X", {"a": (0.8, OK, ""), "b": (None, NOT_COMPUTABLE, "")})])["X"]["quality_before_penalties"] == 80.0


def test_low_margin_high_turnover_is_not_punished_for_its_margin():
    """A retailer with a 4 % operating margin among retailers, against software with 30 %: by peer group it is
    judged against its own industry, and its gross profit on assets (Novy-Marx) is high."""
    peer = {"normalization": "peer", "higher_is_better": True}
    q = {"peers": {"group_by": "industry", "min_group_size": 3}, "min_pillar_coverage": 0.5,
         "pillars": {"profitability": {"weight": 1.0, "metrics": {
             "operating_margin": {"weight": 0.5, "input": {}, "score": peer},
             "gross_profit_to_assets": {"weight": 0.5, "input": {}, "score": {"normalization": "absolute",
                                                                             "curve": [[0, 0], [0.5, 100]]}}}}}}
    rows = [_row("COSTCO", {"operating_margin": (0.04, OK, ""), "gross_profit_to_assets": (0.47, OK, "")}, "Shops")]
    rows += [_row(f"SHOP{i}", {"operating_margin": (0.01 + 0.005 * i, OK, ""), "gross_profit_to_assets": (0.2, OK, "")}, "Shops")
             for i in range(5)]
    rows += [_row(f"SOFT{i}", {"operating_margin": (0.25 + 0.02 * i, OK, ""), "gross_profit_to_assets": (0.35, OK, "")})
             for i in range(5)]
    out = _q(q, rows)
    assert out["COSTCO"]["pillars"]["profitability"]["score"] > 85
    assert out["COSTCO"]["pillars"]["profitability"]["metrics"]["operating_margin"]["peer_group"] == "Shops"
    # with a fixed margin curve (the old method) the same company scores low
    q_abs = copy.deepcopy(q)
    q_abs["pillars"]["profitability"]["metrics"]["operating_margin"]["score"] = {
        "normalization": "absolute", "curve": [[0.0, 0.0], [0.05, 25.0], [0.45, 100.0]]}
    assert _q(q_abs, rows)["COSTCO"]["pillars"]["profitability"]["score"] < out["COSTCO"]["pillars"]["profitability"]["score"] - 30


SEL = {"min_quality": 60, "quality_exponent": 0.65, "auto_threshold": 90, "manual_threshold": 80, "max_auto_companies": 2}


def _c(t, q, v, covered=True):
    return {"ticker": t, "quality": q, "valuation": v, "covered": covered}


def test_selection_combines_quality_and_price_as_the_strategy_says():
    cos = [
        _c("AUTO_TOP", 92, 92),
        _c("MANUAL_ZONE", 84, 85),
        _c("LOW_COMBINED", 75, 70),
        _c("BAD_CHEAP", 50, 99),
    ]
    out = selection.select(cos, SEL)
    assert out["AUTO_TOP"]["rank"] == 1 and out["AUTO_TOP"]["selected"] and out["AUTO_TOP"]["gate"] == "auto"
    assert out["MANUAL_ZONE"]["rank"] == 2 and not out["MANUAL_ZONE"]["selected"] and out["MANUAL_ZONE"]["gate"] == "manual"
    assert out["LOW_COMBINED"]["rank"] == 3 and not out["LOW_COMBINED"]["selected"] and out["LOW_COMBINED"]["gate"] == "blocked"
    assert out["BAD_CHEAP"]["rank"] is None and out["BAD_CHEAP"]["gate"] == "blocked" and "quality 50 < 60" in out["BAD_CHEAP"]["reason"]
    assert out["MANUAL_ZONE"]["combined"] == round(84 ** 0.65 * 85 ** 0.35, 2)
    # quality only (a = 1): the excellent company comes first whatever its price
    only_q = selection.select([_c("EXCELLENT_DEAR", 92, 15), _c("GOOD_CHEAP", 78, 85)], dict(SEL, quality_exponent=1.0))
    assert only_q["EXCELLENT_DEAR"]["rank"] == 1 and only_q["EXCELLENT_DEAR"]["gate"] == "auto"
    # incomplete coverage is never selected or manual
    inc = selection.select([_c("X", 95, 95, covered=False)], SEL)["X"]
    assert not inc["selected"] and inc["gate"] == "blocked"


@pytest.mark.parametrize("strategy", ["value-investing", "mid-large", "small"])
def test_vprof_compares_only_with_a_positive_ttm_operating_margin(strategy):
    """vProf: percentile of the valuation among the companies whose TTM operating margin is above zero (the
    definition of the study that set the overextension exits); missing or zero margin is not a peer."""
    from src.scoring import valuation
    val = load(strategy)["valuation"]
    assert val["profitable_peer_metric"] == "operating_margin_ttm"
    assert specs(load(strategy))["valuation:profitable"] == {"metric": "operating_margin_ttm"}
    simple = {"yields": {"y": {"metric": "fcf_to_ev", "weight": 1.0}}}
    rows = []
    for i in range(20):    # yields 1..20; even ones profitable, odd ones in losses, zero or without margin
        margin = 0.1 if i % 2 == 0 else (-0.1, 0.0, None)[i % 3]
        rows.append({"ticker": f"T{i:02d}", "inputs": {"yield:y": (float(i + 1), OK, ""),
                                                        "valuation:profitable": (margin, OK, "")}})
    out = valuation.score(rows, simple, {})["companies"]
    profitable = sorted(out[f"T{i:02d}"]["score"] for i in range(0, 20, 2))
    assert len(profitable) == 10
    for r in rows:
        assert out[r["ticker"]]["profitable_score"] == round(quality.percentile(out[r["ticker"]]["score"], profitable), 2)
    assert out["T18"]["profitable_score"] == 95.0 and out["T19"]["profitable_score"] == 100.0  # 19 > every peer
    rows[0]["inputs"]["valuation:profitable"] = (None, NOT_COMPUTABLE, "")   # 9 peers: too few, no vProf
    assert all(v["profitable_score"] is None for v in valuation.score(rows, simple, {})["companies"].values())


def test_auto_safety_cap_keeps_overflow_manually_eligible():
    cos = [_c("A", 96, 96), _c("B", 94, 94), _c("C", 92, 92), _c("D", 85, 85)]
    out = selection.select(cos, SEL)  # max_auto_companies = 2
    assert {t for t, d in out.items() if d["selected"]} == {"A", "B"}
    assert out["A"]["gate"] == "auto" and out["B"]["gate"] == "auto"
    assert out["C"]["gate"] == "manual" and not out["C"]["selected"] and "capped" in out["C"]["reason"]
    assert out["D"]["gate"] == "manual" and not out["D"]["selected"]


def test_a_company_held_back_by_its_10k_leaves_its_place_to_the_next():
    cos = [_c("A", 95, 95), _c("B", 93, 93), _c("C", 91, 91)]
    out = selection.select(cos, SEL, held={"A": "10-K contrast: revenue differs from the 10-K (to review)"})
    assert {t for t, d in out.items() if d["selected"]} == {"B", "C"}
    assert out["A"]["gate"] == "blocked" and "revenue differs" in out["A"]["reason"] and out["A"]["rank"] is None


@pytest.mark.parametrize("strategy", ["value-investing", "mid-large", "small"])
def test_each_production_gate_at_its_exact_thresholds(strategy):
    """Every gate of production: the threshold itself passes, a hundredth below does not (combined and quality)."""
    sel = load(strategy)["selection"]
    a, qmin, auto, manual = sel["quality_exponent"], sel["min_quality"], sel["auto_threshold"], sel["manual_threshold"]

    def valuation_for(q, target):          # the valuation that gives exactly `target` with quality q
        return (target / q ** a) ** (1.0 / (1.0 - a))

    q = 95.0
    cos = [_c("AUTO_EQ", q, valuation_for(q, auto)), _c("AUTO_BELOW", q, valuation_for(q, auto - 0.01)),
           _c("MAN_EQ", q, valuation_for(q, manual)), _c("MAN_BELOW", q, valuation_for(q, manual - 0.01)),
           _c("QMIN_EQ", qmin, 100.0), _c("QMIN_BELOW", qmin - 0.01, 100.0), _c("V_ZERO", 99.0, 0.0),
           _c("Q_NONE", None, 90.0), _c("V_NONE", 90.0, None)]
    out = selection.select(cos, sel)
    assert [out[t]["combined"] for t in ("AUTO_EQ", "AUTO_BELOW", "MAN_EQ", "MAN_BELOW")] == [
        auto, round(auto - 0.01, 2), manual, round(manual - 0.01, 2)]
    assert (out["AUTO_EQ"]["gate"], out["AUTO_BELOW"]["gate"]) == ("auto", "manual")
    assert (out["MAN_EQ"]["gate"], out["MAN_BELOW"]["gate"]) == ("manual", "blocked")
    assert out["QMIN_EQ"]["rank"] is not None and out["QMIN_BELOW"]["rank"] is None
    assert f"quality {qmin - 0.01:g} < {qmin:g}" in out["QMIN_BELOW"]["reason"]
    assert out["V_ZERO"]["combined"] == 0.0 and out["V_ZERO"]["gate"] == "blocked"
    assert out["Q_NONE"]["gate"] == out["V_NONE"]["gate"] == "blocked"
    assert "no valuation score" in out["V_NONE"]["reason"]


def test_a_tie_at_the_last_automatic_place_is_broken_by_ticker_and_the_next_stays_manual():
    sel = dict(SEL, max_auto_companies=3)
    cos = [_c("ZZZ", 95, 95), _c("BBB", 93, 93), _c("CCC", 93, 93), _c("AAA", 93, 93), _c("DDD", 91, 91)]
    out = selection.select(cos, sel)
    assert [t for t in sorted(out, key=lambda t: out[t]["rank"]) if out[t]["gate"] == "auto"] == ["ZZZ", "AAA", "BBB"]
    assert out["CCC"]["gate"] == "manual" and out["CCC"]["rank"] == 4 and "capped at top 3" in out["CCC"]["reason"]
    assert out["DDD"]["gate"] == "manual" and out["DDD"]["rank"] == 5


def test_integrity_signals_respect_the_lookback():
    ent = {"submissions_available": True,
           "periodic_filings_inspected": [{"form": "10-K", "filed_at": "2026-02-01", "opinion_type": "UNQUALIFIED",
                                           "icfr_status": "EFFECTIVE", "material_weakness_active": False}],
           "late_filing_notifications": [{"form": "NT 10-K", "filed_at": "2024-03-01"},
                                         {"form": "NT 11-K", "filed_at": "2026-06-01"}],
           "current_reports_8k": [{"filed_at": "2025-05-01", "items": ["4.02"]}]}
    s3 = integrity.signals(ent, "2026-11-22", 3)
    assert s3["late_filing"] == "NT 10-K 2024-03-01" and s3["restatement_material"] == "8-K 4.02 2025-05-01"
    s1 = integrity.signals(ent, "2026-11-22", 1)
    assert s1["late_filing"] == "" and s1["restatement_material"] == ""     # NT 11-K never counts
    assert integrity.signals(None, "2026-11-22", 3)["late_filing"] is None


# ---------------------------------------------------------------------------
# Every parameter has an effect
# ---------------------------------------------------------------------------

def _leaves(node, path=()):
    """(path, value) of every parameter: numbers, booleans and the choices that are strings."""
    if path == ("hygiene", "exclude_ciks") and isinstance(node, dict):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            if k in ("description", "id", "reason", "strategy_id", "strategy_version", "schema_version", "metric",
                     "series", "base", "signal", "profitable_peer_metric"):
                continue
            yield from _leaves(v, path + (k,))
    elif isinstance(node, list) and node and all(isinstance(x, str) for x in node):
        yield path, node
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _leaves(v, path + (i,))
    else:
        yield path, node


def _set(d, path, value):
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value


def _alternatives(path, value):
    if path == ("hygiene", "exclude_ciks"):
        return [{}]
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, (int, float)):
        return [value * 1.6 + 0.05, value * 0.4, 0, value * 10 + 10, 0.99, -value - 1]
    if path[-1] == "missing":
        return [{"value": 0.0}] if value == "reweight" else ["reweight"]
    if value is None:
        return [1e9]
    if isinstance(value, list):           # lists of names: drop the last one or add the other options
        return [value[:-1], value + ["quality"]] if path[-1] == "drivers" else [value[:-1], []]
    options = {"normalization": ["absolute", "peer", "blend"], "group_by": ["industry", "business_model", "none"],
               "aggregate": ["latest", "recency_mean", "cagr_blend"], "op": ["GT", "LT", "EQ"],
               "multiple": ["fcf_after_sbc_to_ev"], "if_missing": ["insufficient", "pass", "fail"],
               "if_non_positive": ["insufficient", "fail"], "growth": ["revenue_cagr_3y"]}
    return [o for o in options.get(path[-1], []) if o != value]


EXEMPT = {
    # checked by their own tests: the filter rules on real values (tests/screening/test_rules.py), the look-back
    # of the integrity signals (above), the size range of the hygiene (test_rules), and the auto_threshold safety
    # cap tested directly in test_auto_safety_cap_keeps_overflow_manually_eligible (random synthetic universes
    # rarely put >10 companies above 90 simultaneously).
    ("penalties", "lookback_years"),
    ("selection", "max_auto_companies"),
}


def _without_effect(strat, sections, run, ref):
    no_effect = []
    for path, value in _leaves({k: strat[k] for k in sections}):
        if path in EXEMPT or path[:2] == ("hygiene", "exclude_profiles"):
            continue
        effect = False
        for alt in _alternatives(path, value):
            s2 = copy.deepcopy(strat)
            _set(s2, path, alt)
            try:
                out = run(s2)
            except (ValueError, ZeroDivisionError, KeyError, TypeError, IndexError):
                effect = True     # the engine cannot even run with another value: it is used
                break
            if out != ref:
                effect = True
                break
        if not effect:
            no_effect.append("/".join(map(str, path)))
    return no_effect


def _filter_run(strat, base):
    filt = {"hygiene": strat["hygiene"], "mandate": strat["mandate"], "inputs": {}, "recency": {},
            "business_model": strat["quality"]["business_model"]}
    return fingerprint([(d["passed"], d["failure_type"]) for d in
                        (decide(Stub(r["vals"], foreign=r["foreign"], cik=r.get("cik")), r["sic"], filt) for r in base)])


@pytest.mark.parametrize("name", ["mid-large", "small", "value-investing"])
def test_every_filter_parameter_has_an_effect(name):
    strat = copy.deepcopy(load(name))
    base = universe_of(strat, n=6000, seed=3)
    for r in base[::5]:                    # clinical biotech: SIC 2834 with little revenue
        r["sic"], r["vals"]["revenue_ttm"] = "2834", 1e6
    exc_sics = strat["hygiene"].get("exclude_sic_codes") or []
    for idx, sic_code in enumerate(exc_sics):
        base[idx * 7 + 1]["sic"] = sic_code
        base[idx * 7 + 1]["foreign"] = False
    filt = {"hygiene": strat["hygiene"], "mandate": strat["mandate"], "inputs": {}, "recency": {},
            "business_model": strat["quality"]["business_model"]}
    passing = [r for r in base if decide(Stub(r["vals"], foreign=r["foreign"], cik=r.get("cik")), r["sic"], filt)["passed"]]
    for idx, cik_code in enumerate(strat["hygiene"].get("exclude_ciks") or {}):   # a company that would pass
        base[idx * 7 + 2] = dict(copy.deepcopy(passing[idx]), cik=cik_code)
    ref = _filter_run(strat, base)
    assert not _without_effect(strat, ("hygiene", "mandate"), lambda s: _filter_run(s, base), ref)


@pytest.mark.slow
@pytest.mark.parametrize("name", ["mid-large", "small", "value-investing"])
def test_every_score_parameter_has_an_effect(name):
    strat = copy.deepcopy(load(name))
    base = universe_of(strat)
    run = lambda s: fingerprint({k: v for k, v in run_score(s, base).items() if k != "filter"})
    no_effect = _without_effect(strat, ("quality", "penalties", "valuation", "selection"), run, run(strat))
    assert not no_effect, f"parameters without effect: {no_effect}"


def test_bias_report_summarizes_selected_vs_universe():
    from src.scoring import bias

    strat = load("value-investing")
    uni = [
        {"ticker": "A", "classification": {"industry": "Shops"}, "profile_metrics": {"market_cap": 10e9, "revenue_cagr_3y": 0.06, "revenue_growth_ttm_yoy": 0.05, "dividend_yield_ttm": 0.03, "shareholder_yield_ttm": 0.08},
         "inputs": {"yield:no_growth_value": (0.09, OK, ""), "yield:operating_income": (0.12, OK, ""), "yield:gross_profit": (0.40, OK, ""), "valuation:enterprise_value": (10e9, OK, ""), "valuation:market_cap": (10e9, OK, "")}},
        {"ticker": "B", "classification": {"industry": "BusEq"}, "profile_metrics": {"market_cap": 50e9, "revenue_cagr_3y": 0.20, "revenue_growth_ttm_yoy": 0.22, "dividend_yield_ttm": None, "shareholder_yield_ttm": 0.01},
         "inputs": {"yield:no_growth_value": (0.02, OK, ""), "yield:operating_income": (0.03, OK, ""), "yield:gross_profit": (0.10, OK, ""), "valuation:enterprise_value": (50e9, OK, ""), "valuation:market_cap": (50e9, OK, "")}},
    ]
    recs = [
        {"ticker": "A", "quality": {"score": 88.0}, "valuation": {"score": 95.0, "yields": {"no_growth_value": {"value": 1.0}, "operating_income": {"value": 0.12}, "gross_profit": {"value": 0.40}}}, "selection": {"selected": True}},
        {"ticker": "B", "quality": {"score": 82.0}, "valuation": {"score": 25.0, "yields": {"no_growth_value": {"value": 0.22}, "operating_income": {"value": 0.03}, "gross_profit": {"value": 0.10}}}, "selection": {"selected": False}},
    ]
    recs[1]["selection"]["gate"] = "manual"
    rep = bias.compute(uni, recs, strat)
    assert rep["manual"]["count"] == 1
    assert rep["manual"]["quality_median"] == 82.0
    assert rep["selected"]["count"] == 1 and rep["universe"]["count"] == 2
    assert rep["selected"]["yields_median"]["no_growth_value"] == pytest.approx(1.0)
    assert rep["selected"]["dividend_payers_share"] == 1.0 and rep["universe"]["dividend_payers_share"] == 0.5
    md = bias.render_markdown(rep, strat, "2026-11-22")
    assert "VALUE_INVESTING" in md and "no_growth_value" in md and "Shops" in md
