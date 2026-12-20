"""Signals of lost strength, computed from companyfacts (Python only, no LLM).

Quarterly series (latest first) are built from the extracted facts; every signal keeps the date of
its data. The value-trap checklist turns some of them into red / amber / green with the thresholds
of config/deep.json. Missing data is a missing signal (grey), never a bad one.
"""
import re
import statistics
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from src.deep.config import load
from src.financials.facts import CompanyFacts, Fact

QDAYS = 91.25


@dataclass
class Signal:
    name: str
    value: Optional[float]
    as_of: Optional[str] = None
    detail: str = ""
    color: Optional[str] = None      # red | amber | green | None (no data or informative)


@dataclass
class Series:
    """A quarterly series, latest first: [(period end, value)]."""
    points: List[Tuple[str, float]] = field(default_factory=list)

    def latest(self) -> Optional[Tuple[str, float]]:
        return self.points[0] if self.points else None


def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def _year_before(points: List[Tuple[str, float]], end: str, tol: int = 20) -> Optional[float]:
    for e, v in points:
        if abs((_d(end) - _d(e)).days - 364) <= tol:
            return v
    return None


def quarters(cf: CompanyFacts, concept: str) -> List[Tuple[str, float]]:
    return [(q.end, q.val) for q in cf.quarters.get(concept, []) if q.val is not None]


def instants(cf: CompanyFacts, concept: str) -> List[Tuple[str, float]]:
    pts = cf.instants.get(concept, {})
    return sorted(((f.end, f.val) for f in pts.values() if f.val is not None), reverse=True)


def gross_profit_quarters(cf: CompanyFacts) -> List[Tuple[str, float]]:
    """Reported gross profit or, when missing for a quarter, revenue − cost of revenue."""
    gp = dict(quarters(cf, "gross_profit"))
    cost = dict(quarters(cf, "cost_of_revenue"))
    for end, rev in quarters(cf, "revenue"):
        if end not in gp and end in cost:
            gp[end] = rev - cost[end]
    return sorted(gp.items(), reverse=True)


def yoy(points: List[Tuple[str, float]]) -> List[Tuple[str, float]]:
    out = []
    for end, v in points:
        prior = _year_before(points, end)
        if prior is not None and prior > 0:
            out.append((end, v / prior - 1.0))
    return out


def ratio_series(num: List[Tuple[str, float]], den: List[Tuple[str, float]], scale: float = 1.0) -> List[Tuple[str, float]]:
    d = dict(den)
    return [(e, scale * v / d[e]) for e, v in num if d.get(e)]


def ttm(points: List[Tuple[str, float]], start: int = 0) -> Optional[Tuple[str, float]]:
    """Sum of four consecutive quarters starting at index `start` (they must span about a year)."""
    window = points[start:start + 4]
    if len(window) < 4 or (_d(window[0][0]) - _d(window[-1][0])).days > 300:
        return None
    return window[0][0], sum(v for _, v in window)


def ttm_at(points: List[Tuple[str, float]], end: Optional[str], tol: int = 20) -> Optional[Tuple[str, float]]:
    """Twelve months of a series ending on `end` (± `tol` days): two series are only combined in a ratio
    when both cover the same period. None when the series has no window ending there (absent, not zero)."""
    if not end:
        return None
    for i, (e, _) in enumerate(points):
        if abs((_d(e) - _d(end)).days) <= tol:
            return ttm(points, i)
    return None


def ttm_series(points: List[Tuple[str, float]], n: int = 16) -> List[Tuple[str, float]]:
    return [t for t in (ttm(points, i) for i in range(n)) if t]


def eps_on_latest_basis(cf: CompanyFacts, value: float, filed: Optional[str], *, symbol: Optional[str] = None) -> float:
    """A per-share figure presented on `filed` brought once to the share basis after every split or reverse
    split known to the extraction. A figure restated after a split was filed after it and is not adjusted again."""
    from src.financials.facts import split_factor_after

    return value / split_factor_after(getattr(cf, "split_events", None) or [], filed or "", "9999-12-31", symbol=symbol)


def forward_book(cf: CompanyFacts) -> Tuple[List[Tuple[str, float]], str]:
    """Remaining performance obligations if reported; otherwise deferred revenue (current + noncurrent)."""
    rpo = instants(cf, "remaining_performance_obligation")
    if len(rpo) >= 2:
        return rpo, "RPO"
    cur = dict(instants(cf, "deferred_revenue_current"))
    non = dict(instants(cf, "deferred_revenue_noncurrent"))
    pts = sorted(((e, v + non.get(e, 0.0)) for e, v in cur.items()), reverse=True)
    return pts, "ingresos diferidos"


def _mean(xs: List[float]) -> Optional[float]:
    return sum(xs) / len(xs) if xs else None


# ---------------------------------------------------------------------------
# Series used by signals and by the invalidation criteria
# ---------------------------------------------------------------------------

def series(cf: CompanyFacts) -> Dict[str, List[Tuple[str, float]]]:
    """Every quarterly series DEEP measures, latest first. The invalidation catalog is a subset."""
    rev = quarters(cf, "revenue")
    gp = gross_profit_quarters(cf)
    op = quarters(cf, "operating_income")
    cost = quarters(cf, "cost_of_revenue")
    book, _ = forward_book(cf)
    from src.deep import numbers as N   # one definition of FCF − SBC: the DCF starting point is measured the same way

    fcf_sbc = N._fcf_sbc(cf)
    rev_ttm_pts = ttm_series(rev)
    rev_ttm, fcf_ttm = dict(rev_ttm_pts), ttm_series(fcf_sbc)
    eps_fy = sorted(((e, eps_on_latest_basis(cf, f.val, f.filed)) for e, f in cf.annual.get("eps_diluted", {}).items()
                     if f.val is not None), reverse=True)
    return {
        "revenue": rev,
        "revenue_ttm": rev_ttm_pts,
        "revenue_ttm_yoy": yoy(rev_ttm_pts),
        "revenue_yoy": yoy(rev),
        "gross_profit_yoy": yoy(gp),
        "gross_margin": ratio_series(gp, rev),
        "operating_margin": ratio_series(op, rev),
        "fcf_after_sbc_margin_ttm": [(e, v / rev_ttm[e]) for e, v in fcf_ttm if rev_ttm.get(e)],
        "forward_book_yoy": yoy(book),
        "dso_days": ratio_series(instants(cf, "accounts_receivable"), rev, QDAYS),
        "dio_days": ratio_series(instants(cf, "inventory"), cost, QDAYS),
        "eps_diluted_fy": eps_fy,
    }


# ---------------------------------------------------------------------------
# Company signals
# ---------------------------------------------------------------------------

def _ttm_ratio(num, den, start=0):
    b = ttm(den, start)
    a = ttm_at(num, b[0]) if b else None
    return a[1] / b[1] if a and b and b[1] else None


def company_signals(cf: CompanyFacts, business_model: Optional[str] = None) -> List[Signal]:
    """`business_model` (FAST's classification): the capex test is skipped for the models in
    signals.capex_test_skip_business_models, whose amortization is mostly acquired intangibles."""
    cfg = load()["signals"]
    recent, before = cfg["quarters_recent"], cfg["quarters_before"]
    s = series(cf)
    out: List[Signal] = []
    rev = s["revenue"]

    g = s["revenue_yoy"]
    if g:
        out.append(Signal("revenue_yoy", g[0][1], g[0][0], "crecimiento interanual de los ingresos del último trimestre"))
    if len(g) >= recent + before:
        a = _mean([v for _, v in g[:recent]]) - _mean([v for _, v in g[recent:recent + before]])
        out.append(Signal("revenue_yoy_acceleration", a, g[0][0],
                          f"media de los {recent} últimos trimestres menos la de los {before} anteriores"))
    gpy = s["gross_profit_yoy"]
    if gpy:
        out.append(Signal("gross_profit_yoy", gpy[0][1], gpy[0][0], "crecimiento interanual del beneficio bruto"))

    rev_ttm = ttm_series(rev)
    if len(rev_ttm) >= 5:
        prior = _year_before(rev_ttm, rev_ttm[0][0])
        if prior:
            out.append(Signal("revenue_ttm_yoy", rev_ttm[0][1] / prior - 1, rev_ttm[0][0], "ingresos de 12 meses frente a los de un año antes"))

    gp = gross_profit_quarters(cf)
    for name, num, label in (("gross_margin_vs_3y", gp, "margen bruto"),
                             ("operating_margin_vs_3y", quarters(cf, "operating_income"), "margen operativo")):
        now = _ttm_ratio(num, rev, 0)
        past = [x for x in (_ttm_ratio(num, rev, 4 * k) for k in (1, 2, 3)) if x is not None]
        if now is not None and past:
            out.append(Signal(name, now - _mean(past), rev[0][0] if rev else None,
                              f"{label} de 12 meses ({now:.1%}) menos su media de los {len(past)} años anteriores"))

    book, kind = forward_book(cf)
    rev_ttm_g = next((x.value for x in out if x.name == "revenue_ttm_yoy"), None)
    latest_rev = rev[0][0] if rev else None
    by = yoy(book)
    if by and rev_ttm_g is not None and (latest_rev is None or abs((_d(latest_rev) - _d(by[0][0])).days) <= 120):
        out.append(Signal("forward_book_yoy", by[0][1], by[0][0], f"variación interanual de {kind}"))
        out.append(Signal("forward_book_vs_revenue", by[0][1] - rev_ttm_g, by[0][0],
                          f"crecimiento de {kind} menos el de los ingresos de 12 meses"))

    q_g = dict(g)
    gaps = []
    for concept, label in (("accounts_receivable", "cobros pendientes"), ("inventory", "inventario")):
        pts = instants(cf, concept)
        iy = yoy(pts)
        if iy and iy[0][0] in q_g and (latest_rev is None or abs((_d(latest_rev) - _d(iy[0][0])).days) <= 120):
            gaps.append((iy[0][1] - q_g[iy[0][0]], label, iy[0][0]))
    if gaps:
        worst = max(gaps)
        out.append(Signal("working_capital_vs_sales", worst[0], worst[2],
                          f"{worst[1]}: crecimiento interanual menos el de las ventas del trimestre"))
    for name, ser in (("dso_days", s["dso_days"]), ("dio_days", s["dio_days"])):
        if ser:
            prior = _year_before(ser, ser[0][0])
            out.append(Signal(name, ser[0][1], ser[0][0],
                              f"hace un año: {prior:.0f}" if prior is not None else ""))
            if name == "dio_days" and prior is not None:
                out.append(Signal("dio_days_change", ser[0][1] - prior, ser[0][0],
                                  f"variación interanual de días de inventario ({prior:.0f} → {ser[0][1]:.0f} días)"))

    capex_da = _ttm_ratio(quarters(cf, "capex"), quarters(cf, "depreciation_and_amortization"))
    rnd = quarters(cf, "research_and_development")
    rnd_now, rnd_prior = _ttm_ratio(rnd, rev, 0), _ttm_ratio(rnd, rev, 4)
    count, parts = 0, []
    if capex_da is not None:
        skip = business_model in cfg["capex_test_skip_business_models"]
        out.append(Signal("capex_to_da", capex_da, rev[0][0] if rev else None, "capex / amortización, 12 meses"
                          + (f" (no cuenta: modelo {business_model})" if skip else "")))
        if capex_da < 1 and not skip:
            count, parts = count + 1, parts + ["capex por debajo de la amortización"]
    if rnd_now is not None and rnd_prior is not None:
        out.append(Signal("rnd_to_sales_change", rnd_now - rnd_prior, rnd[0][0], f"I+D sobre ventas: {rnd_prior:.1%} → {rnd_now:.1%}"))
        if rnd_now - rnd_prior < -0.005:
            count, parts = count + 1, parts + ["I+D sobre ventas en caída"]
    if capex_da is not None or rnd_now is not None:
        out.append(Signal("underinvestment_count", float(count), rev[0][0] if rev else None, "; ".join(parts) or "sin indicios"))
    fm = s["fcf_after_sbc_margin_ttm"]
    if fm:
        out.append(Signal("fcf_after_sbc_margin_ttm", fm[0][1], fm[0][0], "(FCF − remuneración en acciones) / ingresos, 12 meses"))

    # Pricing power: current gross margin & 5-year annual stability
    gm_now = _ttm_ratio(gp, rev, 0)
    if gm_now is not None:
        gm_ann = []
        for fy in sorted(cf.annual.get("revenue", {}))[-5:]:
            r_f = cf.annual["revenue"].get(fy)
            gp_f = cf.annual.get("gross_profit", {}).get(fy)
            if gp_f is None and fy in cf.annual.get("cost_of_revenue", {}) and r_f:
                g_v = r_f.val - cf.annual["cost_of_revenue"][fy].val
            else:
                g_v = gp_f.val if gp_f else None
            if r_f and r_f.val > 0 and g_v is not None:
                gm_ann.append(g_v / r_f.val)
        extra_gm = (f"; mediana {len(gm_ann)} años {statistics.median(gm_ann):.1%}, mínimo {min(gm_ann):.1%}"
                    if len(gm_ann) >= 3 else "")
        out.append(Signal("gross_margin_ttm", gm_now, rev[0][0] if rev else None,
                          f"margen bruto de 12 meses ({gm_now:.1%}){extra_gm}"))
        if len(gm_ann) >= 3:
            sd = statistics.stdev(gm_ann)
            out.append(Signal("gross_margin_stability_5y", sd, rev[0][0] if rev else None,
                              f"desviación típica anual del margen bruto en {len(gm_ann)} años "
                              f"(rango {min(gm_ann):.1%}–{max(gm_ann):.1%}, mediana {statistics.median(gm_ann):.1%})"))

    # Round 7 E3: maintenance FCF margin (capex capped at D&A) + expansion reinvestment metrics
    # Every flow is taken over the same twelve months as revenue: a series that stopped earlier is absent.
    rev_t = ttm(rev, 0)
    rev_end = rev_t[0] if rev_t else None
    ocf_t = ttm_at(quarters(cf, "operating_cash_flow"), rev_end)
    capex_t = ttm_at(quarters(cf, "capex"), rev_end)
    da_t = ttm_at(quarters(cf, "depreciation_and_amortization"), rev_end)
    sbc_t = ttm_at(quarters(cf, "stock_based_compensation"), rev_end)
    rnd_t = ttm_at(quarters(cf, "research_and_development"), rev_end)
    sbc_all = quarters(cf, "stock_based_compensation")
    sbc_note = ""
    if sbc_t is None and sbc_all:
        sbc_note = f"; remuneración en acciones no publicada para estos 12 meses (último dato {sbc_all[0][0]}), no se resta"
    maint_fcf_now: Optional[float] = None
    maint_m_now: Optional[float] = None
    if ocf_t and capex_t and rev_t and rev_t[1] > 0:
        maint_capex = min(capex_t[1], da_t[1]) if da_t else capex_t[1]
        sbc_v = sbc_t[1] if sbc_t else 0.0
        maint_fcf_now = ocf_t[1] - maint_capex - sbc_v
        maint_m_now = maint_fcf_now / rev_t[1]
        da_note = f", amortización {da_t[1] / 1e6:,.0f} M$" if da_t else ", sin amortización separada"
        out.append(Signal("maintenance_fcf_margin_ttm", maint_m_now, rev_t[0],
                          f"(flujo operativo − capex limitado a la amortización − SBC) / ingresos, 12 meses "
                          f"(capex {capex_t[1] / 1e6:,.0f} M${da_note}{sbc_note})"))
        if da_t:
            growth_cap = max(0.0, capex_t[1] - da_t[1])
            out.append(Signal("growth_capex_to_revenue", growth_cap / rev_t[1], rev_t[0],
                              f"capex de expansión sobre amortización ({growth_cap / 1e6:,.0f} M$) / ingresos ({rev_t[1] / 1e6:,.0f} M$)"))
    if ocf_t and ocf_t[1] > 0 and (capex_t or rnd_t):
        cap_v = capex_t[1] if capex_t else 0.0
        rnd_v = rnd_t[1] if rnd_t else 0.0
        out.append(Signal("reinvestment_to_ocf", (cap_v + rnd_v) / ocf_t[1], ocf_t[0],
                          f"(capex {cap_v / 1e6:,.0f} M$ + I+D {rnd_v / 1e6:,.0f} M$) sobre flujo operativo ({ocf_t[1] / 1e6:,.0f} M$)"))

    # Round 7 A2 / B1: deseasonalized current revenue run-rate
    rr = deseasonalized_run_rate(cf)
    if rr is not None:
        rr_rev, rr_g, rr_detail, rr_as_of = rr
        out.append(Signal("revenue_run_rate", rr_rev, rr_as_of, rr_detail))
        out.append(Signal("revenue_run_rate_growth", rr_g, rr_as_of,
                          f"ritmo anualizado actual ({rr_rev / 1e6:,.0f} M$) frente a los ingresos de 12 meses ({rev_t[1] / 1e6:,.0f} M$)"))

    # Structural cash, ROIC, balance-sheet leverage, goodwill and payout-sustainability signals
    as_of_rev = rev[0][0] if rev else None
    rev_3y = ttm(rev, 12)
    if rev_t and rev_3y and rev_t[1] > 0 and rev_3y[1] > 0:
        out.append(Signal("revenue_cagr_3y", (rev_t[1] / rev_3y[1]) ** (1.0 / 3.0) - 1.0, as_of_rev,
                          "crecimiento anual compuesto de ingresos (3 años)"))

    ocf_q, capex_q, da_q, sbc_q = (quarters(cf, "operating_cash_flow"), quarters(cf, "capex"),
                                   quarters(cf, "depreciation_and_amortization"), quarters(cf, "stock_based_compensation"))
    fcf_now_val = (ocf_t[1] - capex_t[1]) if (ocf_t and capex_t) else None
    sbc_now_val = sbc_t[1] if sbc_t else 0.0
    if fm:
        past_fm = []
        for k in (1, 2, 3):
            rk = ttm(rev, 4 * k)
            end_k = rk[0] if rk else None
            ok, ck, sk = ttm_at(ocf_q, end_k), ttm_at(capex_q, end_k), ttm_at(sbc_q, end_k)
            if rk and rk[1] > 0 and ok and ck:
                past_fm.append((ok[1] - ck[1] - (sk[1] if sk else 0.0)) / rk[1])
        if past_fm:
            out.append(Signal("fcf_margin_vs_3y", fm[0][1] - _mean(past_fm), fm[0][0],
                              f"margen FCF − SBC de 12 meses ({fm[0][1]:.1%}) menos su media de los {len(past_fm)} años anteriores ({_mean(past_fm):.1%})"))
    if maint_m_now is not None:
        past_mm = []
        for k in (1, 2, 3):
            rk = ttm(rev, 4 * k)
            end_k = rk[0] if rk else None
            ok, ck, dk, sk = (ttm_at(ocf_q, end_k), ttm_at(capex_q, end_k), ttm_at(da_q, end_k), ttm_at(sbc_q, end_k))
            if rk and rk[1] > 0 and ok and ck:
                mc_k = min(ck[1], dk[1]) if dk else ck[1]
                past_mm.append((ok[1] - mc_k - (sk[1] if sk else 0.0)) / rk[1])
        if past_mm:
            pm = _mean(past_mm)
            diff_m = maint_m_now - pm
            rel_s = f" ({diff_m / pm:+.0%} relativo)" if pm > 0 else ""
            out.append(Signal("maintenance_fcf_margin_vs_3y", diff_m, as_of_rev,
                              f"margen de caja de mantenimiento − SBC ({maint_m_now:.1%}) menos su media de {len(past_mm)} años ({pm:.1%}){rel_s}"))
    if fcf_now_val is not None and sbc_t is not None:
        if fcf_now_val > 0:
            out.append(Signal("sbc_to_fcf_ttm", sbc_now_val / fcf_now_val, as_of_rev,
                              f"remuneración en acciones ({sbc_now_val / 1e6:,.0f} M$) sobre FCF ({fcf_now_val / 1e6:,.0f} M$)"))
        elif sbc_now_val > 0:
            out.append(Signal("sbc_to_fcf_ttm", 1.0, as_of_rev,
                              f"remuneración en acciones ({sbc_now_val / 1e6:,.0f} M$) con FCF negativo o nulo ({fcf_now_val / 1e6:,.0f} M$)"))

    # ROIC (NOPAT / Invested Capital) & 5-year ROIC / operating-margin durability
    def _near_inst(concept: str, target_end: str) -> Optional[float]:
        td = _d(target_end)
        cand = [(abs((_d(e) - td).days), v) for e, v in instants(cf, concept) if abs((_d(e) - td).days) <= 100]
        return min(cand)[1] if cand else None

    oi_q = quarters(cf, "operating_income")
    roics, op_ms, nopat_ic = [], [], {}
    for k in (0, 4, 8, 12, 16):
        rt_k, oi_k = ttm(rev, k), ttm(oi_q, k)
        if rt_k and rt_k[1] > 0 and oi_k:
            op_ms.append(oi_k[1] / rt_k[1])
        if oi_k:
            eq_k = _near_inst("stockholders_equity", oi_k[0])
            cash_k = _near_inst("cash_and_equivalents", oi_k[0]) or 0.0
            debt_k = (_near_inst("debt_current", oi_k[0]) or 0.0) + (_near_inst("long_term_debt_noncurrent", oi_k[0]) or 0.0)
            if eq_k is not None:
                ic_k = eq_k + debt_k - cash_k
                if ic_k > 0:
                    nopat_k = oi_k[1] * (1 - float(load()["valuation"]["fallback_tax_rate"]))
                    roics.append((k, nopat_k / ic_k))
                    nopat_ic[k] = (nopat_k, ic_k)
    if roics and roics[0][0] == 0:
        out.append(Signal("roic_ttm", roics[0][1], as_of_rev,
                          f"ROIC estimado de 12 meses (NOPAT al {load()['valuation']['fallback_tax_rate']:.0%} fiscal / capital invertido)"))
    if 0 in nopat_ic and 12 in nopat_ic:
        dnopat = nopat_ic[0][0] - nopat_ic[12][0]
        dic = nopat_ic[0][1] - nopat_ic[12][1]
        if dic > 0.05 * nopat_ic[12][1]:
            roiic = max(-1.0, min(2.0, dnopat / dic))
            out.append(Signal("roiic_3y", roiic, as_of_rev,
                              f"retorno del capital nuevo en 3 años: ΔNOPAT ({dnopat / 1e6:+,.0f} M$) / Δcapital invertido ({dic / 1e6:+,.0f} M$)"))
    if len(roics) >= 3:
        r_vals = [v for _, v in roics]
        out.append(Signal("roic_5y_min", min(r_vals), as_of_rev,
                          f"ROIC mínimo en {len(r_vals)} años (mediana {statistics.median(r_vals):.1%})"))
    if len(op_ms) >= 3:
        out.append(Signal("operating_margin_5y_min", min(op_ms), as_of_rev,
                          f"margen operativo mínimo en {len(op_ms)} años (mediana {statistics.median(op_ms):.1%})"))
        out.append(Signal("operating_margin_5y_std", statistics.stdev(op_ms), as_of_rev,
                          f"desviación típica anual del margen operativo en {len(op_ms)} años"))

    # Balance-sheet leverage & interest coverage
    cash_ins, st_ins, lt_ins = instants(cf, "cash_and_equivalents"), instants(cf, "debt_current"), instants(cf, "long_term_debt_noncurrent")
    if cash_ins or st_ins or lt_ins:
        cash0 = cash_ins[0][1] if cash_ins else 0.0
        debt0 = (st_ins[0][1] if st_ins else 0.0) + (lt_ins[0][1] if lt_ins else 0.0)
        nd0 = debt0 - cash0
        nd_as_of = (cash_ins or lt_ins or st_ins)[0][0]
        if fcf_now_val is not None:
            if fcf_now_val > 0:
                out.append(Signal("net_debt_to_fcf", nd0 / fcf_now_val, nd_as_of,
                                  f"deuda neta ({nd0 / 1e6:,.0f} M$: deuda financiera sin arrendamientos − caja, sin inversiones a corto) "
                                  f"/ FCF de 12 meses ({fcf_now_val / 1e6:,.0f} M$)"))
            elif nd0 > 0:
                out.append(Signal("net_debt_to_fcf", 99.0, nd_as_of,
                                  f"deuda neta positiva ({nd0 / 1e6:,.0f} M$) con FCF negativo o nulo ({fcf_now_val / 1e6:,.0f} M$)"))
            else:
                out.append(Signal("net_debt_to_fcf", -1.0, nd_as_of,
                                  f"caja neta ({-nd0 / 1e6:,.0f} M$)"))
        maint_cash_base = maint_fcf_now if maint_fcf_now is not None else fcf_now_val
        if maint_cash_base is not None:
            if maint_cash_base > 0:
                out.append(Signal("net_debt_to_maintenance_fcf", nd0 / maint_cash_base, nd_as_of,
                                  f"deuda neta ({nd0 / 1e6:,.0f} M$) / caja de mantenimiento − SBC ({maint_cash_base / 1e6:,.0f} M$)"))
            elif nd0 > 0:
                out.append(Signal("net_debt_to_maintenance_fcf", 99.0, nd_as_of,
                                  f"deuda neta positiva ({nd0 / 1e6:,.0f} M$) con caja de mantenimiento negativa o nula ({maint_cash_base / 1e6:,.0f} M$)"))
            else:
                out.append(Signal("net_debt_to_maintenance_fcf", -1.0, nd_as_of,
                                  f"caja neta ({-nd0 / 1e6:,.0f} M$)"))
        # Debt-funded shareholder payout (dividends + buybacks vs FCF over 3y when carrying net debt, or uncovered dividend)
        div_q, bb_q = quarters(cf, "dividends_paid"), quarters(cf, "share_repurchases")
        div0_t = ttm_at(div_q, ocf_t[0] if ocf_t else None)
        div0 = abs(div0_t[1]) if div0_t else 0.0
        div_fcf = (div0 / fcf_now_val) if (div0 > 0 and fcf_now_val and fcf_now_val > 0) else (
            9.9 if (div0 > 0 and fcf_now_val is not None and fcf_now_val <= 0) else 0.0
        )
        tot_pay, tot_fcf = 0.0, 0.0
        for k in (0, 4, 8):
            ok = ttm(ocf_q, k)
            end_k = ok[0] if ok else None
            ck, dk, bk = ttm_at(capex_q, end_k), ttm_at(div_q, end_k), ttm_at(bb_q, end_k)
            if ok and ck:
                tot_fcf += (ok[1] - ck[1])
                tot_pay += (abs(dk[1]) if dk else 0.0) + (abs(bk[1]) if bk else 0.0)
        pay_fcf = (tot_pay / tot_fcf) if tot_fcf > 0 else (9.9 if tot_pay > 0 else 0.0)
        debt_payout = max(div_fcf, pay_fcf if nd0 > 0 else 0.0)
        if fcf_now_val is not None:
            out.append(Signal("debt_funded_payout_ratio", debt_payout, as_of_rev,
                              f"dividendo/FCF {div_fcf:.0%}; devolución total 3 años (div+recompras)/FCF {pay_fcf:.0%}"
                              + (" con caja neta" if nd0 <= 0 else f" con deuda neta ({nd0 / 1e6:,.0f} M$)")))

    oi0_t = ttm(oi_q, 0)
    ie0_t = ttm_at(quarters(cf, "interest_expense"), oi0_t[0] if oi0_t else None)
    if oi0_t and ie0_t and abs(ie0_t[1]) > 0:
        out.append(Signal("interest_coverage", oi0_t[1] / abs(ie0_t[1]), oi0_t[0],
                          f"beneficio operativo ({oi0_t[1] / 1e6:,.0f} M$) / gasto por intereses ({abs(ie0_t[1]) / 1e6:,.0f} M$)"))

    gw_ins, ta_ins = instants(cf, "goodwill"), instants(cf, "total_assets")
    if ta_ins and ta_ins[0][1] > 0:
        gw0 = gw_ins[0][1] if (gw_ins and abs((_d(ta_ins[0][0]) - _d(gw_ins[0][0])).days) <= 120) else 0.0
        out.append(Signal("goodwill_to_assets", gw0 / ta_ins[0][1], ta_ins[0][0],
                          f"fondo de comercio ({gw0 / 1e6:,.0f} M$) sobre activos totales ({ta_ins[0][1] / 1e6:,.0f} M$)"))
    return out


def deseasonalized_run_rate(cf: CompanyFacts) -> Optional[Tuple[float, float, str, str]]:
    """Current annualized revenue run-rate adjusted for seasonality via centered 4-quarter seasonal index.
    Returns (run_rate_usd, run_rate_growth_vs_ttm, detail, as_of) or None."""
    rev = quarters(cf, "revenue")
    rt = ttm(rev, 0)
    if not (rev and rt and rt[1] > 0 and rev[0][1] > 0):
        return None
    end0, q0 = rev[0]
    # Compute centered 4-quarter seasonal ratios for prior occurrences of the same fiscal quarter (indices 4, 8, 12)
    ratios: List[float] = []
    for k in (4, 8, 12):
        if k + 2 < len(rev) and k - 2 >= 0:
            # Verify quarterly spacing roughly matches k/4 years before end0
            if abs((_d(end0) - _d(rev[k][0])).days - 365 * (k // 4)) <= 35:
                cma = (0.125 * rev[k + 2][1] + 0.25 * rev[k + 1][1] + 0.25 * rev[k][1]
                       + 0.25 * rev[k - 1][1] + 0.125 * rev[k - 2][1])
                if cma > 0:
                    ratios.append(rev[k][1] / cma)
    s_idx = statistics.median(ratios) if len(ratios) >= 2 else 1.0
    if abs(s_idx - 1.0) < 0.05:
        rr = q0 * 4.0
        detail = f"último trimestre ({q0 / 1e6:,.0f} M$ a {end0}) × 4 (sin estacionalidad significativa)"
    else:
        rr = (q0 / s_idx) * 4.0
        detail = (f"último trimestre ({q0 / 1e6:,.0f} M$ a {end0}) anualizado y desestacionalizado "
                  f"(índice estacional {s_idx:.2f} de {len(ratios)} años)")
    return rr, rr / rt[1] - 1.0, detail, end0


# ---------------------------------------------------------------------------
# Industry (Fama-French 12 group of the strategy universe)
# ---------------------------------------------------------------------------

def industry_row(t: Dict[str, Any], cf: CompanyFacts) -> Dict[str, Any]:
    """What one company contributes to its industry (module level: runs in worker processes)."""
    rev = quarters(cf, "revenue")
    rt = ttm_series(rev, 6)
    out: Dict[str, Any] = {"revenue_ttm_yoy": None, "revenue_ttm": None, "revenue_ttm_prior": None,
                           "book": None, "book_prior": None, "inventory": None, "inventory_prior": None,
                           "as_of": rt[0][0] if rt else None}
    if len(rt) >= 5:
        prior = _year_before(rt, rt[0][0])
        if prior and prior > 0:
            out.update(revenue_ttm_yoy=rt[0][1] / prior - 1, revenue_ttm=rt[0][1], revenue_ttm_prior=prior)
    for key, pts in (("book", forward_book(cf)[0]), ("inventory", instants(cf, "inventory"))):
        if pts:
            out[key] = pts[0][1]
            out[key + "_prior"] = _year_before(pts, pts[0][0])
    capex, sbc = dict(quarters(cf, "capex")), dict(quarters(cf, "stock_based_compensation"))
    fcf_sbc = [(e, v - capex.get(e, 0.0) - sbc.get(e, 0.0)) for e, v in quarters(cf, "operating_cash_flow") if e in capex]
    for key, num in (("gross_margin", gross_profit_quarters(cf)), ("operating_margin", quarters(cf, "operating_income")),
                     ("fcf_margin", fcf_sbc)):
        out[key] = _ttm_ratio(num, rev, 0)
    return out


def industry_signals(own: Dict[str, Any], peers: List[Dict[str, Any]], industry: str,
                     sample_as_of: Optional[str] = None) -> List[Signal]:
    """The company against the median of its industry. The date of the signal is that of the company's own
    figure; the detail gives the date of the peer sample (the FAST cutoff it was drawn from) and the range
    of the peers' own figures, which are compared as each was last reported at that cutoff."""
    cfg = load()["signals"]
    out: List[Signal] = []
    own_as_of = own.get("as_of")
    ends = sorted(p["as_of"] for p in peers if p.get("as_of"))
    sample = (f" · dato propio a {own_as_of or 'sin fecha'}; muestra de pares al corte {sample_as_of or 'del análisis'}"
              + (f" (cifras de {ends[0]} a {ends[-1]})" if ends else ""))
    growth = [p["revenue_ttm_yoy"] for p in peers if p["revenue_ttm_yoy"] is not None]
    if len(growth) >= cfg["industry_min_companies"] and own.get("revenue_ttm_yoy") is not None:
        med = statistics.median(growth)
        out.append(Signal("revenue_growth_vs_industry", own["revenue_ttm_yoy"] - med, own_as_of,
                          f"frente a la mediana de {industry} ({med:.1%}, {len(growth)} empresas){sample}"))
    for key, label in (("gross_margin", "margen bruto"), ("operating_margin", "margen operativo"),
                       ("fcf_margin", "margen FCF − remuneración en acciones")):
        xs = [p[key] for p in peers if p.get(key) is not None]
        if len(xs) >= cfg["industry_min_companies"] and own.get(key) is not None:
            med = statistics.median(xs)
            out.append(Signal(f"{key}_vs_industry", own[key] - med, own_as_of,
                              f"{label} de 12 meses {own[key]:.1%} frente a la mediana de {industry} ({med:.1%}, {len(xs)} empresas){sample}"))
    for key, label in (("book", "cartera (RPO o ingresos diferidos)"), ("inventory", "inventario")):
        both = [p for p in peers if p[key] and p[key + "_prior"] and p["revenue_ttm"] and p["revenue_ttm_prior"]]
        if len(both) >= cfg["industry_min_companies"]:
            now = sum(p[key] for p in both) / sum(p["revenue_ttm"] for p in both)
            then = sum(p[key + "_prior"] for p in both) / sum(p["revenue_ttm_prior"] for p in both)
            out.append(Signal(f"industry_{key}_to_revenue_change", now - then, None,
                              f"{label} / ingresos de {industry}: {then:.2f} → {now:.2f} ({len(both)} empresas)"))
    return out


# ---------------------------------------------------------------------------
# Documents and events
# ---------------------------------------------------------------------------

_DEPARTURE = re.compile(r"(resign|retire|step(ped|ping)? down|depart|terminat|separat|transition|succeed|appoint)", re.I)
_ROLES = {"CEO": re.compile(r"chief executive officer|\bCEO\b", re.I), "CFO": re.compile(r"chief financial officer|\bCFO\b", re.I)}
_CFO_TO_CEO = re.compile(
    r"(?:chief financial officer|\bCFO\b).{0,160}?"
    r"(?:to\s+serve\s+as|as\s+(?:the\s+)?(?:interim\s+|acting\s+)?|named|appointed|promoted\s+to|succeed(?:ed|ing)?(?:\s+as)?|"
    r"will\s+continue\s+in\s+(?:that|his|her)\s+role\s+while).{0,100}?(?:chief executive officer|\bCEO\b)",
    re.I | re.S,
)


_SENT_SPLIT = re.compile(r"(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bDr)(?<!\b[A-Z])[.;]\s+")


def _sentences(text: str) -> List[str]:
    i = text.find("Item 5.02")
    body = text[i: i + 4000] if i >= 0 else text[:4000]
    return _SENT_SPLIT.split(body)


def succession_event(text: str) -> Optional[Dict[str, Any]]:
    """{roles, kind} of an 8-K 5.02 about the CEO or the CFO: a sentence must name the role and a
    departure or appointment close together. Directors do not count. If the same person moves from
    CFO to CEO (including as interim CEO), it counts as one CEO turnover, not both roles.
    kind: ordenada | brusca | mixta."""
    cfg = load()["signals"]["succession"]
    roles = set()
    for s in _sentences(text):
        cfo_to_ceo = bool(_CFO_TO_CEO.search(s))
        for role, rx in _ROLES.items():
            if role == "CFO" and cfo_to_ceo:
                continue
            for m in rx.finditer(s):
                if any(abs(d.start() - m.start()) <= cfg["role_window_chars"] for d in _DEPARTURE.finditer(s)):
                    roles.add(role)
    if not roles:
        return None
    body = " ".join(_sentences(text))
    orderly = bool(re.search(cfg["orderly_pattern"], body, re.I))
    abrupt = bool(re.search(cfg["abrupt_pattern"], body, re.I))
    kind = "mixed" if orderly == abrupt else "orderly" if orderly else "abrupt"
    return {"roles": sorted(roles), "kind": kind}


def leadership_auditor(events: List[Dict[str, Any]]) -> Signal:
    """Points of the last year (config signals.succession): each succession of the CEO or the CFO
    (the 8-Ks about the same role within group_days are one succession, with its worst kind) and each
    change of auditor (8-K 4.01); one more if both the CEO and the CFO changed. Other 5.02 do not count."""
    cfg = load()["signals"]["succession"]
    pts, rank = cfg["points"], {"orderly": 0, "mixed": 1, "abrupt": 2}
    auditor = [e for e in events if "4.01" in e["items"]]
    found = []
    for e in sorted((e for e in events if "5.02" in e["items"]), key=lambda e: e["filed_at"]):
        ev = succession_event(e["text"])
        if ev:
            found.append(dict(ev, filed_at=e["filed_at"]))
    groups: List[Dict[str, Any]] = []
    for ev in found:
        g = next((g for g in groups if set(g["roles"]) & set(ev["roles"])
                  and (_d(ev["filed_at"]) - _d(g["dates"][-1])).days <= cfg["group_days"]), None)
        if g:
            g["roles"] = sorted(set(g["roles"]) | set(ev["roles"]))
            g["dates"].append(ev["filed_at"])
            g["kind"] = max(g["kind"], ev["kind"], key=rank.get)
        else:
            groups.append({"roles": ev["roles"], "dates": [ev["filed_at"]], "kind": ev["kind"]})
    value = sum(pts[g["kind"]] for g in groups) + pts["auditor"] * len(auditor)
    both = {r for g in groups for r in g["roles"]} >= {"CEO", "CFO"}
    value += pts["ceo_and_cfo"] if both else 0
    from src.labels import succession_kind_label
    parts = [f"{'/'.join(g['roles'])} {succession_kind_label(g['kind'])} ({', '.join(g['dates'])}): {pts[g['kind']]}" for g in groups]
    parts += [f"cambio de auditor ({e['filed_at']}): {pts['auditor']}" for e in auditor]
    if both:
        parts.append(f"CEO y CFO en el mismo año: +{pts['ceo_and_cfo']}")
    return Signal("leadership_auditor_events", float(value), max((e["filed_at"] for e in events), default=None),
                  "; ".join(parts) or "sin relevos de CEO o CFO ni cambio de auditor")


def text_change(share: Optional[float], name: str, filed: Optional[str], pct: Optional[float] = None,
                n: int = 0) -> List[Signal]:
    """The share of text changed and, for 1A, its percentile among the 10-Ks of the universe filed in
    the year before the cutoff (the checklist colors the percentile)."""
    if share is None:
        return []
    out = [Signal(name, share, filed, "parte del texto nueva o cambiada frente al 10-K anterior")]
    if pct is not None:
        out.append(Signal("risk_factors_change_percentile", pct, filed,
                          f"{share:.1%} del apartado 1A cambiado: más que el {pct:.0%} de {n} 10-K del universo del último año"))
    return out


# ---------------------------------------------------------------------------
# Checklist
# ---------------------------------------------------------------------------

def color(sig: Signal, test: Dict[str, Any], periods: Optional[float] = None,
          level: Optional[float] = None) -> str:
    """Thresholds: red_below/amber_below (<), red_above/amber_above (>) or red_from/amber_from (>=).
    `max_color: amber` caps a test that is a warning, not evidence; `amber_only_below_periods` caps a
    test measured on fewer periods than that (their number is the value of `periods_signal`);
    `min_relative_drop` (with `level_signal`) prevents a modest relative dip on a very high margin from turning red;
    `red_requires` (conditions on other signals, as in the strengths) keeps a red that does not meet them amber
    (e.g. a low return on new capital is only red when the return on all the capital is already low)."""
    v = sig.value
    if "red_below" in test:
        c = "red" if v < test["red_below"] else "amber" if v < test["amber_below"] else "green"
    elif "red_from" in test:
        c = "red" if v >= test["red_from"] else "amber" if v >= test["amber_from"] else "green"
    else:
        c = "red" if v > test["red_above"] else "amber" if v > test["amber_above"] else "green"
    if c == "red" and "min_relative_drop" in test and level is not None and v is not None and v < 0:
        base_lvl = level - v
        if base_lvl > 0:
            rel_drop = abs(v) / base_lvl
            if rel_drop < test["min_relative_drop"]:
                c = "amber" if rel_drop >= test["min_relative_drop"] * 0.5 else "green"
    few = "amber_only_below_periods" in test and (periods is None or periods < test["amber_only_below_periods"])
    if c == "red" and (test.get("max_color") == "amber" or few):
        c = "amber"
    return c


def checklist(signals: List[Signal], profile: Optional[Dict[str, Any]] = None) -> Tuple[List[Tuple[str, Optional[Signal]]], int]:
    """Colors the strategy's danger checklist signals in place; returns [(test, signal or None)] and the number of reds."""
    from src.deep.config import default_profile

    prof = profile or default_profile()
    tests = (prof.get("checklist") or {}).get("tests") or {}
    by = {s.name: s for s in signals}
    vals = {s.name: s.value for s in signals}
    rows, reds = [], 0
    for test, spec in tests.items():
        s = by.get(spec["signal"])
        if s is not None and s.value is not None:
            p = by.get(spec["periods_signal"]) if "periods_signal" in spec else None
            lv = by.get(spec["level_signal"]) if "level_signal" in spec else None
            s.color = color(s, spec, p.value if p else None, lv.value if lv else None)
            if s.color == "red" and "red_requires" in spec and not all(_cond_ok(c, vals) for c in spec["red_requires"]):
                s.color = "amber"
            reds += s.color == "red"
        rows.append((test, s))
    return rows, reds


def risk_level(reds: int, profile: Optional[Dict[str, Any]] = None,
               checklist_rows: Optional[List[Tuple[str, Any]]] = None) -> str:
    """Danger risk level from the profile's checklist.risk_levels.
    Supports simple `max_reds` (uniform checklist) or severity-aware `max_critical_score`
    (where critical_score = 2 * critical_reds + critical_ambers; warning tests never escalate risk)."""
    from src.deep.config import default_profile

    prof = profile or default_profile()
    chk = prof.get("checklist") or {}
    levels = chk.get("risk_levels") or [{"label": "bajo", "max_reds": None}]
    if any("max_critical_score" in lv for lv in levels):
        tests = chk.get("tests") or {}
        crit_r = crit_a = 0
        for name, s in checklist_rows or []:
            if not s:
                continue
            col = s["color"] if isinstance(s, dict) or hasattr(s, "__getitem__") else getattr(s, "color", None)
            sev = (tests.get(name) or {}).get("severity", "critical")
            if sev == "critical":
                if col == "red":
                    crit_r += 1
                elif col == "amber":
                    crit_a += 1
        score = 2 * crit_r + crit_a
        return next(lv["label"] for lv in levels if lv.get("max_critical_score") is None or score <= lv["max_critical_score"])
    return next(lv["label"] for lv in levels if lv["max_reds"] is None or reds <= lv["max_reds"])


def _cond_ok(cond: Dict[str, Any], vals: Dict[str, Optional[float]]) -> bool:
    if "any_of" in cond:
        return any(_cond_ok(sub, vals) for sub in cond["any_of"])
    if "all_of" in cond:
        return all(_cond_ok(sub, vals) for sub in cond["all_of"])
    v = vals.get(cond["signal"])
    if v is None:
        return bool(cond.get("optional", False))
    if "min" in cond and v < cond["min"]:
        return False
    if "max" in cond and v > cond["max"]:
        return False
    return True


def evaluate_strengths(sig_map: Dict[str, Any], profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Evaluates the profile's declarative positive strength checks (`profile['strengths']`)."""
    from src.deep.config import default_profile

    prof = profile or default_profile()
    specs = prof.get("strengths") or []
    if not specs:
        return []
    vals: Dict[str, Optional[float]] = {}
    for name, s in sig_map.items():
        vals[name] = s["value"] if (isinstance(s, dict) or hasattr(s, "__getitem__")) else getattr(s, "value", None)
    out = []
    for sp in specs:
        met = all(_cond_ok(c, vals) for c in (sp.get("conditions") or []))
        from src import i18n
        out.append({"id": sp["id"], "label": i18n.pick(sp, "label"), "met": met, "detail": sp.get("detail", "")})
    return out


# ---------------------------------------------------------------------------
# Derived signals (computed from other signals; the profile asks for them by name)
# ---------------------------------------------------------------------------

def structural_slowdown(signals: List[Signal]) -> Optional[Signal]:
    """2 = structural slowdown, 1 = partial, 0 = none (config/deep.json signals.structural_slowdown).
    Slowing: the last quarter's growth decelerates by `deceleration` or more, or the last twelve months grow less
    than `share_of_3y_growth` of the 3-year rate. Structural when it comes with growth below the industry and a
    forward book (RPO, deferred revenue) that grows less than sales (or no book to tell), or when the growth
    collapses against its own 3 years with the book behind; never structural while the last quarter re-accelerates."""
    from src.deep.config import load as deep_cfg

    p = deep_cfg()["signals"]["structural_slowdown"]
    by = {s.name: s.value for s in signals}
    by_date = {s.name: s.as_of for s in signals if s.as_of}
    acc, ttm, cagr = by.get("revenue_yoy_acceleration"), by.get("revenue_ttm_yoy"), by.get("revenue_cagr_3y")
    vs_ind, book = by.get("revenue_growth_vs_industry"), by.get("forward_book_vs_revenue")
    if ttm is None and acc is None:
        return None
    decel = acc is not None and acc <= p["deceleration"]
    collapse = ttm is not None and cagr is not None and cagr > 0 and ttm < p["share_of_3y_growth"] * cagr
    below = vs_ind is not None and vs_ind < 0
    lagging = book is not None and book < 0
    why = [w for w, ok in (("se frena el último trimestre", decel), ("crece menos de la mitad que en 3 años", collapse),
                           ("crece menos que su industria", below), ("la cartera de pedidos crece menos que las ventas", lagging)) if ok]
    if ((decel or collapse) and below and (lagging or book is None)) or (collapse and lagging):
        v = 2.0
    elif (decel or collapse) and (below or lagging):
        v = 1.0
    else:
        v = 0.0
    if v == 2.0 and acc is not None and acc > 0:
        v, why = 1.0, why + ["pero el último trimestre vuelve a acelerar"]
    src_dates = sorted({
        by_date[k][:10]
        for k in ("revenue_yoy_acceleration", "revenue_ttm_yoy", "revenue_cagr_3y", "revenue_growth_vs_industry", "forward_book_vs_revenue")
        if k in by_date
    })
    as_of = src_dates[-1] if src_dates else None
    span = f" (fuentes {src_dates[0]}..{src_dates[-1]})" if len(src_dates) >= 2 else ""
    return Signal("structural_slowdown", v, as_of, ("; ".join(why) or "sin frenazo") + span)


def expectations_percentile(signals: List[Signal], growth_dist: Optional[Dict[str, Any]]) -> Optional[Signal]:
    """Percentile of the growth the price discounts (reverse DCF; the maintenance-capex variant when there is one)
    among the later growth of comparable companies (base rates of the company's size and growth)."""
    by = {s.name: s for s in signals}
    src = by.get("reverse_dcf_maintenance_growth")
    if src is None or src.value is None:
        src = by.get("reverse_dcf_growth")
    g = src.value if src is not None else None
    if g is None or not growth_dist or not growth_dist.get("values"):
        return None
    vals = growth_dist["values"]
    import bisect
    pct = bisect.bisect_left(vals, g) / len(vals)
    return Signal("expectations_percentile", pct, src.as_of if src else None,
                  f"el precio descuenta un crecimiento de {g:.1%} anual a 5 años, más que el {pct:.0%} de las empresas "
                  f"comparables en la historia ({growth_dist.get('bucket', '')})")


# ---------------------------------------------------------------------------
# Deterministic Layer 1 evaluation (DEEP --no-llm)
# ---------------------------------------------------------------------------

def evaluate_no_llm(
    cf: CompanyFacts,
    raw_us_gaap: Optional[Dict[str, Any]],
    ticker: str,
    cutoff: str,
    profile: Dict[str, Any],
    market: Optional[Dict[str, float]] = None,
    business_model: Optional[str] = None,
    industry_own: Optional[Dict[str, Any]] = None,
    industry_peers: Optional[List[Dict[str, Any]]] = None,
    industry_label: str = "?",
    growth_dist_fn: Optional[Any] = None,
) -> Dict[str, Any]:
    """Evaluate a strategy's deterministic DEEP Layer 1 (danger checklist + strengths) strictly from
    point-in-time XBRL facts and price (no SEC text documents, no network, no LLM)."""
    from dataclasses import replace

    from src.deep import capital, numbers as N, run as deep_run, stated, valuation as V
    from src.deep.config import profile_signals

    wanted = profile_signals(profile)
    pol = deep_run.policy(profile)
    sigs: List[Signal] = company_signals(cf, business_model)
    own = industry_own or industry_row({}, cf)
    sigs += industry_signals(own, industry_peers or [], industry_label)
    if raw_us_gaap is not None:
        sigs += capital.facts_signals(raw_us_gaap, cf, cutoff)
    if market and (wanted & deep_run._VALUE_SIGNALS):
        sigs += capital.value_signals(cf, market, ticker, cutoff, pol.discount_rate)
    sigs += deep_run.catalog_signals(cf, ticker, cutoff, profile)
    if "structural_slowdown" in wanted:
        slow = structural_slowdown(sigs)
        if slow is not None:
            sigs.append(slow)

    by_pre = {s.name: s.value for s in sigs}
    if market and "expectations_percentile" in wanted:
        rev_ttm = ttm(quarters(cf, "revenue"))
        cash_ttm = ttm(N._fcf_sbc(cf))
        if (
            rev_ttm and rev_ttm[1] > 0 and cash_ttm is not None
            and market.get("price") and market.get("shares") and market.get("net_debt") is not None
        ):
            sc_cfg = profile.get("scenarios") or {}
            use_hl = sc_cfg.get("mode", "half_life") == "half_life"
            eff_rr_growth = by_pre.get("revenue_run_rate_growth") if use_hl else None
            share_chg = by_pre.get("share_count_change")
            try:
                b, extra = N.base(
                    cf, float(market["price"]), float(market["shares"]), float(market["net_debt"]),
                    {"items": [], "after_tax": 0.0}, share_chg, stated.tax_rate(cf),
                )
            except (TypeError, ValueError, ZeroDivisionError):
                b, extra = None, []
            if b is not None and b.revenue > 0:
                sigs += extra
                vcfg = load()["valuation"]
                if eff_rr_growth is not None:
                    rev_info = V.reverse_dcf_half_life(
                        b, pol, eff_rr_growth,
                        tuple(vcfg["half_life_bounds"]), tuple(vcfg["reverse_dcf_growth_bounds"]),
                        vcfg["default_half_life"],
                    )
                    if rev_info.get("cagr_5y") is not None:
                        sigs.append(Signal("reverse_dcf_growth", rev_info["cagr_5y"], cutoff, ""))
                else:
                    g = V.reverse_dcf(b, pol, *vcfg["reverse_dcf_growth_bounds"])
                    if g is not None:
                        sigs.append(Signal("reverse_dcf_growth", g, cutoff, ""))
                maint_m = by_pre.get("maintenance_fcf_margin_ttm")
                cap_da = by_pre.get("capex_to_da")
                ecp = vcfg.get("expansion_capex_peak") or {}
                min_cap_da = float(ecp.get("min_capex_to_da", 1.5))
                min_m_gap = float(ecp.get("min_margin_gap_pts", 0.03))
                if cap_da is not None and cap_da > min_cap_da and maint_m is not None and maint_m > b.margin + min_m_gap:
                    rev_mg = V.reverse_dcf(replace(b, margin=maint_m), pol, *vcfg["reverse_dcf_growth_bounds"])
                    if rev_mg is not None:
                        sigs.append(Signal("reverse_dcf_maintenance_growth", rev_mg, cutoff, ""))
                if growth_dist_fn is not None:
                    g_now = by_pre.get("revenue_ttm_yoy")
                    dist = growth_dist_fn(cutoff, g_now, b.revenue)
                    exp = expectations_percentile(sigs, dist)
                    if exp is not None:
                        sigs.append(exp)

    rows, total_reds = checklist(sigs, profile)
    tests = (profile.get("checklist") or {}).get("tests") or {}
    crit_reds: List[str] = []
    crit_ambers: List[str] = []
    warn_reds: List[str] = []
    warn_ambers: List[str] = []
    missing_tests: List[str] = []
    for test_name, sig in rows:
        sev = (tests.get(test_name) or {}).get("severity", "critical")
        if sig is None or sig.value is None or sig.color is None:
            missing_tests.append(test_name)
            continue
        if sev == "critical":
            if sig.color == "red":
                crit_reds.append(test_name)
            elif sig.color == "amber":
                crit_ambers.append(test_name)
        else:
            if sig.color == "red":
                warn_reds.append(test_name)
            elif sig.color == "amber":
                warn_ambers.append(test_name)

    sig_map = {s.name: s for s in sigs}
    st_list = evaluate_strengths(sig_map, profile)
    met_names = [x["id"] for x in st_list if x["met"]]
    return {
        "critical_reds": len(crit_reds),
        "critical_ambers": len(crit_ambers),
        "warning_reds": len(warn_reds),
        "warning_ambers": len(warn_ambers),
        "total_reds": total_reds,
        "critical_red_names": crit_reds,
        "critical_amber_names": crit_ambers,
        "strengths_met": len(met_names),
        "strengths_total": len(st_list),
        "strength_names": met_names,
        "risk_level": risk_level(total_reds, profile, rows),
        "missing_tests": missing_tests,
    }


def entry_veto_hits(
    checklist_rows: List[Tuple[str, Optional[Signal]]],
    profile: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    """Critical entry-veto tests declared in profile['checklist']['entry_veto_any_red'] that are currently red."""
    chk = (profile or {}).get("checklist") or {}
    veto_names = set(chk.get("entry_veto_any_red") or [])
    if not veto_names:
        return []
    from src import i18n
    tests = chk.get("tests") or {}
    return [
        {"test": t, "label": i18n.pick(tests.get(t) or {}, "label", default=t), "detail": sig.detail}
        for t, sig in checklist_rows
        if t in veto_names and sig is not None and sig.color == "red"
    ]


def passes_no_llm(
    result: Dict[str, Any],
    rules: List[Dict[str, int]],
    veto_any_red: Optional[List[str]] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> bool:
    """True when a DEEP --no-llm evaluation satisfies at least one configured (max_critical_reds, min_strengths) rule
    and triggers none of the optional `veto_any_red` (or profile checklist `entry_veto_any_red`) critical test names."""
    effective_veto = list(veto_any_red) if veto_any_red is not None else list(((profile or {}).get("checklist") or {}).get("entry_veto_any_red") or [])
    if effective_veto:
        reds = set(result.get("critical_red_names") or ())
        if reds.intersection(effective_veto):
            return False
    cr = int(result["critical_reds"])
    sm = int(result["strengths_met"])
    return any(cr <= int(r["max_critical_reds"]) and sm >= int(r["min_strengths"]) for r in rules)

