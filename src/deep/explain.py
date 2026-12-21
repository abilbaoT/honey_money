"""Why the numbers of a DEEP sheet are what they are (Python only, from SQLite).

- Provenance of each figure by question: the computed signals (value, date, unit, formula) and the cited
  facts or data (filing, section, date, heading and excerpt of the quote, link), with the questions that
  have neither marked as pending.
- Which assumption moves the effective ceiling most when it changes by its sensitivity step, which data
  would contrast it, and what the missing or prorated items of the starting margin would do to it.
- The plausibility review: the value first proposed, the one in force and its reason.
- «What the price discounts» (reverse DCF), apart from the three-scenario table.
- The mechanical model on the same inputs, kept as a diagnostic.
The ceiling is always `valuation.maximum_acceptable_price` (lower of the low normal value and the weighted one).
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Optional

from src import i18n
from src.deep import numbers as N, valuation as V
from src.deep.config import load

_DRIVERS = ("year1_growth", "fcf_margin", "terminal_growth", "discount_rate")


def _base(num: Dict[str, Any], net_debt: Optional[float]) -> Optional[V.Base]:
    b = num.get("base") or {}
    if not b.get("revenue") or b.get("margin") is None or not b.get("shares") or net_debt is None:
        return None
    return V.Base(revenue=float(b["revenue"]), margin=float(b["margin"]), net_debt=float(net_debt), shares=float(b["shares"]),
                  price=float(b["price"]), as_of=b.get("as_of"), net_margin_gap=b.get("net_margin_gap"),
                  share_change=float(b.get("share_change") or 0.0))


def _scenarios(num: Dict[str, Any]) -> Optional[Dict[str, Dict[str, Any]]]:
    sc = {}
    for k in ("bear", "base", "bull"):
        x = (num.get("scenarios") or {}).get(k)
        if not x:
            return None
        s = {"fcf_margin": x["fcf_margin"]}
        if x.get("half_life_years") is not None:
            s.update(year1_growth=x["year1_growth"], half_life_years=x["half_life_years"])
        else:
            s["revenue_growth"] = x["revenue_growth"]
        for f in ("terminal_growth", "margin_terminal", "recovery_growth"):
            if x.get(f) is not None:
                s[f] = x[f]
        sc[k] = s
    return sc


def ceiling_of(sc: Dict[str, Dict[str, Any]], b: V.Base, pol: V.Policy, probs: Dict[str, float]) -> Optional[float]:
    res = N.compute(sc, b, pol, probabilities=probs)
    return V.maximum_acceptable_price(res["scenarios"]["base"]["range"]["low"], res["comparison"]["weighted_value"])


def _shift(sc: Dict[str, Dict[str, Any]], var: str, step: float, pol: V.Policy):
    out = {k: dict(v) for k, v in sc.items()}
    p = pol
    for s in out.values():
        if var == "year1_growth":
            key = "year1_growth" if "year1_growth" in s else "revenue_growth"
            s[key] = s[key] + step
        elif var == "fcf_margin":
            s["fcf_margin"] += step
            if s.get("margin_terminal") is not None:
                s["margin_terminal"] += step
        elif var == "terminal_growth":
            s["terminal_growth"] = N.scenario_terminal_growth(s, pol) + step
    if var == "discount_rate":
        p = replace(pol, discount_rate=pol.discount_rate + step)
    return out, p


_CONTRAST = {
    "year1_growth": ("ingresos del próximo 10-Q y la guía vigente (S:revenue_ttm_yoy, S:revenue_run_rate)",
                     "revenue of the next 10-Q and current guidance (S:revenue_ttm_yoy, S:revenue_run_rate)"),
    "fcf_margin": ("margen FCF − SBC de 12 meses del siguiente informe (S:fcf_after_sbc_margin_ttm)",
                   "12-month FCF − SBC margin of the next report (S:fcf_after_sbc_margin_ttm)"),
    "terminal_growth": ("crecimiento del sector y PIB nominal frente al año 5 del normal",
                        "industry growth and nominal GDP against year 5 of the normal case"),
    "discount_rate": ("tasa fijada por la estrategia; no la contrasta un dato de la empresa",
                      "rate set by the strategy; no company data contrasts it"),
}
_LABEL = {"year1_growth": ("crecimiento del año 1", "year-1 growth"), "fcf_margin": ("margen FCF − SBC", "FCF − SBC margin"),
          "terminal_growth": ("crecimiento terminal", "terminal growth"), "discount_rate": ("tasa de descuento", "discount rate")}


def ceiling_drivers(num: Dict[str, Any], net_debt: Optional[float], sig: Dict[str, Any],
                    cash_quality: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Effect on the effective ceiling of each driver moved by its sensitivity step, and of the starting-margin
    items without data (stock pay not published, one-offs without proven payment, prorated capex)."""
    b, sc = _base(num, net_debt), _scenarios(num)
    if b is None or sc is None:
        return None
    pol_d = num.get("policy") or {}
    v = load()["valuation"]
    pol = V.Policy(float(pol_d["discount_rate"]), float(pol_d["terminal_growth"]), v["explicit_years"], v["fade_years"])
    probs = num.get("probabilities") or v["scenario_probabilities"]
    now = ceiling_of(sc, b, pol, probs)
    steps = {"year1_growth": v["sensitivity_steps"]["revenue_growth"], "fcf_margin": v["sensitivity_steps"]["fcf_margin"],
             "terminal_growth": v["sensitivity_steps"]["terminal_growth"], "discount_rate": v["sensitivity_steps"]["discount_rate"]}
    rows = []
    for var in _DRIVERS:
        sc_d, p_d = _shift(sc, var, -steps[var], pol)
        sc_u, p_u = _shift(sc, var, steps[var], pol)
        down, up = ceiling_of(sc_d, b, p_d, probs), ceiling_of(sc_u, b, p_u, probs)
        swing = max(abs((up or 0) - (now or 0)), abs((down or 0) - (now or 0)))
        rows.append({"variable": var, "label": i18n.choose(*_LABEL[var]), "step": steps[var], "down": down, "up": up,
                     "swing": swing, "swing_pct": swing / now if now else None, "contrast": i18n.choose(*_CONTRAST[var])})
    rows.sort(key=lambda r: -r["swing"])
    missing = []
    for name, kind in (("sbc_missing_margin_effect", "sbc"), ("one_off_unpaid_sensitivity", "one_off")):
        s = sig.get(name)
        if s is not None and s["value"]:
            b2 = replace(b, margin=b.margin + float(s["value"]))
            missing.append({"kind": kind, "points": float(s["value"]), "ceiling": ceiling_of(sc, b2, pol, probs),
                            "detail": s["detail"]})
    for x in ((cash_quality or {}).get("excluded_capex") or []):
        mp = x.get("margin_points")
        if mp is not None:
            b2 = replace(b, margin=b.margin + float(mp))
            missing.append({"kind": "capex_excluded", "points": float(mp), "ceiling": ceiling_of(sc, b2, pol, probs),
                            "detail": i18n.choose(
                                f"{x['tag']} ({x['value'] / 1e6:,.1f} M$ en el ejercicio a {x['fiscal_year_end']}) no está en el capex de la extracción: "
                                f"restaría {abs(float(mp)) * 100:.2f} puntos al margen de partida (sensibilidad)",
                                f"{x['tag']} (${x['value'] / 1e6:,.1f}M in the fiscal year to {x['fiscal_year_end']}) is not in the extracted capex: "
                                f"it would take {abs(float(mp)) * 100:.2f} points off the starting margin (sensitivity)")})
        else:
            missing.append({"kind": "capex_excluded", "points": None, "ceiling": None,
                            "detail": i18n.choose(
                                f"{x['tag']} ({x['value'] / 1e6:,.1f} M$ en el ejercicio a {x['fiscal_year_end']}) no está en el capex de la extracción "
                                f"(sin % en puntos de margen por distinta ventana frente a las ventas TTM)",
                                f"{x['tag']} (${x['value'] / 1e6:,.1f}M in the fiscal year to {x['fiscal_year_end']}) is not in the extracted capex "
                                f"(margin-point % omitted because its fiscal period differs from the TTM sales window)")})
    prorated = sig.get("fcf_after_sbc_margin_ttm")
    if prorated is not None and "prorrateado" in (prorated["detail"] or ""):
        missing.append({"kind": "capex_prorated", "points": None, "ceiling": None, "detail": prorated["detail"]})
    return {"ceiling": now, "drivers": rows, "main": rows[0] if rows else None, "missing": missing}


def plausibility(num: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Assumptions changed by the plausibility review: first proposal, value in force and reason."""
    st = num.get("smell_test") or {}
    out = []
    for k, before in (st.get("before") or {}).items():
        adj = (st.get("adjustments") or {}).get(k) or {}
        now = (num.get("scenarios") or {}).get(k) or {}
        for var in ("fcf_margin", "year1_growth", "half_life_years", "terminal_growth", "recovery_growth"):
            if adj.get(var) is not None and before.get(var) is not None and abs(float(before[var]) - float(now.get(var) or 0)) > 1e-9:
                out.append({"scenario": k, "variable": var, "proposed": before[var], "in_force": now.get(var),
                            "reason": adj.get("why") or st.get("assessment") or "", "evidence": adj.get("evidence") or []})
    return out


def price_discounts(num: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """«What the price discounts»: the reverse DCF at the policy rate, for the collapsible detail."""
    x = (num.get("scenarios") or {}).get("price")
    if not x:
        return None
    return {"revenue_growth": x.get("revenue_growth"), "year1_growth": x.get("year1_growth"),
            "half_life_years": x.get("half_life_years"), "fcf_margin": x.get("fcf_margin"),
            "mode": x.get("reverse_mode"), "range": x.get("range"), "by_rate": num.get("reverse_by_rate")}


def provenance(d: Dict[str, Any], trace: Dict[str, Any]) -> List[Dict[str, Any]]:
    """By question: computed signals and cited documents, and whether the question is still pending."""
    from src.deep import write as W

    out = []
    refs = trace.get("references") or {}
    for pos, q in enumerate(d["profile"].get("questions") or [], start=1):
        part = d["narrative"].get(f"q{pos}") or (d["narrative"].get("intro") if pos == 1 else None)
        template = (part["template"] if part else "") or ""
        cited = sorted({m.group(1).split(".")[0] for m in W.MARKER.finditer(template) if m.group(1)[0] in "FD"})
        sig_names = [n for n in (q.get("signals") or []) if n in d["sig"]]
        out.append({
            "position": pos, "title": i18n.pick(q, "title", default=q.get("title")),
            "signals": [{"name": n, "value": d["sig"][n]["value"], "as_of": d["sig"][n]["as_of"],
                         "formula": d["sig"][n]["detail"], "color": d["sig"][n]["color"]} for n in sig_names],
            "citations": [dict(ref=r, **{k: (refs.get(r) or {}).get(k) for k in
                                         ("form", "section", "filed_at", "period", "heading", "excerpt", "quote", "url")},
                               problem=", ".join((trace.get("problems") or {}).get(r) or []))
                          for r in cited],
            "pending": not template.strip(),
        })
    return out


def mechanical_contrast(conn, d: Dict[str, Any], net_debt: Optional[float]) -> Optional[Dict[str, Any]]:
    """The mechanical scenarios on the same starting point and calibrated model, as a diagnostic."""
    num = d["res"].get("numbers") or {}
    gt = d["res"].get("growth_triangulation") or {}
    cal = gt.get("calibrated_model")
    b = _base(num, net_debt)
    if b is None or not cal or d["a"]["mode"] == "mechanical":
        return None
    sc_cfg = d["profile"].get("scenarios") or {}
    pol_d = num.get("policy") or {}
    v = load()["valuation"]
    pol = V.Policy(float(pol_d["discount_rate"]), float(pol_d["terminal_growth"]), v["explicit_years"], v["fade_years"])
    mech = N.mechanical_scenarios(None, b, pol, calibrated=cal, anchors=gt.get("terminal_anchors"),
                                  profile_terminal=sc_cfg.get("terminal_growth"), terminal_bounds=sc_cfg.get("terminal_growth_bounds"))
    if not mech:
        return None
    mech = {k: mech[k] for k in ("bear", "base", "bull")}
    probs = num.get("probabilities") or v["scenario_probabilities"]
    m_ceiling = ceiling_of(mech, b, pol, probs)
    ai = ceiling_of(_scenarios(num), b, pol, probs) if _scenarios(num) else None
    gap = (m_ceiling / ai - 1) if m_ceiling and ai else None
    return {"mechanical_ceiling": m_ceiling, "llm_ceiling": ai, "gap": gap,
            "adds_information": gap is not None and abs(gap) >= 0.15,
            "assumptions": {k: {"growth": mech[k].get("revenue_growth"), "margin": mech[k]["fcf_margin"],
                                "terminal": mech[k].get("terminal_growth")} for k in mech}}


def explanation(conn, d: Dict[str, Any]) -> Dict[str, Any]:
    from src.deep import trace as T

    num = d["res"].get("numbers") or {}
    nd = d["sig"].get("net_debt")
    net_debt = nd["value"] if nd is not None else None
    tr = T.trace(conn, int(d["a"]["id"]))
    diagnostic = num.get("valuation_status") == "diagnostic"
    return {
        "permission": d.get("permission"),
        "cash_quality": d["res"].get("cash_quality"),
        "diagnostic_only": diagnostic,
        "provenance": provenance(d, tr),
        "ceiling": None if diagnostic else ceiling_drivers(num, net_debt, d["sig"], d["res"].get("cash_quality")),
        "plausibility": plausibility(num),
        "price_discounts": price_discounts(num),
        "mechanical": None if diagnostic else mechanical_contrast(conn, d, net_debt),
        "trace": {"orphans": tr["orphans"], "blocking": tr["blocking"], "references": len(tr["references"])},
    }
