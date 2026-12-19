"""Valuation score of a strategy (0-100, higher = cheaper). It ranks prices; it does not value companies.

strategy["valuation"]:
    yields            {id: {"metric": "<catalog yield on enterprise value>", "weight": w}}
                      or an implied return: {"metric": "<catalog cash flow, e.g. owner_earnings_ttm>", "weight": w,
                       "implied_return": {"growth": "<catalog growth>", "terminal_growth", "fade_years", "max_growth"}}
                      the annual return that makes the present value of the cash flow (growing at the growth of the
                      company, capped, fading linearly to terminal_growth by fade_years, then constant) equal to the
                      enterprise value (it needs ev_floor_to_market_cap)
                      each yield is a percentile against the whole universe of the strategy (after hygiene); a
                      negative yield (losses, cash burn) is simply low. The yields part is their weighted mean,
                      with the weight of a missing yield given to the others.
    ev_floor_to_market_cap   (optional) the enterprise value of the yields is at least this share of the market
                      cap, so that a company whose cash is most of its value does not get an extreme yield
    yields_weight     weight of the yields part
    relative          price relative to quality, by a cross-sectional regression fitted in every run:
        {"weight": w, "multiple": "<catalog multiple, e.g. ev_to_gross_profit>",
         "drivers": ["quality", "<input id of the quality, e.g. revenue_growth>"],
         "industry_dummies": true, "min_r2": r, "min_companies": n}
      log(multiple) = a + b·drivers (+ industry); the residual says how much cheaper (negative) or dearer the
      company trades than companies with its quality; it is scored as the percentile of −residual. If the fit
      has R² < min_r2 or fewer than min_companies, the relative part is not used and the yields take all.
    profitable_peer_metric   catalog metric whose value > 0 makes a company a profitable peer: the vProf
                      (profitable_score) is the percentile of the valuation among those peers (at least 10)
"""
import math
from typing import Any, Dict, List, Optional

import numpy as np

from src.scoring.inputs import is_profitable
from src.scoring.quality import percentile


def implied_return(cash: float, ev: float, growth: float, terminal_growth: float, fade_years: int,
                   max_growth: float) -> Optional[float]:
    """Annual return r with PV(cash flows) = ev: year 1 grows at `growth` (between 0 and max_growth), the growth
    fades linearly to `terminal_growth` by `fade_years` and stays there (Gordon). None without positive cash or
    value; capped at 100 %."""
    if cash <= 0 or ev <= 0:
        return None
    g1 = max(0.0, min(max_growth, growth))
    flows, cf = [], cash
    for t in range(1, fade_years + 1):
        cf *= 1.0 + g1 + (terminal_growth - g1) * (t - 1) / max(fade_years - 1, 1)
        flows.append(cf)

    def pv(rate: float) -> float:
        disc = [(1.0 + rate) ** -t for t in range(1, fade_years + 1)]
        return sum(f * d for f, d in zip(flows, disc)) + flows[-1] * (1.0 + terminal_growth) / (rate - terminal_growth) * disc[-1]

    lo, hi = terminal_growth + 1e-4, 1.0
    if pv(hi) > ev:
        return hi
    for _ in range(80):
        mid = (lo + hi) / 2.0
        lo, hi = (mid, hi) if pv(mid) > ev else (lo, mid)
    return (lo + hi) / 2.0


def _yield(r: Dict[str, Any], yid: str, spec: Dict[str, Any], floor: Optional[float]) -> Optional[float]:
    """The yield of the catalog, on an enterprise value of at least floor × market cap.
    When `required_return` is configured, returns yield / required_return (e.g. no-growth value / EV);
    with `implied_return`, the implied annual return of the cash flow at that enterprise value."""
    x = r["inputs"][f"yield:{yid}"][0]
    if x is None:
        return None
    imp = spec.get("implied_return")
    if imp:
        g = r["inputs"][f"yield:{yid}:growth"][0]
        ev, mc = r["inputs"]["valuation:enterprise_value"][0], r["inputs"]["valuation:market_cap"][0]
        if g is None or ev is None or ev <= 0 or mc is None:
            return None
        return implied_return(x, max(ev, floor * mc), g, imp["terminal_growth"], int(imp["fade_years"]), imp["max_growth"])
    if floor is not None:
        ev, mc = r["inputs"]["valuation:enterprise_value"][0], r["inputs"]["valuation:market_cap"][0]
        if ev is not None and mc is not None and 0 < ev < floor * mc:
            x = x * ev / (floor * mc)
    rate = spec.get("required_return")
    return x / rate if rate else x


def weighted_percentiles(components: list[tuple[float, float]]) -> Optional[float]:
    """Round once, independent of the order in which a draft serialized its yields."""
    total = math.fsum(weight for weight, _ in components)
    if not total:
        return None
    return round(math.fsum(weight * pct for weight, pct in components) / total, 2)


def _yields(rows: List[Dict[str, Any]], val: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    floor = val.get("ev_floor_to_market_cap")
    vals = {r["ticker"]: {yid: _yield(r, yid, y, floor) for yid, y in val["yields"].items()} for r in rows}
    tables = {yid: sorted(v[yid] for v in vals.values() if v[yid] is not None) for yid in val["yields"]}
    out = {}
    for r in rows:
        parts, components = {}, []
        for yid, y in val["yields"].items():
            x = vals[r["ticker"]][yid]
            pct = percentile(x, tables[yid]) if x is not None else None
            parts[yid] = {"value": x, "percentile": None if pct is None else round(pct, 2)}
            if pct is not None:
                components.append((y["weight"], pct))
        out[r["ticker"]] = {"score": weighted_percentiles(components), "yields": parts}
    return out


def fit_relative(rows: List[Dict[str, Any]], rel: Dict[str, Any], quality: Dict[str, float]) -> Dict[str, Any]:
    """OLS of log(multiple) on the drivers (and industry dummies); residual of each company in the fit."""
    data = []
    for r in rows:
        m = r["inputs"]["relative:multiple"][0]
        xs = []
        for d in rel["drivers"]:
            xs.append(quality.get(r["ticker"]) if d == "quality" else r["inputs"][d][0])
        if m is None or m <= 0 or any(x is None for x in xs):
            continue
        data.append((r["ticker"], math.log(m), xs, r["classification"]["industry"]))
    if len(data) < rel["min_companies"]:
        return {"used": False, "reason": f"{len(data)} companies < {rel['min_companies']}", "n": len(data), "residuals": {}}
    industries = sorted({d[3] for d in data})[1:] if rel.get("industry_dummies") else []
    X = np.array([[1.0] + xs + [1.0 if ind == i else 0.0 for i in industries] for _, _, xs, ind in data])
    y = np.array([d[1] for d in data])
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    pred = X @ beta
    ss_res = float(((y - pred) ** 2).sum())
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - ss_res / ss_tot if ss_tot else 0.0
    res = {d[0]: float(y[i] - pred[i]) for i, d in enumerate(data)}
    coefs = dict(zip(["intercept"] + rel["drivers"] + [f"industry:{i}" for i in industries], [round(float(b), 4) for b in beta]))
    used = r2 >= rel["min_r2"]
    return {"used": used, "r2": round(r2, 3), "n": len(data), "coefficients": coefs, "residuals": res,
            "reason": "" if used else f"R² {r2:.3f} < {rel['min_r2']}"}


def score(rows: List[Dict[str, Any]], val: Dict[str, Any], quality: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """{"companies": {ticker: valuation}, "relative_fit": fit} over the universe rows."""
    ys = _yields(rows, val)
    rel = val.get("relative")
    fit = fit_relative(rows, rel, quality) if rel else {"used": False, "reason": "not configured", "residuals": {}}
    cheap = sorted(-v for v in fit["residuals"].values())
    raw_scores: Dict[str, Optional[float]] = {}
    out = {}
    for r in rows:
        t = r["ticker"]
        y = ys[t]
        resid = fit["residuals"].get(t)
        rel_pct = percentile(-resid, cheap) if (fit["used"] and resid is not None) else None
        if rel_pct is not None and y["score"] is not None:
            wy, wr = val["yields_weight"], rel["weight"]
            v = (wy * y["score"] + wr * rel_pct) / (wy + wr)
        else:
            v = y["score"] if y["score"] is not None else rel_pct
        v_round = None if v is None else round(v, 2)
        raw_scores[t] = v_round
        out[t] = {"score": v_round, "profitable_score": None, "yields_score": y["score"], "yields": y["yields"],
                  "relative": {"residual": None if resid is None else round(resid, 4),
                               "percentile": None if rel_pct is None else round(rel_pct, 2)}}
        ev = r["inputs"].get("valuation:enterprise_value", (None,))[0]
        if v_round is None and ev is not None and ev <= 0:
            out[t]["unavailable_reason"] = "nonpositive_enterprise_value"
    # vProf: valuation percentile among the profitable peers (lower = more extended against them)
    prof_ref = sorted(raw_scores[r["ticker"]] for r in rows if raw_scores[r["ticker"]] is not None and is_profitable(r.get("inputs") or {}))
    if len(prof_ref) >= 10:
        for r in rows:
            t = r["ticker"]
            v_sc = raw_scores[t]
            if v_sc is not None:
                out[t]["profitable_score"] = round(percentile(v_sc, prof_ref), 2)
    fit_out = {k: v for k, v in fit.items() if k != "residuals"}
    return {"companies": out, "relative_fit": fit_out}
