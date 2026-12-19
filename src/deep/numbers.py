"""The numbers of an analysis (Python only): starting point, scenarios, projection year by year, EPS and
P/E, implied annual return, margin of safety, sensitivity, coherence of the DCF and the balance sheet
in the bear case.

The LLM only proposes (year1_growth, half_life_years, fcf_margin) of each scenario (or legacy
revenue_growth, fcf_margin), with citations; everything here is computed from them and from companyfacts.
"""
from dataclasses import replace
from datetime import date
import sqlite3
import statistics
from typing import Any, Dict, List, Optional, Tuple

from src.db import upsert
from src.deep import capital, signals as S, valuation as V
from src.deep.config import load
from src.deep.signals import Signal, quarters, ttm
from src.financials.facts import CompanyFacts

NAMES = ("price", "bear", "base", "bull")


_ANNUAL_CAPEX_FALLBACK_MAX_DAYS = 540


def _annual_capex_fallback_value(cf: CompanyFacts) -> Optional[Tuple[str, float]]:
    """Latest annual capex `(period_end, value)` for issuers that omit quarterly capex in 10-Q filings."""
    ann_map = getattr(cf, "annual", None)
    if not isinstance(ann_map, dict):
        return None
    cap_dict = ann_map.get("capex")
    if not isinstance(cap_dict, dict) or not cap_dict:
        return None
    best: Optional[Tuple[str, float]] = None
    for end_key, fact in cap_dict.items():
        try:
            end_str = str(getattr(fact, "end", None) or end_key)[:10]
            raw_val = getattr(fact, "val", fact)
            if raw_val is None:
                continue
            val = float(raw_val)
        except Exception:
            continue
        if best is None or end_str > best[0]:
            best = (end_str, val)
    return best


def _fcf_sbc_with_meta(cf: CompanyFacts) -> Tuple[List[Tuple[str, float]], Optional[Dict[str, Any]]]:
    """Quarterly `operating_cash_flow - capex - sbc`.

    When an issuer reports fresh quarterly OCF (e.g. Harmony Biosciences / HRMY) but only discloses
    capex annually in its 10-K, recent missing quarters fall back to `latest_annual_capex / 4` as
    long as the annual capex end date is within 18 months (`_ANNUAL_CAPEX_FALLBACK_MAX_DAYS`).
    Quarters inside the fiscal year that 10-K covers (e.g. Doximity / DOCS, whose Q3 and Q4 capex are
    missing from companyfacts) get the same `annual / 4`.
    Companies with explicit quarterly capex are completely untouched.
    """
    ocf = quarters(cf, "operating_cash_flow")
    capex = dict(quarters(cf, "capex"))
    sbc = dict(quarters(cf, "stock_based_compensation"))
    ann = _annual_capex_fallback_value(cf)
    ann_date = None
    if ann is not None:
        try:
            ann_date = date.fromisoformat(ann[0])
        except ValueError:
            ann_date = None

    out: List[Tuple[str, float]] = []
    fallback_quarters = 0
    sbc_absent: List[str] = []
    for e, v in ocf:
        if e in capex:
            out.append((e, v - capex[e] - sbc.get(e, 0.0)))
        elif ann is not None and ann_date is not None:
            try:
                gap = (date.fromisoformat(str(e)[:10]) - ann_date).days
            except ValueError:
                gap = _ANNUAL_CAPEX_FALLBACK_MAX_DAYS + 1
            if -365 < gap <= _ANNUAL_CAPEX_FALLBACK_MAX_DAYS:
                out.append((e, v - (ann[1] / 4.0) - sbc.get(e, 0.0)))
                fallback_quarters += 1
            else:
                continue
        else:
            continue
        if e not in sbc:
            sbc_absent.append(e)          # not published for that quarter: unknown, kept apart from a declared zero
    meta: Dict[str, Any] = {}
    if fallback_quarters > 0 and ann is not None:
        meta.update(annual_capex=ann[1], annual_as_of=ann[0], quarters_prorated=fallback_quarters)
    window = [e for e, _ in out[:4]]
    missing = [e for e in window if e in sbc_absent]
    if missing:
        last = max(sbc) if sbc else None
        meta.update(sbc_missing_quarters=missing, sbc_last_reported=last)
    return out, (meta or None)


def _fcf_sbc(cf: CompanyFacts) -> List[Tuple[str, float]]:
    rows, _ = _fcf_sbc_with_meta(cf)
    return rows


def _sbc_missing_effect(cf: CompanyFacts, missing: List[str], last: Optional[str]) -> Optional[Dict[str, Any]]:
    """Margin points the starting margin would lose if stock-based pay kept its last known weight on revenue."""
    if not last:
        return None
    sbc_q, rev_q = quarters(cf, "stock_based_compensation"), quarters(cf, "revenue")
    s_t = S.ttm_at(sbc_q, last)
    r_t = S.ttm_at(rev_q, last)
    if not s_t or not r_t or not r_t[1]:
        return None
    share = s_t[1] / r_t[1]
    age = (date.fromisoformat(max(missing)[:10]) - date.fromisoformat(last[:10])).days
    return {"share": share, "points": -share * len(missing) / 4.0, "age_days": age}


def history(cf: CompanyFacts, tax: float) -> Dict[str, Optional[float]]:
    """Last 3 years (12-month windows ending 0, 4 and 8 quarters ago): the gap between net margin and
    cash margin (its median, or the statistic in valuation.net_margin_gap_statistic), the mean reinvestment
    rate ((NOPAT − cash flow) / revenue) and the revenue gained per dollar reinvested."""
    rev, ni, oi, cash = quarters(cf, "revenue"), quarters(cf, "net_income"), quarters(cf, "operating_income"), _fcf_sbc(cf)
    v = load()["valuation"]
    years = v["net_margin_gap_years"]
    gaps, rates, reinvested = [], [], []
    for k in range(years):
        r, n, o, c = ttm(rev, 4 * k), ttm(ni, 4 * k), ttm(oi, 4 * k), ttm(cash, 4 * k)
        if not (r and c and r[1]):
            continue
        if n:
            gaps.append((n[1] - c[1]) / r[1])
        if o:
            rates.append((o[1] * (1 - tax) - c[1]) / r[1])
            reinvested.append(o[1] * (1 - tax) - c[1])
    now, then = ttm(rev, 0), ttm(rev, 4 * years)
    s2c = (now[1] - then[1]) / sum(reinvested) if now and then and len(reinvested) == years and sum(reinvested) > 0 else None
    stat = getattr(statistics, v["net_margin_gap_statistic"])
    full = lambda xs: len(xs) == years
    return {"net_margin_gap": stat(gaps) if full(gaps) else None,
            "reinvestment_rate": statistics.mean(rates) if full(rates) else None, "sales_to_capital": s2c}


def has_starting_point(cf: CompanyFacts) -> bool:
    """True when the last 12 months of revenue (positive) and of FCF − SBC are both available."""
    rev, cash = ttm(quarters(cf, "revenue")), ttm(_fcf_sbc(cf))
    return bool(rev and rev[1] > 0 and cash is not None)


def base(cf: CompanyFacts, price: float, shares: float, net_debt: float, one_offs: Dict[str, Any],
         share_change: Optional[float], tax: float) -> Tuple[V.Base, List[Signal]]:
    """Starting point and the signals of the starting margin (reported and without one-offs)."""
    fcf_rows, capex_fb = _fcf_sbc_with_meta(cf)
    rev, cash = ttm(quarters(cf, "revenue")), ttm(fcf_rows)
    lo, hi = load()["valuation"]["share_change_bounds"]
    h = history(cf, tax)
    margin = cash[1] / rev[1]
    sigs = []
    notes = []
    if capex_fb and capex_fb.get("quarters_prorated"):
        notes.append(f"capex trimestral ausente en {capex_fb['quarters_prorated']} trimestre(s): "
                     f"prorrateado del último 10-K ({capex_fb['annual_capex'] / 1e6:,.2f} M$ a {capex_fb['annual_as_of']})")
    if capex_fb and capex_fb.get("sbc_missing_quarters"):
        n = len(capex_fb["sbc_missing_quarters"])
        last = capex_fb.get("sbc_last_reported")
        notes.append(f"remuneración en acciones no publicada en {n} de los 4 trimestres"
                     + (f" (último dato {last})" if last else " (nunca publicada)") + ": dato ausente, no cero declarado")
        effect = _sbc_missing_effect(cf, capex_fb["sbc_missing_quarters"], last)
        if effect is not None:
            sigs.append(Signal("sbc_missing_margin_effect", effect["points"], last,
                               f"si la remuneración en acciones mantuviera su último peso conocido ({effect['share']:.2%} de los "
                               f"ingresos a {last}), el margen de partida bajaría {abs(effect['points']) * 100:.2f} puntos; "
                               f"antigüedad del dato {effect['age_days']} días · sensibilidad, no entra en el DCF"))
    if notes:
        sigs.append(Signal("fcf_after_sbc_margin_ttm", margin, rev[0],
                           "(FCF − remuneración en acciones) / ingresos, 12 meses · " + " · ".join(notes)))
    if one_offs["items"]:
        margin += one_offs["after_tax"] / rev[1]
        sigs.append(Signal("fcf_after_sbc_margin_adjusted", margin, rev[0],
                           f"margen de partida sin extraordinarios pagados en caja: {cash[1] / rev[1]:.1%} {one_offs['after_tax'] / 1e6:+,.0f} M$ "
                           f"después de impuestos ({one_offs['tax_rate']:.0%}) de " + "; ".join(
                               f"{i['concept']} {i['cash'] / 1e6:+,.0f} M$ pagados ({i['months']} meses a {i['end']})" for i in one_offs["items"])))
    if one_offs.get("sensitivity"):
        sigs.append(Signal("one_off_unpaid_sensitivity", one_offs["sensitivity_after_tax"] / rev[1], rev[0],
                           "sensibilidad, no entra en el DCF: extraordinarios sin pago en caja comprobado (" + "; ".join(
                               f"{i['concept']} {i['amount'] / 1e6:+,.0f} M$: {i['cash_basis']}" for i in one_offs["sensitivity"])
                           + f") moverían el margen de partida {one_offs['sensitivity_after_tax'] / rev[1] * 100:+.2f} puntos"))
    b = V.Base(revenue=rev[1], margin=margin, net_debt=net_debt, shares=shares, price=price, as_of=rev[0],
               net_margin_gap=h["net_margin_gap"], share_change=min(hi, max(lo, share_change or 0.0)),
               reinvestment_rate=h["reinvestment_rate"], sales_to_capital=h["sales_to_capital"])
    return b, sigs


def scenario_terminal_growth(s: Dict[str, Any], pol: V.Policy) -> float:
    """Resolves a scenario's terminal growth from explicit `terminal_growth` or policy default."""
    if s.get("terminal_growth") is not None:
        return float(s["terminal_growth"])
    return pol.terminal_growth


def scenario_params(s: Dict[str, Any]) -> Tuple[float, float, Optional[float]]:
    """(growth_input, fcf_margin, half_life_years_or_None) for either Round 7 or legacy scenario dicts."""
    m = float(s["fcf_margin"])
    if s.get("year1_growth") is not None and s.get("half_life_years") is not None:
        return float(s["year1_growth"]), m, float(s["half_life_years"])
    return float(s["revenue_growth"]), m, None


def scenario_recovery(s: Dict[str, Any]) -> Optional[float]:
    """Growth the business returns to from year 2 (profiles with scenarios.recovery), else None."""
    if s.get("recovery_growth") is not None and s.get("half_life_years") is not None:
        return float(s["recovery_growth"])
    return None


def scenario_margin_terminal(s: Dict[str, Any]) -> Optional[float]:
    """Optional Year-10 steady-state (FCF − SBC) margin when growth slows to terminal_growth."""
    if s.get("margin_terminal") is not None:
        return float(s["margin_terminal"])
    return None


def scenarios(the: Dict[str, Any], anti: Optional[Dict[str, Any]], b: V.Base, pol: V.Policy,
              run_rate_growth: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """{name: {...}} with the bear adjusted by the antithesis (the more prudent of the two)
    and «what the price discounts» first."""
    v = load()["valuation"]
    sc = {k: dict(the["scenarios"][k]) for k in ("bear", "base", "bull")}
    adj = (anti or {}).get("bear_adjustment") or {}
    bear = sc["bear"]
    cur_g, cur_m, cur_hl = scenario_params(bear)
    cur_tg = scenario_terminal_growth(bear, pol)
    cand_g = float(adj["year1_growth"]) if adj.get("year1_growth") is not None else (
        float(adj["revenue_growth"]) if adj.get("revenue_growth") is not None and cur_hl is None else cur_g
    )
    cand_hl = float(adj["half_life_years"]) if adj.get("half_life_years") is not None and cur_hl is not None else cur_hl
    cand_m = float(adj["fcf_margin"]) if adj.get("fcf_margin") is not None else cur_m
    cand_tg = float(adj["terminal_growth"]) if adj.get("terminal_growth") is not None else cur_tg
    cur_rec = scenario_recovery(bear)
    cand_rec = float(adj["recovery_growth"]) if adj.get("recovery_growth") is not None and cur_hl is not None else cur_rec
    changed = (cand_g != cur_g) or (cand_hl != cur_hl) or (cand_m != cur_m) or (cand_tg != cur_tg) or (cand_rec != cur_rec)
    if changed and V.value_per_share(b, cand_g, cand_m, replace(pol, terminal_growth=cand_tg), half_life=cand_hl, recovery=cand_rec) < V.value_per_share(b, cur_g, cur_m, replace(pol, terminal_growth=cur_tg), half_life=cur_hl, recovery=cur_rec):
        if cur_hl is not None:
            bear["year1_growth"] = cand_g
            bear["half_life_years"] = cand_hl
            if cand_rec is not None:
                bear["recovery_growth"] = cand_rec
        else:
            bear["revenue_growth"] = cand_g
        bear["fcf_margin"] = cand_m
        if adj.get("terminal_growth") is not None:
            bear["terminal_growth"] = cand_tg
        bear["adjusted_by_antithesis"] = True
        bear["evidence"] = adj.get("evidence") or bear.get("evidence")
        bear["narrative"] = adj.get("why") or bear.get("narrative", "")
    if run_rate_growth is not None:
        rev_info = V.reverse_dcf_half_life(
            b, pol, run_rate_growth,
            tuple(v["half_life_bounds"]), tuple(v["reverse_dcf_growth_bounds"]), v["default_half_life"],
        )
        if rev_info["mode"] != "unsolvable":
            sc = {"price": {"year1_growth": rev_info["year1_growth"], "half_life_years": rev_info["half_life_years"],
                            "revenue_growth": rev_info["cagr_5y"], "fcf_margin": b.margin,
                            "reverse_mode": rev_info["mode"],
                            "narrative": "DCF inverso desde el ritmo actual con el margen de partida",
                            "evidence": ["S:reverse_dcf_growth"]}, **sc}
    else:
        implied = V.reverse_dcf(b, pol, *v["reverse_dcf_growth_bounds"])
        if implied is not None:
            sc = {"price": {"revenue_growth": implied, "fcf_margin": b.margin, "narrative": "DCF inverso con el margen de partida",
                            "evidence": ["S:reverse_dcf_growth"]}, **sc}
    return sc


def mechanical_scenarios(
    lim: Optional[Dict[str, Any]],
    b: Optional[V.Base],
    pol: V.Policy,
    run_rate_growth: Optional[float] = None,
    calibrated: Optional[Dict[str, Any]] = None,
    anchors: Optional[Dict[str, float]] = None,
    profile_terminal: Optional[float] = None,
    terminal_bounds: Optional[List[float]] = None,
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Mechanical bear/base/bull scenarios using the empirically calibrated general growth &
    (FCF − SBC) margin model (`config/growth_model.json`, P25/P50/P75 + growth-linked steady-state
    terminal margin) when available, falling back to empirical universe base rates (`lim`).

    Terminal growth per scenario uses the same data anchors as the LLM mode (`growth.assemble`
    `terminal_anchors`, within the profile's `terminal_growth_bounds`); a profile that fixes its own
    terminal growth keeps it. With a starting margin at or below zero there is no documented recovery
    path in this mode, so there are no scenarios (more growth would destroy more value and the
    favourable case would be worth less than the adverse one)."""
    if b is None or b.margin <= 0:
        return None
    v = load()["valuation"]
    g_lo, g_hi = v["assumption_bounds"]["revenue_growth"]
    m_lo, m_hi = v["assumption_bounds"]["fcf_margin"]

    def _clamp_g(val: float) -> float:
        return round(min(float(g_hi), max(float(g_lo), float(val))), 4)

    def _clamp_m(val: float) -> float:
        return round(min(float(m_hi), max(float(m_lo), float(val))), 4)

    m_cur = _clamp_m(b.margin)

    use_cal = bool(
        calibrated
        and calibrated.get("cagr_5y_p25") is not None
        and calibrated.get("cagr_5y_p50") is not None
        and calibrated.get("cagr_5y_p75") is not None
    )
    if use_cal:
        assert calibrated is not None
        g_bear, g_base, g_bull = sorted((
            _clamp_g(float(calibrated["cagr_5y_p25"])),
            _clamp_g(float(calibrated["cagr_5y_p50"])),
            _clamp_g(float(calibrated["cagr_5y_p75"])),
        ))
        use_cal_m = bool(
            calibrated.get("margin_5y_p25") is not None
            and calibrated.get("margin_5y_p50") is not None
            and calibrated.get("margin_5y_p75") is not None
        )
        if use_cal_m:
            m_bear, m_base, m_bull = sorted((
                _clamp_m(float(calibrated["margin_5y_p25"])),
                _clamp_m(float(calibrated["margin_5y_p50"])),
                _clamp_m(float(calibrated["margin_5y_p75"])),
            ))
            m_note = "margen FCF-SBC año 5 calibrado"
        else:
            m_bear = m_base = m_bull = m_cur
            m_note = "margen FCF-SBC actual"
        arch_lbl = calibrated.get("archetype_label") or calibrated.get("archetype") or "general"
        sz_lbl = calibrated.get("size_bucket") or "?"
        note = f"Modelo calibrado ({arch_lbl}, {sz_lbl}) y {m_note}"
        t_mid = calibrated.get("terminal_hint")
        t_bear = calibrated.get("terminal_bear") if calibrated.get("terminal_bear") is not None else t_mid
        t_bull = calibrated.get("terminal_bull") if calibrated.get("terminal_bull") is not None else t_mid
        sc: Dict[str, Dict[str, Any]] = {
            "bear": {"revenue_growth": g_bear, "fcf_margin": m_bear, "narrative": f"Percentil 25 calibrado · {note}", "evidence": ["growth_model:p25"]},
            "base": {"revenue_growth": g_base, "fcf_margin": m_base, "narrative": f"Mediana calibrada (P50) · {note}", "evidence": ["growth_model:p50"]},
            "bull": {"revenue_growth": g_bull, "fcf_margin": m_bull, "narrative": f"Percentil 75 calibrado · {note}", "evidence": ["growth_model:p75"]},
        }
        if profile_terminal is None and anchors:
            lo, hi = (terminal_bounds or [None, None])[:2]
            for k in ("bear", "base", "bull"):
                t = float(anchors[k])
                t = max(float(lo), t) if lo is not None else t
                t = min(float(hi), t) if hi is not None else t
                sc[k]["terminal_growth"] = round(t, 4)
        elif profile_terminal is None and t_mid is not None:
            sc["bear"]["terminal_growth"] = round(float(t_bear), 4)
            sc["base"]["terminal_growth"] = round(float(t_mid), 4)
            sc["bull"]["terminal_growth"] = round(float(t_bull), 4)
        mt_mid = calibrated.get("margin_terminal")
        if mt_mid is not None:
            mt_b = calibrated.get("margin_terminal_bear") if calibrated.get("margin_terminal_bear") is not None else mt_mid
            mt_u = calibrated.get("margin_terminal_bull") if calibrated.get("margin_terminal_bull") is not None else mt_mid
            mt_bear, mt_base, mt_bull = sorted((_clamp_m(mt_b), _clamp_m(mt_mid), _clamp_m(mt_u)))
            sc["bear"]["margin_terminal"] = mt_bear
            sc["base"]["margin_terminal"] = mt_base
            sc["bull"]["margin_terminal"] = mt_bull
    else:
        if not lim:
            return None
        g = lim.get("growth") or {}
        p25, p50, p75 = g.get("p25"), g.get("p50"), g.get("p75")
        if p25 is None or p50 is None or p75 is None:
            return None
        g_bear, g_base, g_bull = sorted((_clamp_g(p25), _clamp_g(p50), _clamp_g(p75)))
        bucket_lbl = g.get("bucket") or "comparables"
        n_cases = g.get("n") or 0
        note = f"Escenario mecánico por tasas base ({bucket_lbl}, {n_cases} casos) y margen FCF-SBC actual"
        sc = {
            "bear": {"revenue_growth": g_bear, "fcf_margin": m_cur, "narrative": f"Percentil 25 histórico · {note}", "evidence": ["base_rates:p25"]},
            "base": {"revenue_growth": g_base, "fcf_margin": m_cur, "narrative": f"Mediana histórica (P50) · {note}", "evidence": ["base_rates:p50"]},
            "bull": {"revenue_growth": g_bull, "fcf_margin": m_cur, "narrative": f"Percentil 75 histórico · {note}", "evidence": ["base_rates:p75"]},
        }

    if run_rate_growth is not None:
        rev_info = V.reverse_dcf_half_life(
            b, pol, run_rate_growth,
            tuple(v["half_life_bounds"]), tuple(v["reverse_dcf_growth_bounds"]), v["default_half_life"],
        )
        if rev_info["mode"] != "unsolvable":
            sc = {"price": {"year1_growth": rev_info["year1_growth"], "half_life_years": rev_info["half_life_years"],
                            "revenue_growth": rev_info["cagr_5y"], "fcf_margin": b.margin,
                            "reverse_mode": rev_info["mode"],
                            "narrative": "DCF inverso desde el ritmo actual con el margen de partida",
                            "evidence": ["S:reverse_dcf_growth"]}, **sc}
    else:
        implied = V.reverse_dcf(b, pol, *v["reverse_dcf_growth_bounds"])
        if implied is not None:
            sc = {"price": {"revenue_growth": implied, "fcf_margin": b.margin, "narrative": "DCF inverso con el margen de partida",
                            "evidence": ["S:reverse_dcf_growth"]}, **sc}
    return sc


def apply_smell_test(sc: Dict[str, Dict[str, Any]], smell: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Applies one-shot smell-test adjustments (if `keep` is False) to a copy of `sc`."""
    if not smell or smell.get("keep", True):
        return sc
    out = {k: dict(v) for k, v in sc.items()}
    adjs = smell.get("adjustments") or {}
    for k in ("bear", "base", "bull"):
        a = adjs.get(k) or {}
        if not isinstance(a, dict):
            continue
        changed = False
        for field in ("year1_growth", "half_life_years", "revenue_growth", "fcf_margin", "margin_terminal", "terminal_growth", "recovery_growth"):
            if a.get(field) is not None and (field in out[k] or field in ("year1_growth", "half_life_years", "fcf_margin", "margin_terminal", "terminal_growth", "recovery_growth")):
                out[k][field] = float(a[field])
                changed = True
        if changed:
            out[k]["adjusted_by_smell_test"] = True
            if a.get("why"):
                out[k]["smell_test_why"] = a["why"]
            if a.get("evidence"):
                out[k]["evidence"] = list(dict.fromkeys(list(out[k].get("evidence") or []) + list(a["evidence"])))
    return out


def scenario_probabilities(
    sigs: List[Signal],
    profile: Optional[Dict[str, Any]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, float], str]:
    """Deterministic per-company scenario probabilities (Option A, config/deep.json):
    starts from 25/50/25 and shifts boundedly from critical alerts, 5y operating-margin
    stability, guidance track record and strategy strengths. Always sums to 1.00."""
    v = cfg if cfg is not None else load()["valuation"]
    dp = v.get("dynamic_probabilities") or {}
    if not dp.get("enabled", False):
        fixed = dict(v["scenario_probabilities"])
        return fixed, "fija por política (config/deep.json)"

    base_p = dp["base"]
    bear = float(base_p["bear"])
    base = float(base_p["base"])
    bull = float(base_p["bull"])
    reasons: List[str] = []

    def _shift(sh: Dict[str, Any]) -> None:
        nonlocal bear, base, bull
        bear += float(sh.get("bear", 0.0))
        base += float(sh.get("base", 0.0))
        bull += float(sh.get("bull", 0.0))

    # 1. Critical danger checklist alerts
    tests_cfg = ((profile or {}).get("checklist") or {}).get("tests") or {}
    crit_reds = crit_ambers = 0
    if tests_cfg:
        chk, _ = S.checklist(sigs, profile)
        for tname, sig in chk:
            if sig is None or tests_cfg[tname].get("severity", "critical") == "warning":
                continue
            if sig.color == "red":
                crit_reds += 1
            elif sig.color == "amber":
                crit_ambers += 1
    cr = dp.get("critical_reds") or {}
    n_red = min(crit_reds, int(cr["max_count"]))
    if n_red > 0:
        db_r = n_red * float(cr["bear_per_item"])
        du_r = n_red * float(cr["bull_per_item"])
        bear += db_r
        bull += du_r
        reasons.append(f"{crit_reds} crítica(s) roja(s) ({db_r:+.0%} bajista)")
    ca = dp.get("critical_ambers") or {}
    n_amb = min(crit_ambers, int(ca["max_count"]))
    if n_amb > 0:
        db_a = n_amb * float(ca["bear_per_item"])
        du_a = n_amb * float(ca["bull_per_item"])
        bear += db_a
        bull += du_a
        reasons.append(f"{crit_ambers} crítica(s) ámbar ({db_a:+.0%} bajista)")

    by = {s.name: s.value for s in sigs if s.value is not None}

    # 2. 5-year operating margin stability
    ms = dp.get("margin_stability") or {}
    m_std = by.get(ms.get("signal", "operating_margin_5y_std"))
    if m_std is not None:
        if m_std <= float(ms["stable_max"]):
            sh = ms["stable_shift"]
            _shift(sh)
            reasons.append(f"margen operativo estable (desv. 5a {m_std:.1%}, {sh['base']:+.0%} normal)")
        elif m_std >= float(ms["volatile_min"]):
            sh = ms["volatile_shift"]
            _shift(sh)
            reasons.append(f"margen operativo volátil (desv. 5a {m_std:.1%}, {sh['bear']:+.0%} bajista)")

    # 3. Guidance track record
    gd = dp.get("guidance") or {}
    g_chk = by.get(gd.get("checked_signal", "guidance_checked"))
    g_miss = by.get(gd.get("miss_signal", "guidance_miss_share"))
    if g_chk is not None and g_miss is not None:
        if g_chk >= int(gd["perfect_min_checked"]) and g_miss == 0.0:
            sh = gd["perfect_shift"]
            _shift(sh)
            reasons.append(f"guía cumplida {int(g_chk)}/{int(g_chk)} ({sh['bear']:+.0%} bajista)")
        elif g_chk >= int(gd["weak_min_checked"]) and g_miss >= float(gd["high_miss_min"]):
            sh = gd["high_miss_shift"]
            _shift(sh)
            reasons.append(f"incumplimiento de guía {g_miss:.0%} en {int(g_chk)} periodos ({sh['bear']:+.0%} bajista)")
        elif g_chk >= int(gd["weak_min_checked"]) and g_miss >= float(gd["mid_miss_min"]):
            sh = gd["mid_miss_shift"]
            _shift(sh)
            reasons.append(f"incumplimiento parcial de guía {g_miss:.0%} en {int(g_chk)} periodos ({sh['bear']:+.0%} bajista)")

    # 4. Strategy strengths
    st_cfg = dp.get("strengths") or {}
    if profile and profile.get("strengths"):
        sig_map = {s.name: {"value": s.value, "as_of": s.as_of, "detail": s.detail} for s in sigs}
        st_rows = S.evaluate_strengths(sig_map, profile)
        s_total = len(st_rows)
        s_met = sum(1 for r in st_rows if r["met"])
        req_zero = bool(st_cfg.get("strong_requires_zero_critical_reds", True))
        if s_met >= int(st_cfg["strong_min_met"]) and (not req_zero or crit_reds == 0):
            sh = st_cfg["strong_shift"]
            _shift(sh)
            reasons.append(f"{s_met}/{s_total} fortalezas ({sh['bull']:+.0%} alcista)")
        elif s_total > 0 and s_met <= int(st_cfg["weak_max_met"]):
            sh = st_cfg["weak_shift"]
            _shift(sh)
            reasons.append(f"solo {s_met}/{s_total} fortalezas ({sh['bear']:+.0%} bajista)")

    # Bounded clamp + exact sum = 1.00
    bounds = dp.get("bounds") or {}
    b_lo, b_hi = bounds.get("bear", [0.15, 0.45])
    u_lo, u_hi = bounds.get("bull", [0.10, 0.35])
    base_min = float(bounds["base_min"])
    bear = round(min(float(b_hi), max(float(b_lo), bear)), 4)
    bull = round(min(float(u_hi), max(float(u_lo), bull)), 4)
    base = round(1.0 - bear - bull, 4)
    if base < base_min:
        excess = round(base_min - base, 4)
        trim_u = min(excess, max(0.0, bull - float(u_lo)))
        bull = round(bull - trim_u, 4)
        rem = round(excess - trim_u, 4)
        if rem > 0:
            bear = round(max(float(b_lo), bear - rem), 4)
        base = round(1.0 - bear - bull, 4)

    probs = {"bear": bear, "base": base, "bull": bull}
    summary = f"{bear:.0%}/{base:.0%}/{bull:.0%}"
    start = f"{float(base_p['bear']):.0%}/{float(base_p['base']):.0%}/{float(base_p['bull']):.0%}".replace("%", "")
    if reasons:
        basis = f"por empresa desde {start}: {'; '.join(reasons)} → {summary}"
    else:
        basis = f"por empresa desde {start}: sin ajustes ({summary})"
    return probs, basis


def compute(sc: Dict[str, Dict[str, Any]], b: V.Base, pol: V.Policy,
            ngv_per_share: Optional[float] = None, run_rate_growth: Optional[float] = None,
            probabilities: Optional[Dict[str, float]] = None,
            probability_basis: Optional[str] = None) -> Dict[str, Any]:
    """Everything the report shows about the scenarios."""
    v = load()["valuation"]
    probs = dict(probabilities) if probabilities else dict(v["scenario_probabilities"])
    basis = probability_basis or "fija por política (config/deep.json)"
    step = v["range_discount_rate_step"]
    out: Dict[str, Any] = {
        "scenarios": {},
        "policy": {"discount_rate": pol.discount_rate, "terminal_growth": pol.terminal_growth},
        "probabilities": probs,
        "probability_basis": basis,
    }
    for name, s in sc.items():
        g_in, m, hl = scenario_params(s)
        rec = scenario_recovery(s)
        tg = scenario_terminal_growth(s, pol) if name != "price" else pol.terminal_growth
        mt = scenario_margin_terminal(s) if name != "price" else None
        p_s = replace(pol, terminal_growth=tg)
        rows = V.project(b, g_in, m, p_s, half_life=hl, recovery=rec, margin_terminal=mt)
        c5 = V.cagr_5y(rows, b.revenue, p_s.explicit_years) if hl is not None else g_in
        c25 = V.cagr_years_2_to_5(rows, p_s.explicit_years)
        g5 = rows[p_s.explicit_years - 1]["growth"] if len(rows) >= p_s.explicit_years else g_in
        rng = V.scenario_range(b, g_in, m, p_s, step, half_life=hl, recovery=rec, margin_terminal=mt)
        eps1 = rows[0].get("eps")
        spec = (g_in, m, hl, tg, rec, mt)
        x = {
            "revenue_growth": c5, "year1_growth": rows[0]["growth"], "half_life_years": hl, "recovery_growth": rec,
            "year5_growth": g5, "year2_5_cagr": c25, "fcf_margin": m, "margin_terminal": mt,
            "terminal_growth": tg,
            "probability": probs.get(name), "range": rng, "rows": rows,
            "implied_return": V.implied_return(b, {name: spec}, p_s),
            "pe_today": b.price / eps1 if eps1 and eps1 > 0 else None,
            "pe_justified": rng["mid"] / eps1 if eps1 and eps1 > 0 else None,
            "sales_to_capital": V.implied_sales_to_capital(b, g_in, m, p_s, half_life=hl, recovery=rec),
            "reverse_mode": s.get("reverse_mode"),
        }
        out["scenarios"][name] = x
    three = {}
    for k in ("bear", "base", "bull"):
        g_in, m, hl = scenario_params(sc[k])
        tg = scenario_terminal_growth(sc[k], pol)
        three[k] = (g_in, m, hl, tg, scenario_recovery(sc[k]), scenario_margin_terminal(sc[k]))
    out["weighted_return"] = V.implied_return(b, three, pol, probs)
    if run_rate_growth is not None:
        by_hl = V.reverse_dcf_half_life_by_rate(
            b, pol, step, run_rate_growth,
            tuple(v["half_life_bounds"]), tuple(v["reverse_dcf_growth_bounds"]), v["default_half_life"],
        )
        out["reverse_dcf"] = {
            "run_rate_growth": run_rate_growth,
            "at_policy": by_hl[pol.discount_rate],
            "by_rate": {str(r): info for r, info in by_hl.items()},
        }
        out["reverse_by_rate"] = {r: info["cagr_5y"] for r, info in by_hl.items()}
    else:
        out["reverse_by_rate"] = V.reverse_dcf_by_rate(b, pol, step, *v["reverse_dcf_growth_bounds"])
    base_g, base_m, base_hl = scenario_params(sc["base"])
    base_tg = scenario_terminal_growth(sc["base"], pol)
    base_mt = scenario_margin_terminal(sc["base"])
    out["sensitivity"] = V.sensitivity(b, base_g, base_m, replace(pol, terminal_growth=base_tg), v["sensitivity_steps"], half_life=base_hl,
                                       recovery=scenario_recovery(sc["base"]), margin_terminal=base_mt)
    out["coherence"] = coherence(b, out["scenarios"])
    comp = V.comparison({k: out["scenarios"][k]["range"]["mid"] for k in ("bear", "base", "bull")}, b.price, probs)
    out["comparison"] = comp
    out["margin_of_safety"] = {
        "no_growth": V.margin_of_safety(ngv_per_share, b.price),
        "bear": V.margin_of_safety(out["scenarios"]["bear"]["range"]["mid"], b.price),
        "base": V.margin_of_safety(out["scenarios"]["base"]["range"]["mid"], b.price),
        "weighted": V.margin_of_safety(comp["weighted_value"], b.price),
    }
    return out


def coherence(b: V.Base, scen: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Revenue gained per dollar reinvested in each scenario against the company's own history. Only
    measurable when the company reinvests at least valuation.coherence.min_reinvestment_rate of its
    revenue; otherwise the per-scenario figures mean nothing and are dropped."""
    coh = load()["valuation"]["coherence"]
    hist, rate = b.sales_to_capital, b.reinvestment_rate
    measurable = hist is not None and rate is not None and rate >= coh["min_reinvestment_rate"]
    out = {"measurable": measurable, "historical_sales_to_capital": hist if measurable else None, "reinvestment_rate": rate,
           "min_reinvestment_rate": coh["min_reinvestment_rate"], "limit_ratio": coh["max_sales_to_capital_ratio"], "warnings": []}
    for k in ("bear", "base", "bull"):
        if not measurable:
            scen[k]["sales_to_capital"] = None
        elif scen[k]["sales_to_capital"] and scen[k]["sales_to_capital"] > hist * coh["max_sales_to_capital_ratio"]:
            out["warnings"].append(k)
    return out


def guidance_contrast(res: Dict[str, Any], checks: List[Dict[str, Any]], b: V.Base, cal_end) -> Optional[Dict[str, Any]]:
    """EPS of year 1 of each scenario against the latest GAAP EPS guidance for a fiscal year that ends
    in the next 12 months (the projection year and the fiscal year need not coincide: both dates shown)."""
    future = [g for g in checks if g["metric"] == "eps_gaap" and g["fiscal_quarter"] == 0 and g["end"] > (b.as_of or "")]
    if not future:
        return None
    g = min(future, key=lambda g: g["end"])
    return {"guidance": g, "year1_end": res["scenarios"]["base"]["rows"][0]["period_end"],
            "eps": {k: res["scenarios"][k]["rows"][0].get("eps") for k in ("bear", "base", "bull")}}


def as_diagnostic(res: Dict[str, Any], cash_quality: Dict[str, Any]) -> Dict[str, Any]:
    """Numbers of a sheet not valuable by this method: the ranges stay as a diagnostic, and the figures any screen
    could turn into a ceiling, a margin of safety or an expected return are moved under `diagnostic`."""
    res["valuation_status"] = "diagnostic"
    res["cash_quality"] = cash_quality
    res["diagnostic"] = {k: res.pop(k) for k in ("comparison", "margin_of_safety", "weighted_return") if k in res}
    return res


def store(conn: sqlite3.Connection, aid: int, sc: Dict[str, Dict[str, Any]], res: Dict[str, Any], pol: V.Policy,
          diagnostic: bool = False) -> None:
    """Scenario rows, assumptions and the projection. A sheet not valuable by this method (`diagnostic`)
    keeps only the assumptions: without scenario rows no screen can derive a ceiling from it."""
    probs = res.get("probabilities") or load()["valuation"]["scenario_probabilities"]
    basis = res.get("probability_basis") or "fija por política (config/deep.json)"
    for name, x in res["scenarios"].items():
        s = sc[name]
        if not diagnostic:
            upsert(conn, "scenario", {"analysis_id": aid, "name": name, "probability": probs.get(name),
                                      "probability_basis": basis if name in probs else "DCF inverso",
                                      "value_low": x["range"]["low"], "value_mid": x["range"]["mid"], "value_high": x["range"]["high"],
                                      "implied_return": x["implied_return"]}, ["analysis_id", "name"])
        assums = [("revenue_growth", (1, pol.explicit_years), x["revenue_growth"]),
                  ("fcf_margin", (pol.explicit_years, pol.explicit_years), x["fcf_margin"])]
        if x.get("half_life_years") is not None:
            assums += [("year1_growth", (1, 1), x["year1_growth"]),
                       ("half_life_years", (1, pol.explicit_years), x["half_life_years"])]
        if x.get("recovery_growth") is not None:
            assums.append(("recovery_growth", (2, pol.explicit_years), x["recovery_growth"]))
        if x.get("terminal_growth") is not None and abs(x["terminal_growth"] - pol.terminal_growth) > 1e-9:
            assums.append(("terminal_growth", (pol.explicit_years + pol.fade_years, pol.explicit_years + pol.fade_years), x["terminal_growth"]))
        if x.get("margin_terminal") is not None and abs(x["margin_terminal"] - x["fcf_margin"]) > 1e-4:
            assums.append(("margin_terminal", (pol.explicit_years + pol.fade_years, pol.explicit_years + pol.fade_years), x["margin_terminal"]))
        rationale = s.get("narrative", "")
        if s.get("adjusted_by_smell_test"):
            # The value in force comes from the plausibility review: keep its reason next to the first one.
            rationale = (f"{rationale} · Revisión de plausibilidad: {s.get('smell_test_why') or 'sin motivo escrito'}"
                         if rationale else f"Revisión de plausibilidad: {s.get('smell_test_why') or 'sin motivo escrito'}")
        for var, years, val in assums:
            upsert(conn, "assumption", {"analysis_id": aid, "scenario": name, "variable": var, "year_from": years[0],
                                        "year_to": years[1], "value": val, "rationale": rationale,
                                        "evidence": s.get("evidence", [])}, ["analysis_id", "scenario", "variable"])
        for r in ([] if diagnostic else x["rows"]):
            upsert(conn, "projection", {"analysis_id": aid, "scenario": name, "year": r["year"], "period_end": r["period_end"],
                                        "growth": r["growth"], "revenue": r["revenue"], "fcf_margin": r["margin"],
                                        "cash_flow": r["cash_flow"], "net_margin": r.get("net_margin"), "net_income": r.get("net_income"),
                                        "shares": r.get("shares"), "eps": r.get("eps")}, ["analysis_id", "scenario", "year"])
    conn.commit()


def bear_balance(cik: str, cf: CompanyFacts, cutoff: str, res: Dict[str, Any], years: int, online: bool = False) -> Dict[str, Any]:
    mat = capital.maturities(cik, cf, cutoff, online=online)
    return capital.bear_balance(mat, res["scenarios"]["bear"]["rows"][:years])
