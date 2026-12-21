"""The metrics of the catalog (see src/financials/catalog.py).

Names match the fields the filter rules already use (MetricsTTM), so the strategies did not change.
Conventions: TTM = sum of the last four quarters; LATEST = latest balance sheet; LATEST_FY = latest
fiscal year; capex, repurchases and dividends are positive amounts (cash paid).
"""
from typing import Any, Dict, List, Optional, Tuple

from src.financials.catalog import (
    IMPLAUSIBLE, NON_POSITIVE, NOT_APPLICABLE, NOT_COMPUTABLE, NOT_REPORTED, OK, STALE, Company, Value, first_missing, metric, missing,
)
from src.financials.config import param
from src.financials.facts import days_between, split_factor_after, to_date


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ratio(num: Value, den: Value, positive_den: bool = True, note: str = "") -> Value:
    if not (num.ok and den.ok):
        return first_missing(num, den)
    if den.value == 0 or (positive_den and den.value < 0):
        return missing(NOT_COMPUTABLE, f"denominator {den.value:,.0f}")
    return Value(num.value / den.value, OK, num.as_of, note)


def _growth(cur: Value, prior: Value) -> Value:
    if not (cur.ok and prior.ok):
        return first_missing(cur, prior)
    if prior.value <= 0:
        return missing(NOT_COMPUTABLE, f"{NON_POSITIVE} base")
    return Value(cur.value / prior.value - 1.0, OK, cur.as_of)


def _cagr(cur: Value, prior: Value, years: float) -> Value:
    if not (cur.ok and prior.ok):
        return first_missing(cur, prior)
    if prior.value <= 0 or cur.value <= 0:
        return missing(NOT_COMPUTABLE, f"{NON_POSITIVE} value")
    return Value((cur.value / prior.value) ** (1.0 / years) - 1.0, OK, cur.as_of)


def _abs(v: Value) -> Value:
    return Value(abs(v.value), v.status, v.as_of, v.note) if v.ok else v


def _sub(a: Value, b: Value, note: str = "") -> Value:
    if not (a.ok and b.ok):
        return first_missing(a, b)
    return Value(a.value - b.value, OK, a.as_of, note or a.note)


def _shares_ttm(c: Company, years_back: int = 0) -> Value:
    """Diluted weighted average shares over the TTM (basic if diluted is not reported; else, calculated, net income
    / diluted EPS of the fiscal year, e.g. STZ, which reports its shares by class only)."""
    v = c.ttm("shares_diluted_weighted_avg", years_back=years_back, average=True)
    if v.ok:
        return v
    basic = c.ttm("shares_basic_weighted_avg", years_back=years_back, average=True)
    if basic.ok and v.status in (NOT_REPORTED, STALE):
        return Value(basic.value, OK, basic.as_of, "basic shares (diluted not reported): " + basic.note)
    fys = c.fiscal_years(years_back + 1)
    if len(fys) > years_back:
        end = fys[years_back][2]
        ni, eps = c.annual("net_income", end), c.annual("eps_diluted", end)
        if ni is not None and eps is not None and eps.val and ni.val / eps.val > 0:
            # the EPS is in the share basis of its report: a later split multiplies the shares it implies
            implied = ni.val / eps.val * split_factor_after(c.facts.split_events, eps.filed, c.cutoff)
            cover = c.facts.instants.get("shares_outstanding_point_in_time") or {}
            near = [f.val for d, f in cover.items() if f.val > 0 and abs(days_between(d, end)) <= 200]
            by_class = [x for x in c.facts.cover_classes if x.get("shares") and abs(days_between(x["date"], end)) <= 200]
            if by_class:   # the total or one class (LIFE: undivided cover with class A only; CVNA: EPS of class A)
                near += [sum(x["shares"] for x in by_class)] + [x["shares"] for x in by_class]
            dev = param("calculated_checks")["shares_max_deviation_to_cover"]
            if near and all(abs(implied / s - 1) > dev for s in near):
                return missing(IMPLAUSIBLE, f"calculated shares {implied:,.0f} incoherent: cover shares {max(near):,.0f}", end)
            return Value(implied, OK, end, f"calculated: net income / diluted EPS of FY {end}")
    return v


# ---------------------------------------------------------------------------
# Flows over the last twelve months
# ---------------------------------------------------------------------------

def _simple_ttm(name: str, concept: str, definition: str, positive: bool = False):
    @metric(name, window="TTM", unit="USD", definition=definition)
    def _fn(c: Company, concept=concept, positive=positive) -> Value:
        v = c.ttm(concept)
        return _abs(v) if positive else v


_simple_ttm("revenue_ttm", "revenue", "Ingresos de los últimos cuatro trimestres.")
_simple_ttm("net_income_ttm", "net_income", "Beneficio neto de los últimos cuatro trimestres.")


@metric("depreciation_and_amortization_ttm", window="TTM", unit="USD",
        definition="Amortización y depreciación TTM (total; si no hay total, suma de sus dos partes; una parte sola se marca "
                   "'partial'). Si los trimestres no permiten el TTM (la empresa da el total solo en el 10-K y las partes en "
                   "los 10-Q), la del último ejercicio, con aviso.")
def _da_ttm(c: Company) -> Value:
    v = c.ttm("depreciation_and_amortization")
    if v.ok:
        return v
    fy = c.annual_latest("depreciation_and_amortization")
    f = c.annual("depreciation_and_amortization", fy.as_of) if fy.ok else None
    if f is not None and f.how != "partial":
        return Value(fy.value, OK, fy.as_of, f"latest fiscal year ({fy.note}); TTM: {v.note}")
    return v

_simple_ttm("operating_cash_flow_ttm", "operating_cash_flow", "Flujo de caja operativo TTM.")
_simple_ttm("capex_ttm", "capex", "Inversión en inmovilizado (capex) TTM, en positivo.", positive=True)
_simple_ttm("investing_cash_flow_ttm", "investing_cash_flow", "Flujo de caja de inversión TTM (con signo).")
_simple_ttm("financing_cash_flow_ttm", "financing_cash_flow", "Flujo de caja de financiación TTM (con signo).")
_simple_ttm("share_repurchases_ttm", "share_repurchases", "Recompras de acciones pagadas TTM, en positivo.", positive=True)
_simple_ttm("dividends_paid_ttm", "dividends_paid", "Dividendos pagados TTM, en positivo.", positive=True)
_simple_ttm("share_issuance_proceeds_ttm", "share_issuance_proceeds", "Cobros por emisión de acciones TTM.")
_simple_ttm("stock_based_compensation_ttm", "stock_based_compensation", "Remuneración en acciones TTM.")
_simple_ttm("research_and_development_ttm", "research_and_development", "Gasto en I+D TTM.")
_simple_ttm("income_tax_expense_ttm", "income_tax_expense", "Impuesto sobre beneficios TTM.")
_simple_ttm("pretax_income_ttm", "pretax_income", "Beneficio antes de impuestos TTM.")


def gross_profit_ttm_value(c: Company, years_back: int = 0) -> Value:
    """GrossProfit reported; else revenue minus cost of revenue of the same quarters (D1a)."""
    gp = c.ttm("gross_profit", years_back=years_back)
    if gp.ok:
        return gp
    rev = c.ttm("revenue", years_back=years_back)
    cor = c.ttm("cost_of_revenue", years_back=years_back)
    if rev.ok and cor.ok and rev.as_of == cor.as_of:
        return Value(rev.value - abs(cor.value), OK, rev.as_of, "derived: revenue - cost of revenue")
    return gp if gp.status != NOT_REPORTED else first_missing(rev, cor)


@metric("gross_profit_ttm", window="TTM", unit="USD",
        definition="Beneficio bruto TTM; si no se declara, ingresos menos coste de ventas (D1a).")
def _gross_profit_ttm(c: Company) -> Value:
    return gross_profit_ttm_value(c)


OPINC_INPUTS = ("revenue", "cost_of_revenue", "costs_and_expenses", "operating_expenses", "research_and_development",
                "selling_general_and_administrative", "impairment_charges", "restructuring_charges",
                "acquired_in_process_rnd", "pretax_income", "nonoperating_income", "other_nonoperating_income",
                "interest_income_nonoperating", "equity_method_income", "interest_expense", "net_income", "income_tax_expense")
FROM_LINES = "calculated: revenue - operating cost lines (reconciled with pretax income)"
FROM_PRETAX = "calculated: pretax income - non-operating items + interest expense"


def derive_operating_income(v: Dict[str, Optional[float]]) -> Tuple[Optional[float], str]:
    """(operating income, how) when the line is not reported. First from the lines of the income statement
    (revenue - costs and expenses; revenue - cost of revenue - operating expenses; revenue - cost of revenue -
    R&D - SG&A - impairments - restructuring and special charges - acquired in-process R&D), the one that best
    reconciles with pretax income (operating income + non-operating items, - interest expense when it is a line
    of its own); else backwards from pretax income: pretax - non-operating items + interest expense."""
    rev, pretax = v.get("revenue"), v.get("pretax_income")
    if pretax is None and v.get("net_income") is not None and v.get("income_tax_expense") is not None:
        pretax = v["net_income"] + v["income_tax_expense"]     # CASY tags pretax income in its 10-Q only
    if pretax is None:
        return None, ""
    if v.get("nonoperating_income") is not None:      # the total line of non-operating items
        non_op = v["nonoperating_income"]
    else:                                              # its lines; equity income only if pretax includes it
        non_op = (v.get("other_nonoperating_income") or 0.0) + (v.get("interest_income_nonoperating") or 0.0) + (
            0.0 if v.get("pretax_excludes_equity_income") else (v.get("equity_method_income") or 0.0))
    interest = abs(v.get("interest_expense") or 0.0)
    if rev is not None:
        cor = abs(v["cost_of_revenue"]) if v.get("cost_of_revenue") is not None else None
        candidates = []
        if v.get("costs_and_expenses") is not None:
            candidates.append(rev - v["costs_and_expenses"])
        if cor is not None and v.get("operating_expenses") is not None:
            candidates.append(rev - cor - v["operating_expenses"])
        if cor is not None and (v.get("research_and_development") is not None or v.get("selling_general_and_administrative") is not None):
            base = rev - cor - (v.get("research_and_development") or 0.0) - (v.get("selling_general_and_administrative") or 0.0)
            extras = [v.get(k) for k in ("impairment_charges", "restructuring_charges", "acquired_in_process_rnd")]
            for mask in range(8):   # each extra line in or out: the statement decides through the reconciliation
                candidates.append(base - sum(abs(x or 0.0) for i, x in enumerate(extras) if mask >> i & 1 and x is not None))
        tol = param("derived_operating_income_tolerance") * max(abs(rev), 1.0)
        gaps = [(min(abs(d + non_op - pretax), abs(d + non_op - interest - pretax)), d) for d in candidates]
        fits = [g for g in gaps if g[0] <= tol]
        if fits:
            return min(fits, key=lambda g: g[0])[1], FROM_LINES
    if all(v.get(k) is None for k in ("nonoperating_income", "other_nonoperating_income", "interest_income_nonoperating",
                                      "equity_method_income", "interest_expense")):
        return None, ""
    return pretax - non_op + interest, FROM_PRETAX


def operating_income_ttm_value(c: Company, years_back: int = 0, quarters_back: int = 0) -> Value:
    op = c.ttm("operating_income", years_back=years_back, quarters_back=quarters_back)
    if op.ok:
        return op
    vals = {k: c.ttm(k, years_back=years_back, quarters_back=quarters_back) for k in OPINC_INPUTS}
    as_of = vals["pretax_income"].as_of or vals["net_income"].as_of
    inputs = {k: (v.value if (v.ok and v.as_of == as_of) else None) for k, v in vals.items()}
    inputs["pretax_excludes_equity_income"] = "EquityMethod" in vals["pretax_income"].note
    derived, how = derive_operating_income(inputs)
    if derived is None:
        return op if op.status != NOT_REPORTED else missing(NOT_REPORTED, "operating income not reported nor derivable")
    problem = _incoherent_operating_income(derived, inputs.get("revenue"), inputs.get("cost_of_revenue"))
    if problem:
        return missing(IMPLAUSIBLE, f"calculated operating income {derived:,.0f} incoherent: {problem}", as_of)
    return Value(derived, OK, as_of, how)


def _incoherent_operating_income(oi: float, revenue: Optional[float], cost_of_revenue: Optional[float]) -> str:
    """A calculated operating income can never exceed revenue nor gross profit (config: calculated_checks)."""
    chk = param("calculated_checks")
    if revenue is not None and revenue > 0 and abs(oi) > revenue:
        return f"larger than revenue {revenue:,.0f}"
    if revenue is not None and cost_of_revenue is not None:
        gp = revenue - abs(cost_of_revenue)
        if gp > 0 and oi > gp * chk["operating_income_max_to_gross_profit"]:
            return f"larger than gross profit {gp:,.0f}"
    return ""


@metric("operating_income_ttm", window="TTM", unit="USD",
        definition="Beneficio operativo TTM; si la línea no existe, calculado: ingresos menos las líneas de costes operativos "
                   "(con reestructuración y cargos especiales) si cuadra con el beneficio antes de impuestos; si no, beneficio "
                   "antes de impuestos − resultados no operativos + intereses.")
def _operating_income_ttm(c: Company) -> Value:
    return operating_income_ttm_value(c)


@metric("interest_expense_ttm", window="TTM", unit="USD",
        definition="Gasto por intereses TTM; si no se publica, intereses pagados del flujo de caja (D1d).")
def _interest_expense_ttm(c: Company) -> Value:
    v = c.ttm("interest_expense")
    if v.ok:
        return _abs(v)
    paid = c.ttm("interest_paid")
    if paid.ok:
        return Value(abs(paid.value), OK, paid.as_of, "fallback: interest paid (" + paid.note + ")")
    return v


@metric("ebitda_ttm", window="TTM", unit="USD",
        definition="Beneficio operativo TTM + amortización TTM (sin amortización, el beneficio operativo).")
def _ebitda_ttm(c: Company) -> Value:
    op = c.get("operating_income_ttm")
    da = c.get("depreciation_and_amortization_ttm")
    if not op.ok:
        return op
    return Value(op.value + da.value, OK, op.as_of, da.note) if da.ok else op


def fcf_ttm_value(c: Company, years_back: int = 0) -> Value:
    cfo = c.ttm("operating_cash_flow", years_back=years_back)
    capex = c.ttm("capex", years_back=years_back)
    if not (cfo.ok and capex.ok):
        return first_missing(cfo, capex)
    return Value(cfo.value - abs(capex.value), OK, cfo.as_of)


@metric("fcf_ttm", window="TTM", unit="USD", definition="Flujo de caja libre TTM: flujo operativo − capex.")
def _fcf_ttm(c: Company) -> Value:
    return fcf_ttm_value(c)


# ---------------------------------------------------------------------------
# Growth and per share
# ---------------------------------------------------------------------------

@metric("revenue_ttm_prior", window="1Y", unit="USD", definition="Ingresos TTM de hace un año.")
def _revenue_ttm_prior(c: Company) -> Value:
    return c.ttm("revenue", years_back=1)


@metric("revenue_growth_ttm_yoy", window="1Y", unit="RATIO", definition="Crecimiento de los ingresos TTM frente a los de hace un año.")
def _revenue_growth(c: Company) -> Value:
    v = _growth(c.get("revenue_ttm"), c.get("revenue_ttm_prior"))
    return v if v.ok or v.note.startswith(NON_POSITIVE) else (_ytd_growth(c, "revenue") or v)


def _ytd_growth(c: Company, concept: str) -> Optional[Value]:
    """Growth of the latest year-to-date (or fiscal year) against the same period a year before, when the twelve
    months a year ago cannot be formed (first reports after an IPO, a spin-off or a change of fiscal year): the
    report itself carries the comparative period. Marked."""
    periods = (c.facts.periods.get(concept) or []) + (c.facts.quarters.get(concept) or [])
    current = [p for p in periods if c.facts.is_current(p.end)]
    for p in sorted(current, key=lambda p: (p.end, p.days), reverse=True):
        prior = next((x for x in periods if abs(x.days - p.days) <= 7 and abs(days_between(x.end, p.end) - 365) <= 20), None)
        if prior is not None and prior.val > 0:
            return Value(p.val / prior.val - 1.0, OK, p.end,
                         f"calculated: {p.days} days to {p.end} vs the same period a year before")
    return None


@metric("revenue_growth_ttm_yoy_previous_quarter_window", window="1Y", unit="RATIO",
        definition="Crecimiento de los ingresos TTM terminados un trimestre antes, frente al año anterior.")
def _revenue_growth_prev_window(c: Company) -> Value:
    return _growth(c.ttm("revenue", quarters_back=1), c.ttm("revenue", quarters_back=5))


@metric("revenue_growth_acceleration", window="1Y", unit="RATIO",
        definition="Crecimiento TTM actual menos el crecimiento TTM de hace un año (aceleración).")
def _revenue_acceleration(c: Company) -> Value:
    now = c.get("revenue_growth_ttm_yoy")
    before = _growth(c.ttm("revenue", years_back=1), c.ttm("revenue", years_back=2))
    return _sub(now, before) if (now.ok and before.ok) else first_missing(now, before)


@metric("revenue_cagr_3y", window="3Y", unit="RATIO", definition="Crecimiento anual compuesto de los ingresos TTM en 3 años.")
def _revenue_cagr_3y(c: Company) -> Value:
    return _cagr(c.get("revenue_ttm"), c.ttm("revenue", years_back=3), 3)


@metric("gross_profit_cagr_3y", window="3Y", unit="RATIO", definition="Crecimiento anual compuesto del beneficio bruto TTM en 3 años.")
def _gross_profit_cagr_3y(c: Company) -> Value:
    return _cagr(c.get("gross_profit_ttm"), gross_profit_ttm_value(c, years_back=3), 3)


@metric("diluted_shares_ttm", window="TTM", unit="SHARES", definition="Acciones diluidas medias de los últimos cuatro trimestres (ajustadas por desdoblamientos).")
def _diluted_shares_ttm(c: Company) -> Value:
    return _shares_ttm(c)


@metric("diluted_shares_ttm_prior", window="1Y", unit="SHARES", definition="Acciones diluidas medias TTM de hace un año.")
def _diluted_shares_prior(c: Company) -> Value:
    return _shares_ttm(c, years_back=1)


@metric("diluted_shares_growth_yoy", window="1Y", unit="RATIO", definition="Variación de las acciones diluidas medias TTM en un año.")
def _dilution(c: Company) -> Value:
    return _growth(c.get("diluted_shares_ttm"), c.get("diluted_shares_ttm_prior"))


def _per_share_cagr_3y(c: Company, now: Value, then: Value) -> Value:
    s_now, s_then = c.get("diluted_shares_ttm"), _shares_ttm(c, years_back=3)
    if not (s_now.ok and s_then.ok):
        return first_missing(s_now, s_then)
    ratio = s_now.value / s_then.value if s_then.value else 0
    if ratio >= 2.0 or ratio <= 0.5:
        return missing(NOT_COMPUTABLE, "share series discontinuity (x2 or /2 in 3 years)")
    if not (now.ok and then.ok):
        return first_missing(now, then)
    return _cagr(Value(now.value / s_now.value, OK, now.as_of), Value(then.value / s_then.value, OK), 3)


@metric("revenue_per_share_cagr_3y", window="3Y", unit="RATIO", definition="Crecimiento anual compuesto de los ingresos por acción diluida en 3 años.")
def _rps_cagr(c: Company) -> Value:
    return _per_share_cagr_3y(c, c.get("revenue_ttm"), c.ttm("revenue", years_back=3))


@metric("fcf_share_cagr_3y", window="3Y", unit="RATIO", definition="Crecimiento anual compuesto del flujo de caja libre por acción en 3 años.")
def _fcfps_cagr(c: Company) -> Value:
    return _per_share_cagr_3y(c, c.get("fcf_ttm"), fcf_ttm_value(c, years_back=3))


# ---------------------------------------------------------------------------
# Margins and intensities
# ---------------------------------------------------------------------------

@metric("gross_margin_ttm", window="TTM", unit="RATIO", definition="Beneficio bruto TTM / ingresos TTM.")
def _gm(c: Company) -> Value:
    return _ratio(c.get("gross_profit_ttm"), c.get("revenue_ttm"))


@metric("operating_margin_ttm", window="TTM", unit="RATIO", definition="Beneficio operativo TTM / ingresos TTM.")
def _om(c: Company) -> Value:
    return _ratio(c.get("operating_income_ttm"), c.get("revenue_ttm"))


@metric("operating_margin_change_yoy", window="1Y", unit="RATIO", definition="Margen operativo TTM menos el de hace un año.")
def _om_change(c: Company) -> Value:
    before = _ratio(operating_income_ttm_value(c, years_back=1), c.ttm("revenue", years_back=1))
    return _sub(c.get("operating_margin_ttm"), before)


@metric("fcf_margin", window="TTM", unit="RATIO", definition="Flujo de caja libre TTM / ingresos TTM.")
def _fcf_margin(c: Company) -> Value:
    return _ratio(c.get("fcf_ttm"), c.get("revenue_ttm"))


@metric("rnd_intensity_ttm", window="TTM", unit="RATIO", definition="Gasto en I+D TTM / ingresos TTM.")
def _rnd_int(c: Company) -> Value:
    return _ratio(c.get("research_and_development_ttm"), c.get("revenue_ttm"))


@metric("capex_intensity_ttm", window="TTM", unit="RATIO", definition="Capex TTM / ingresos TTM.")
def _capex_int(c: Company) -> Value:
    return _ratio(c.get("capex_ttm"), c.get("revenue_ttm"))


# ---------------------------------------------------------------------------
# Balance sheet (latest date)
# ---------------------------------------------------------------------------

def _simple_balance(name: str, concept: str, definition: str):
    @metric(name, window="LATEST", unit="USD", definition=definition)
    def _fn(c: Company, concept=concept) -> Value:
        return c.balance(concept)


_simple_balance("cash_and_equivalents", "cash_and_equivalents", "Caja y equivalentes en el último balance.")
_simple_balance("total_assets", "total_assets", "Activos totales en el último balance.")
_simple_balance("total_current_assets", "total_current_assets", "Activo corriente en el último balance.")
_simple_balance("total_current_liabilities", "total_current_liabilities", "Pasivo corriente en el último balance.")
_simple_balance("stockholders_equity", "stockholders_equity", "Patrimonio neto en el último balance.")
_simple_balance("goodwill", "goodwill", "Fondo de comercio en el último balance.")
_simple_balance("intangible_assets", "intangible_assets", "Intangibles sin fondo de comercio en el último balance.")
_simple_balance("loans_and_leases", "loans_and_leases", "Bancos: préstamos a clientes en el último balance.")


@metric("short_term_investments", window="LATEST", unit="USD", definition="Inversiones financieras a corto plazo en el último balance.")
def _sti(c: Company) -> Value:
    v = c.balance("short_term_investments")
    return v


def _cash_and_sti(c: Company) -> Value:
    cash, sti = c.get("cash_and_equivalents"), c.get("short_term_investments")
    if cash.ok:
        return Value(cash.value + (sti.value if sti.ok else 0.0), OK, cash.as_of)
    combined = c.balance("cash_and_short_term_investments")
    return combined if combined.ok else cash


@metric("total_financial_debt", window="LATEST", unit="USD",
        definition="Deuda financiera del último balance, sin dobles conteos, con convertibles, bonos, papel comercial y arrendamientos financieros (D1f). Sin deuda declarada en el último balance: 0.")
def _debt(c: Company) -> Value:
    date = c.balance_date()
    if date is None or not c.facts.is_current(date):
        return missing(STALE if date else NOT_REPORTED, "no current balance sheet", date)
    d = c.debt(date)
    if d.total is None:
        history = any(c.facts.instants.get(k) for k in (
            "debt_total", "debt_current", "short_term_borrowings", "long_term_debt_current",
            "long_term_debt_noncurrent", "long_term_debt", "finance_lease_liability"))
        note = "no debt in the latest balance sheet" + (" (debt reported in older ones)" if history else "")
        return Value(0.0, OK, date, note + "; assumed 0")
    return Value(d.total, OK, date, f"{d.method}: {', '.join(d.tags)}" + ("; " + "; ".join(d.warnings) if d.warnings else ""))


@metric("finance_lease_liability", window="LATEST", unit="USD", definition="Arrendamientos financieros del último balance.")
def _fl(c: Company) -> Value:
    date = c.balance_date()
    d = c.debt(date) if date and c.facts.is_current(date) else None
    if d is None or d.finance_leases is None:
        return missing(NOT_REPORTED, "finance_lease_liability")
    return Value(d.finance_leases, OK, date)


@metric("current_financial_debt", window="LATEST", unit="USD", definition="Deuda financiera corriente (sin arrendamientos) del último balance.")
def _cur_debt(c: Company) -> Value:
    date = c.balance_date()
    d = c.debt(date) if date and c.facts.is_current(date) else None
    if d is None or d.current is None:
        return missing(NOT_REPORTED, "current debt")
    return Value(d.current, OK, date)


@metric("net_debt", window="LATEST", unit="USD", definition="Deuda financiera (con arrendamientos financieros) − caja − inversiones a corto plazo.")
def _net_debt(c: Company) -> Value:
    debt, liquid = c.get("total_financial_debt"), _cash_and_sti(c)
    if not debt.ok:
        return debt
    return Value(debt.value - (liquid.value if liquid.ok else 0.0), OK, debt.as_of, debt.note)


# ---------------------------------------------------------------------------
# Leverage, liquidity, returns
# ---------------------------------------------------------------------------

@metric("net_debt_to_ebitda", window="TTM", unit="RATIO", definition="Deuda neta / EBITDA TTM (0 si la deuda neta es negativa; no se calcula con EBITDA ≤ 0).")
def _nd_ebitda(c: Company) -> Value:
    nd, e = c.get("net_debt"), c.get("ebitda_ttm")
    if not (nd.ok and e.ok):
        return first_missing(nd, e)
    if e.value <= 0:
        return missing(NOT_APPLICABLE, "EBITDA <= 0")
    return Value(0.0 if nd.value <= 0 else nd.value / e.value, OK, nd.as_of)


def burn_quarters(c: Company) -> Dict[str, Any]:
    """Free cash flow of the last four quarters where both operating cash flow and capex exist."""
    cfo = {q.end: q for q in c.quarters("operating_cash_flow")[:4]}
    capex = {q.end: q for q in c.quarters("capex")[:4]}
    fcfs = [cfo[e].val - abs(capex[e].val) for e in cfo if e in capex]
    return {"valid": len(fcfs), "burn": [abs(f) for f in fcfs if f < 0]}


@metric("cash_burning", window="TTM", unit="BOOL",
        definition="Quema caja: FCF TTM negativo (con al menos 3 de los 4 últimos trimestres con flujo operativo y capex).")
def _burning(c: Company) -> Value:
    fcf = c.get("fcf_ttm")
    if burn_quarters(c)["valid"] < 3 or not fcf.ok:
        return missing(NOT_COMPUTABLE, "fewer than 3 quarters with cash flow and capex")
    return Value(fcf.value < 0, OK, fcf.as_of)


@metric("cash_runway_months", window="TTM", unit="MONTHS",
        definition="Meses de caja (caja + inversiones a corto) al ritmo medio de los trimestres con flujo libre negativo; solo si la empresa quema caja.")
def _runway(c: Company) -> Value:
    bq = burn_quarters(c)
    fcf = c.get("fcf_ttm")
    if bq["valid"] < 3 or not fcf.ok:
        return missing(NOT_COMPUTABLE, "fewer than 3 quarters with cash flow and capex")
    if fcf.value >= 0:
        return missing(NOT_APPLICABLE, "does not burn cash")
    avg_burn = sum(bq["burn"]) / len(bq["burn"]) if bq["burn"] else abs(fcf.value) / 4.0
    if avg_burn <= 0:
        return missing(NOT_COMPUTABLE, "zero burn")
    liquid = _cash_and_sti(c)
    return Value((liquid.value if liquid.ok else 0.0) / avg_burn * 3.0, OK, fcf.as_of)


# ---------------------------------------------------------------------------
# Market (price, capitalization, enterprise value)
# ---------------------------------------------------------------------------

def capitalization(c: Company) -> Dict[str, Any]:
    """Market capitalization: point-in-time shares × price (all common classes); if it cannot be
    resolved, diluted weighted average shares of the latest quarter × price (D1c), only if that quarter
    ended at most `fallback_market_cap_max_age_days` before the cutoff and its shares are within
    `fallback_market_cap_max_deviation` of the latest fiscal year's."""
    if "_cap" in c.market:
        return c.market["_cap"]
    cover = cover_capitalization(c)
    if cover and len(c.facts.cover_classes) > 1:
        c.market["_cap"] = cover
        return cover
    from src.screening.multiclass_capitalization import resolve_issuer_capitalization

    def as_dicts(facts, concept):
        return [{"val": f.raw if f.raw is not None else f.val, "shares_adjusted": f.val, "end": f.end,
                 "filed": f.filed, "source_tag": f.tag, "concept": concept} for f in facts]

    pit = as_dicts(c.facts.instants.get("shares_outstanding_point_in_time", {}).values(), "shares_outstanding_point_in_time")
    basic = as_dicts(c.quarters("shares_basic_weighted_avg")[:1], "shares_basic_weighted_avg")
    diluted = as_dicts(c.quarters("shares_diluted_weighted_avg")[:1], "shares_diluted_weighted_avg")
    price = c.market.get("price") or 0.0
    res = resolve_issuer_capitalization(
        canonical_issuer_key=c.facts.cik, canonical_security_key=c.ticker,
        classes_included=c.market.get("classes_included") or [c.ticker],
        class_shares=c.market.get("class_shares"), class_prices=c.market.get("class_prices"),
        unlisted_convertible_classes=c.market.get("unlisted_convertible_classes"),
        point_in_time_share_facts=pit, basic_weighted_avg_share_facts=basic,
        diluted_weighted_avg_share_facts=diluted, primary_price=price,
        primary_price_effective_at=c.market.get("price_effective_at", ""),
        primary_price_source=c.market.get("price_source", "MARKET_DATA"), data_cutoff=c.cutoff,
    )
    res["fallback_note"] = ""
    if not (res["issuer_market_cap"] and res["issuer_market_cap"] > 0) and cover:
        res = cover
    elif not (res["issuer_market_cap"] and res["issuer_market_cap"] > 0) and price > 0:
        q = (c.quarters("shares_diluted_weighted_avg") or [None])[0]
        fys = c.fiscal_years(1)
        annual = c.annual("shares_diluted_weighted_avg", fys[0][2]) if fys else None
        age = days_between(q.end, c.cutoff) if (q and c.cutoff) else None
        if q is None:
            res["fallback_note"] = "fallback not possible: no diluted shares"
        elif age is None or age > param("fallback_market_cap_max_age_days"):
            res["fallback_note"] = f"fallback not possible: diluted shares of {q.end} too old"
        elif annual is None or annual.val <= 0 or abs(q.val / annual.val - 1.0) > param("fallback_market_cap_max_deviation"):
            res["fallback_note"] = f"fallback rejected: quarterly diluted shares {q.val:,.0f} vs annual {annual.val if annual else None}"
        elif not _eps_consistent(c, q):
            res["fallback_note"] = f"fallback rejected: net income / diluted shares of {q.end} does not match the reported diluted EPS"
        else:
            res["issuer_market_cap"] = q.val * price
            res["issuer_total_shares"] = q.val
            res["market_cap_reconciliation_status"] = "FALLBACK_DILUTED_WEIGHTED_AVERAGE"
            res["calculation_source"] = "DILUTED_WEIGHTED_AVERAGE_SHARES_TIMES_PRICE"
            res["fallback_note"] = f"D1c: diluted weighted average shares of {q.end} × price"
    c.market["_cap"] = res
    return res


def _symbol(s: Optional[str]) -> str:
    return (s or "").strip().upper().replace(".", "-").replace("/", "-")


def cover_capitalization(c: Company) -> Optional[Dict[str, Any]]:
    """Market capitalization from the shares of each class on the cover of the latest report (src/fetch/sec_xbrl.py):
    each listed class at its own price, each class without a price of its own (class B, exchangeable units of an
    Up-C) at the price of the company's listed class, assuming one share converts into one. None when the cover is
    older than `fallback_market_cap_max_age_days` or there is no price."""
    cover, price = c.facts.cover_classes, c.market.get("price") or 0.0
    if not cover or price <= 0 or not c.cutoff:
        return None
    as_of = max(x["date"] for x in cover)
    if days_between(as_of, c.cutoff) > param("fallback_market_cap_max_age_days"):
        return None
    prices = {_symbol(k): v for k, v in (c.market.get("class_prices") or {}).items() if v}
    prices[_symbol(c.ticker)] = price
    # a row that is the sum of the others is a total (BLK: "fully diluted shares"), not a class
    cover = [x for x in cover if not (len(cover) > 2 and abs(x["shares"] - (sum(y["shares"] for y in cover) - x["shares"]))
                                      <= 0.01 * x["shares"])]
    listed = sum(x["shares"] for x in cover if prices.get(_symbol(x.get("symbol"))))
    q = (c.quarters("shares_diluted_weighted_avg") or [None])[0]
    if q is not None and q.val > 0 and listed > param("cover_listed_shares_max_to_diluted") * q.val:
        return None   # SKYD: 5,013 M class B shares on the cover against 1,125 M diluted shares: a tagging error
    total, cap, notes, class_caps = 0.0, 0.0, [], {}
    for x in cover:
        name = x["member"].split(":")[-1].removesuffix("Member") or "common"
        own = prices.get(_symbol(x.get("symbol")))
        p = own or price
        if not own:
            notes.append(f"{name} valued at the price of {c.ticker} (1:1 assumed)")
        total += x["shares"]
        cap += x["shares"] * p
        class_caps[name] = x["shares"] * p
    return {"issuer_market_cap": cap, "issuer_total_shares": total, "class_market_caps": class_caps,
            "market_cap_reconciliation_status": "COVER_CLASS_SUM", "calculation_source": "COVER_SHARES_BY_CLASS_TIMES_PRICE",
            "raw_point_in_time_shares_date": as_of,
            "fallback_note": f"cover of {as_of}: {len(cover)} class(es)" + (f"; {'; '.join(notes)}" if notes else "")}


def _eps_consistent(c: Company, shares) -> bool:
    """Net income of the quarter / its diluted shares must match the reported diluted EPS (when both exist):
    catches share counts tagged with the wrong scale."""
    ni = next((q for q in c.quarters("net_income") if q.end == shares.end), None)
    eps = next((q for q in c.quarters("eps_diluted") if q.end == shares.end), None)
    if ni is None or eps is None or not shares.val:
        return True
    implied = ni.val / shares.val   # shares in the basis of the cutoff; the EPS in that of its report
    reported = eps.val / split_factor_after(c.facts.split_events, eps.filed, c.cutoff)
    return abs(implied - reported) <= max(param("fallback_market_cap_max_deviation") * abs(reported), 0.02)


@metric("price", window="MARKET", unit="USD_PER_SHARE", definition="Precio de cierre de la fecha de corte (Yahoo).")
def _price(c: Company) -> Value:
    p = c.market.get("price")
    return Value(float(p), OK, c.market.get("price_effective_at")) if p else missing(NOT_REPORTED, "no price")


@metric("market_cap", window="MARKET", unit="USD",
        definition="Capitalización: acciones vigentes × precio (todas las clases); respaldo con acciones diluidas medias del último trimestre, con control y aviso (D1c).")
def _mcap(c: Company) -> Value:
    res = capitalization(c)
    mc = res["issuer_market_cap"]
    if mc and mc > 0:
        return Value(float(mc), OK, c.market.get("price_effective_at"),
                     res["fallback_note"] or res["calculation_source"])
    return missing(NOT_COMPUTABLE, f"{res['market_cap_reconciliation_status']}; {res['fallback_note']}".strip("; "))


@metric("enterprise_value", window="MARKET", unit="USD", definition="Valor de empresa: capitalización + deuda neta.")
def _ev(c: Company) -> Value:
    mc, nd = c.get("market_cap"), c.get("net_debt")
    if not (mc.ok and nd.ok):
        return first_missing(mc, nd)
    return Value(mc.value + nd.value, OK, mc.as_of)


@metric("adv_20d", window="MARKET", unit="USD", definition="Volumen medio negociado en dólares de las últimas 20 sesiones.")
def _adv(c: Company) -> Value:
    v = c.market.get("adv20d")
    return Value(float(v), OK) if v is not None else missing(NOT_REPORTED, "no volume")


# ---------------------------------------------------------------------------
# Annual: latest fiscal year, F-score type signals, series
# ---------------------------------------------------------------------------

def annual_value(c: Company, concept: str, end: str) -> Optional[float]:
    """Annual value with the data that are derived when not reported (D1a, D1b, D1d)."""
    f = c.annual(concept, end)
    if f is not None:
        return abs(f.val) if concept in ("capex", "share_repurchases", "dividends_paid") else f.val
    if concept == "gross_profit":
        rev, cor = c.annual("revenue", end), c.annual("cost_of_revenue", end)
        return rev.val - abs(cor.val) if (rev and cor) else None
    if concept == "operating_income":
        inputs = {k: (c.annual(k, end).val if c.annual(k, end) else None) for k in OPINC_INPUTS}
        pre = c.annual("pretax_income", end)
        inputs["pretax_excludes_equity_income"] = pre is not None and "EquityMethod" in pre.tag
        oi = derive_operating_income(inputs)[0]
        return None if oi is None or _incoherent_operating_income(oi, inputs["revenue"], inputs["cost_of_revenue"]) else oi
    if concept == "interest_expense":
        paid = c.annual("interest_paid", end)
        return abs(paid.val) if paid else None
    return None


def _fy_pair(c: Company):
    fys = c.fiscal_years(3)
    return fys if len(fys) >= 2 else None


def _latest_fy_metric(name: str, definition: str, unit: str = "RATIO"):
    """A metric of the latest fiscal year: fn(c, fiscal years) -> value or None (not computable)."""
    def register(fn):
        @metric(name, window="LATEST_FY", unit=unit, definition=definition)
        def _wrapped(c: Company) -> Value:
            fys = c.fiscal_years(2)
            if not fys:
                return missing(NOT_REPORTED, "no annual report")
            try:
                v = fn(c, fys)
            except (TypeError, ZeroDivisionError):
                v = None
            return Value(v, OK, fys[0][2]) if v is not None else missing(NOT_COMPUTABLE, f"{name}: inputs missing", fys[0][2])
        return fn
    return register


def _fscore(name: str, definition: str, unit: str = "RATIO"):
    def register(fn):
        @metric(name, window="LATEST_FY", unit=unit, definition=definition)
        def _wrapped(c: Company) -> Value:
            fys = _fy_pair(c)
            if not fys:
                return missing(NOT_COMPUTABLE, "fewer than 2 fiscal years")
            try:
                v = fn(c, fys)
            except (TypeError, ZeroDivisionError):
                v = None
            return Value(v, OK, fys[0][2]) if v is not None else missing(NOT_COMPUTABLE, "inputs missing for the two fiscal years")
        return fn
    return register


def _a(c, concept, i, fys):
    return annual_value(c, concept, fys[i][2]) if i < len(fys) else None


def _roa(c, i, fys):
    ni, assets = _a(c, "net_income", i, fys), _a(c, "total_assets", i + 1, fys)
    return ni / assets if (ni is not None and assets) else None


@_fscore("roa", "Rentabilidad sobre activos: beneficio neto del último ejercicio / activos al inicio del ejercicio.")
def _f_roa(c, fys):
    return _roa(c, 0, fys)


@_fscore("roa_change", "Variación de la rentabilidad sobre activos frente al ejercicio anterior.")
def _f_droa(c, fys):
    return _roa(c, 0, fys) - _roa(c, 1, fys)


@_fscore("cfo_to_assets", "Flujo operativo del último ejercicio / activos al inicio del ejercicio.")
def _f_cfo(c, fys):
    return _a(c, "operating_cash_flow", 0, fys) / _a(c, "total_assets", 1, fys)


@_fscore("accruals_to_assets", "Devengos: (beneficio neto − flujo operativo) / activos al inicio del ejercicio.")
def _f_accr(c, fys):
    return (_a(c, "net_income", 0, fys) - _a(c, "operating_cash_flow", 0, fys)) / _a(c, "total_assets", 1, fys)


def _lev(c, i, fys):
    d = c.annual_debt(fys[i][2])
    assets = _a(c, "total_assets", i, fys)
    return (d.noncurrent or 0.0) / assets if assets else None


@_fscore("leverage_change", "Variación de la deuda financiera no corriente / activos frente al ejercicio anterior.")
def _f_lev(c, fys):
    return _lev(c, 0, fys) - _lev(c, 1, fys)


def _cr(c, i, fys):
    return _a(c, "total_current_assets", i, fys) / _a(c, "total_current_liabilities", i, fys)


@_fscore("current_ratio_change", "Variación del ratio corriente (activo / pasivo corriente) frente al ejercicio anterior.")
def _f_cr(c, fys):
    return _cr(c, 0, fys) - _cr(c, 1, fys)


def _gm_a(c, i, fys):
    return _a(c, "gross_profit", i, fys) / _a(c, "revenue", i, fys)


@_fscore("gross_margin_change", "Variación del margen bruto anual frente al ejercicio anterior.")
def _f_gm(c, fys):
    return _gm_a(c, 0, fys) - _gm_a(c, 1, fys)


def _turn(c, i, fys):
    return _a(c, "revenue", i, fys) / _a(c, "total_assets", i + 1, fys)


@_fscore("asset_turnover_change", "Variación de la rotación (ingresos / activos al inicio) frente al ejercicio anterior.")
def _f_turn(c, fys):
    return _turn(c, 0, fys) - _turn(c, 1, fys)


@_fscore("shares_issued", "Las acciones diluidas medias del último ejercicio superan las del anterior.", unit="BOOL")
def _f_issue(c, fys):
    s0, s1 = _a(c, "shares_diluted_weighted_avg", 0, fys), _a(c, "shares_diluted_weighted_avg", 1, fys)
    return (s0 > s1) if (s0 is not None and s1 is not None) else None


SERIES_CONCEPTS = {
    "revenue": "Ingresos", "cost_of_revenue": "Coste de ventas", "gross_profit": "Beneficio bruto (calculado si no se declara)",
    "operating_income": "Beneficio operativo (calculado si no se declara)", "net_income": "Beneficio neto",
    "pretax_income": "Beneficio antes de impuestos", "income_tax_expense": "Impuesto sobre beneficios",
    "interest_expense": "Gasto por intereses (intereses pagados si no se publica)", "interest_paid": "Intereses pagados",
    "depreciation_and_amortization": "Amortización y depreciación", "stock_based_compensation": "Remuneración en acciones",
    "research_and_development": "Gasto en I+D", "operating_cash_flow": "Flujo operativo", "capex": "Capex (positivo)",
    "investing_cash_flow": "Flujo de inversión", "financing_cash_flow": "Flujo de financiación",
    "share_repurchases": "Recompras (positivo)", "dividends_paid": "Dividendos pagados (positivo)",
    "share_issuance_proceeds": "Emisión de acciones", "shares_diluted_weighted_avg": "Acciones diluidas medias",
    "cash_and_equivalents": "Caja", "short_term_investments": "Inversiones a corto plazo", "total_assets": "Activos totales",
    "total_current_assets": "Activo corriente", "total_current_liabilities": "Pasivo corriente",
    "stockholders_equity": "Patrimonio neto", "goodwill": "Fondo de comercio", "intangible_assets": "Intangibles",
    "acquisitions_net_of_cash": "Adquisiciones de negocios (netas de caja)",
}


def annual_series(c: Company, concept: str, years: Optional[int] = None) -> List[tuple]:
    years = years or param("annual_history_years")
    return [(fy, end, annual_value(c, concept, end)) for fy, _, end in c.fiscal_years(years)]


def _series_metric(concept: str, label: str):
    @metric(f"{concept}_annual", window="ANNUAL_SERIES", unit="SERIES",
            definition=f"{label}: serie de los últimos ejercicios (config: annual_history_years), del más reciente al más antiguo.")
    def _fn(c: Company, concept=concept) -> Value:
        s = annual_series(c, concept)
        if not s:
            return missing(NOT_REPORTED, "no annual report")
        if s[0][2] is None:
            return missing(STALE if any(v is not None for *_, v in s) else NOT_REPORTED, concept, s[0][1])
        return Value(s, OK, s[0][1])


for _concept, _label in SERIES_CONCEPTS.items():
    _series_metric(_concept, _label)


@metric("total_debt_annual", window="ANNUAL_SERIES", unit="SERIES",
        definition="Deuda financiera (con arrendamientos financieros) al cierre de cada ejercicio.")
def _debt_series(c: Company) -> Value:
    s = [(fy, end, c.annual_debt(end).total) for fy, _, end in c.fiscal_years(param("annual_history_years"))]
    if not s:
        return missing(NOT_REPORTED, "no annual report")
    return Value(s, OK, s[0][1])


@metric("fcf_annual", window="ANNUAL_SERIES", unit="SERIES", definition="Flujo de caja libre (flujo operativo − capex) de cada ejercicio.")
def _fcf_series(c: Company) -> Value:
    s = []
    for fy, _, end in c.fiscal_years(param("annual_history_years")):
        cfo, capex = annual_value(c, "operating_cash_flow", end), annual_value(c, "capex", end)
        s.append((fy, end, cfo - capex if (cfo is not None and capex is not None) else None))
    if not s:
        return missing(NOT_REPORTED, "no annual report")
    return Value(s, OK, s[0][1]) if s[0][2] is not None else missing(NOT_COMPUTABLE, "latest fiscal year incomplete", s[0][1])


def _roic_rows(c: Company):
    from src.financials.annual_series import invested_capital_and_nopat
    key = "_roic_rows"
    if key not in c._values:
        c._values[key] = Value(invested_capital_and_nopat(c), OK)
    return c._values[key].value


def _row_series(c: Company, idx: int, label: str) -> Value:
    s = [(fy, end, row[idx]) for fy, end, *row in ((r[0], r[1], r[2], r[3]) for r in _roic_rows(c))]
    if not s:
        return missing(NOT_REPORTED, "no annual report")
    return Value(s, OK, s[0][1]) if s[0][2] is not None else missing(NOT_COMPUTABLE, f"{label} of the latest fiscal year", s[0][1])


@metric("operating_invested_capital_annual", window="ANNUAL_SERIES", unit="SERIES",
        definition="Capital invertido operativo del score por ejercicio: activos − caja excedente − pasivos operativos sin coste (base del ROIC del score; distinto del ROIC del filtro).")
def _oic_series(c: Company) -> Value:
    return _row_series(c, 0, "operating invested capital")


@metric("nopat_annual", window="ANNUAL_SERIES", unit="SERIES",
        definition="NOPAT del score por ejercicio: beneficio operativo × (1 − tipo impositivo del año o mediana de hasta 3 años anteriores).")
def _nopat_series(c: Company) -> Value:
    return _row_series(c, 1, "NOPAT")


def _derived_series(name: str, definition: str):
    """An annual series computed year by year: fn(c, end, previous end or None) -> value or None."""
    def register(fn):
        @metric(name, window="ANNUAL_SERIES", unit="SERIES", definition=definition)
        def _wrapped(c: Company) -> Value:
            fys = c.fiscal_years(param("annual_history_years"))
            if not fys:
                return missing(NOT_REPORTED, "no annual report")
            s = []
            for i, (fy, _, end) in enumerate(fys):
                prev = fys[i + 1][2] if i + 1 < len(fys) else None
                try:
                    v = fn(c, end, prev)
                except (TypeError, ZeroDivisionError):
                    v = None
                s.append((fy, end, v))
            return Value(s, OK, s[0][1]) if s[0][2] is not None else missing(NOT_COMPUTABLE, f"{name}: latest fiscal year", s[0][1])
        return fn
    return register


def _avg(c: Company, concept: str, end: str, prev: Optional[str]) -> Optional[float]:
    now = annual_value(c, concept, end)
    before = annual_value(c, concept, prev) if prev else None
    return (now + before) / 2.0 if (now is not None and before is not None) else None


def _pos_ratio(num, den):
    return num / den if (num is not None and den is not None and den > 0) else None


@_derived_series("operating_margin_annual", "Margen operativo de cada ejercicio: beneficio operativo / ingresos.")
def _om_s(c, end, prev):
    return _pos_ratio(annual_value(c, "operating_income", end), annual_value(c, "revenue", end))


@_derived_series("gross_margin_annual", "Margen bruto de cada ejercicio: beneficio bruto / ingresos.")
def _gm_s(c, end, prev):
    return _pos_ratio(annual_value(c, "gross_profit", end), annual_value(c, "revenue", end))


@_derived_series("roic_annual", "ROIC del score de cada ejercicio: NOPAT / capital invertido operativo medio (del año y del anterior). "
                 "Sin valor si el capital medio es negativo o casi nulo (config: roic.min_invested_capital_to_revenue de los ingresos).")
def _roic_s(c, end, prev):
    rows = {r[1]: r for r in _roic_rows(c)}
    if prev is None or end not in rows or prev not in rows:
        return None
    _, _, oic, nopat = rows[end]
    oic_prev = rows[prev][2]
    if nopat is None or oic is None or oic_prev is None:
        return None
    avg = (oic + oic_prev) / 2.0
    rev = annual_value(c, "revenue", end)
    if avg <= 0 or (rev and abs(avg) / rev < param("roic")["min_invested_capital_to_revenue"]):
        return None
    return nopat / avg


@_derived_series("gross_profit_to_assets_annual", "Rentabilidad bruta (Novy-Marx): beneficio bruto / activos totales medios.")
def _gpa_s(c, end, prev):
    return _pos_ratio(annual_value(c, "gross_profit", end), _avg(c, "total_assets", end, prev))


@_derived_series("cfo_to_assets_annual", "Rentabilidad en caja: flujo operativo / activos totales medios.")
def _cfoa_s(c, end, prev):
    return _pos_ratio(annual_value(c, "operating_cash_flow", end), _avg(c, "total_assets", end, prev))


@_derived_series("fcf_after_sbc_to_ebitda_annual",
                 "Conversión de caja: (flujo operativo − capex − remuneración en acciones) / (beneficio operativo + amortización); "
                 "sin valor si el denominador no es positivo.")
def _conv_s(c, end, prev):
    cfo, capex = annual_value(c, "operating_cash_flow", end), annual_value(c, "capex", end)
    sbc = annual_value(c, "stock_based_compensation", end) or 0.0
    oi, da = annual_value(c, "operating_income", end), annual_value(c, "depreciation_and_amortization", end)
    if cfo is None or capex is None or oi is None:
        return None
    return _pos_ratio(cfo - capex - sbc, oi + (da or 0.0))


@_derived_series("sbc_to_revenue_annual", "Remuneración en acciones / ingresos de cada ejercicio (sin dato de remuneración: 0).")
def _sbc_s(c, end, prev):
    return _pos_ratio(annual_value(c, "stock_based_compensation", end) or 0.0, annual_value(c, "revenue", end))


WC_PARTS = (("deferred_revenue_current", 1), ("deferred_revenue_noncurrent", 1), ("accounts_payable", 1),
            ("accrued_operating_liabilities", 1), ("accounts_receivable", -1), ("inventory", -1),
            ("other_operating_current_assets", -1))


@_derived_series("cfo_before_working_capital_annual",
                 "Flujo operativo sin la variación del circulante operativo (cobros anticipados, proveedores, devengos, "
                 "clientes, existencias y otros activos corrientes) frente al ejercicio anterior.")
def _cfo_wc_s(c, end, prev):
    cfo = annual_value(c, "operating_cash_flow", end)
    if cfo is None or prev is None:
        return None
    inflow = sum(sign * ((annual_value(c, k, end) or 0.0) - (annual_value(c, k, prev) or 0.0)) for k, sign in WC_PARTS)
    return cfo - inflow


@_derived_series("revenue_per_share_annual", "Ingresos por acción diluida media de cada ejercicio.")
def _rps_s(c, end, prev):
    return _pos_ratio(annual_value(c, "revenue", end), annual_value(c, "shares_diluted_weighted_avg", end))


@_derived_series("fcf_per_share_annual", "Flujo de caja libre por acción diluida media de cada ejercicio.")
def _fcfps_s(c, end, prev):
    cfo, capex = annual_value(c, "operating_cash_flow", end), annual_value(c, "capex", end)
    sh = annual_value(c, "shares_diluted_weighted_avg", end)
    if cfo is None or capex is None or not sh or sh <= 0:
        return None
    return (cfo - capex) / sh


@_latest_fy_metric("net_debt_to_operating_income", "Deuda neta / beneficio operativo del último ejercicio (sin deuda declarada en "
                   "toda la serie: deuda neta = − caja). Sin valor si el beneficio operativo no es positivo.")
def _nd_oi(c, fys):
    end = fys[0][2]
    oi = annual_value(c, "operating_income", end)
    nd = c.get("net_debt_annual")
    if oi is None or oi <= 0 or not nd.ok or nd.value[0][2] is None:
        return None
    return nd.value[0][2] / oi


@_latest_fy_metric("interest_coverage", "Beneficio operativo / gasto por intereses del último ejercicio (intereses pagados si no se "
                   "publica el gasto). Sin valor si no hay gasto por intereses.")
def _icov(c, fys):
    end = fys[0][2]
    oi, ie = annual_value(c, "operating_income", end), annual_value(c, "interest_expense", end)
    if oi is None or not ie or ie <= 0:
        return None
    return oi / ie


@_latest_fy_metric("operating_income_latest_fy_positive", "1 si el beneficio operativo del último ejercicio es positivo, 0 si no.")
def _oi_pos(c, fys):
    oi = annual_value(c, "operating_income", fys[0][2])
    return None if oi is None else float(oi > 0)


@metric("net_debt_annual", window="ANNUAL_SERIES", unit="SERIES",
        definition="Deuda neta al cierre de cada ejercicio: deuda con arrendamientos financieros − caja − inversiones a corto plazo.")
def _nd_series(c: Company) -> Value:
    s = []
    for fy, _, end in c.fiscal_years(param("annual_history_years")):
        d = c.annual_debt(end).total
        cash, sti = annual_value(c, "cash_and_equivalents", end), annual_value(c, "short_term_investments", end)
        s.append((fy, end, (d or 0.0) - (cash or 0.0) - (sti or 0.0) if (d is not None or cash is not None) else None))
    if not s:
        return missing(NOT_REPORTED, "no annual report")
    return Value(s, OK, s[0][1])


# ---------------------------------------------------------------------------
# Type of business: life cycle by cash flows (Dickinson, 2011) and capital intensity
# ---------------------------------------------------------------------------

DICKINSON = {
    ("-", "-", "+"): "INTRODUCTION", ("+", "-", "+"): "GROWTH", ("+", "-", "-"): "MATURE",
    ("-", "-", "-"): "SHAKE_OUT", ("+", "+", "+"): "SHAKE_OUT", ("+", "+", "-"): "SHAKE_OUT",
    ("-", "+", "+"): "DECLINE", ("-", "+", "-"): "DECLINE",
}


def _sign(v: float) -> str:
    return "+" if v > 0 else "-"


def life_cycle(cfo: float, cfi: float, cff: float) -> str:
    return DICKINSON[(_sign(cfo), _sign(cfi), _sign(cff))]


@_latest_fy_metric("life_cycle_dickinson", "Etapa del ciclo de vida (Dickinson, 2011) por los signos de los flujos operativo, de inversión "
                   "y de financiación del último ejercicio: INTRODUCTION, GROWTH, MATURE, SHAKE_OUT o DECLINE.", unit="LABEL")
def _lc_literal(c, fys):
    end = fys[0][2]
    flows = [annual_value(c, k, end) for k in ("operating_cash_flow", "investing_cash_flow", "financing_cash_flow")]
    return None if None in flows else life_cycle(*flows)


@metric("life_cycle_adjusted", window="3Y", unit="LABEL",
        definition="Etapa del ciclo de vida con los flujos de los 3 últimos ejercicios sumados y el flujo de inversión sin "
                   "compras ni ventas de activos financieros (capex + adquisiciones). Sin flujo de inversión positivo, "
                   "no distingue el declive.")
def _lc_adjusted(c: Company) -> Value:
    fys = c.fiscal_years(3)
    if len(fys) < 3:
        return missing(NOT_COMPUTABLE, "fewer than 3 fiscal years")
    cfo = cff = cfi = 0.0
    for _, _, end in fys:
        o, f, capex = (annual_value(c, k, end) for k in ("operating_cash_flow", "financing_cash_flow", "capex"))
        if None in (o, f, capex):
            return missing(NOT_COMPUTABLE, f"cash flows of {end} incomplete", fys[0][2])
        cfo, cff = cfo + o, cff + f
        cfi -= capex + abs(annual_value(c, "acquisitions_net_of_cash", end) or 0.0)
    return Value(life_cycle(cfo, cfi, cff), OK, fys[0][2])


@_latest_fy_metric("asset_turnover", "Rotación de activos del último ejercicio: ingresos / activos totales medios.")
def _turnover(c, fys):
    end = fys[0][2]
    prev = fys[1][2] if len(fys) > 1 else None
    return _pos_ratio(annual_value(c, "revenue", end), _avg(c, "total_assets", end, prev))


@_latest_fy_metric("capex_to_revenue", "Capex / ingresos del último ejercicio.")
def _capex_rev(c, fys):
    end = fys[0][2]
    return _pos_ratio(annual_value(c, "capex", end), annual_value(c, "revenue", end))


@metric("piotroski_f_score", window="LATEST_FY", unit="COUNT",
        definition="F-score de Piotroski (0-9): ROA > 0, flujo operativo > 0, ROA mejora, flujo operativo > beneficio neto, "
                   "baja el apalancamiento, sube el ratio corriente, no emite acciones, sube el margen bruto, sube la rotación. "
                   "Una señal sin dato no suma; se calcula si hay al menos 7 de las 9.")
def _fscore_total(c: Company) -> Value:
    tests = [("roa", lambda v: v > 0), ("cfo_to_assets", lambda v: v > 0), ("roa_change", lambda v: v > 0),
             ("accruals_to_assets", lambda v: v < 0), ("leverage_change", lambda v: v <= 0),
             ("current_ratio_change", lambda v: v > 0), ("shares_issued", lambda v: not v),
             ("gross_margin_change", lambda v: v > 0), ("asset_turnover_change", lambda v: v > 0)]
    vals = [(c.get(n), f) for n, f in tests]
    known = [(v, f) for v, f in vals if v.ok]
    if len(known) < 7:
        return missing(NOT_COMPUTABLE, f"only {len(known)} of the 9 signals")
    return Value(float(sum(1 for v, f in known if f(v.value))), OK, known[0][0].as_of, f"{len(known)} signals")


def _ev_yield(c: Company, numerator: str) -> Value:
    num, ev = c.get(numerator), c.get("enterprise_value")
    if not (num.ok and ev.ok):
        return first_missing(num, ev)
    if ev.value <= 0:
        return missing(NOT_COMPUTABLE, "enterprise value <= 0 (net cash above market cap)")
    return Value(num.value / ev.value, OK, ev.as_of)


@metric("fcf_after_sbc_ttm", window="TTM", unit="USD",
        definition="FCF TTM − remuneración en acciones TTM (la remuneración no declarada cuenta como cero).")
def _fcf_after_sbc(c: Company) -> Value:
    fcf, sbc = c.get("fcf_ttm"), c.get("stock_based_compensation_ttm")
    if not fcf.ok:
        return fcf
    return Value(fcf.value - (sbc.value if sbc.ok else 0.0), OK, fcf.as_of, "" if sbc.ok else "no SBC reported: 0")


@metric("fcf_after_sbc_to_ev", window="MARKET", unit="RATIO",
        definition="Rentabilidad de flujo de caja libre después de la remuneración en acciones: (FCF − SBC) TTM / valor de empresa.")
def _fcf_sbc_ev(c: Company) -> Value:
    return _ev_yield(c, "fcf_after_sbc_ttm")


@metric("operating_income_to_ev", window="MARKET", unit="RATIO", definition="Rentabilidad operativa: beneficio operativo TTM / valor de empresa.")
def _oi_ev(c: Company) -> Value:
    return _ev_yield(c, "operating_income_ttm")


@metric("ebitda_to_ev", window="MARKET", unit="RATIO", definition="EBITDA TTM / valor de empresa.")
def _ebitda_ev(c: Company) -> Value:
    return _ev_yield(c, "ebitda_ttm")


@metric("gross_profit_to_ev", window="MARKET", unit="RATIO", definition="Beneficio bruto TTM / valor de empresa.")
def _gp_ev(c: Company) -> Value:
    return _ev_yield(c, "gross_profit_ttm")


@metric("growth_adjusted_sales_to_ev", window="MARKET", unit="RATIO",
        definition="Ventas ajustadas por crecimiento: ingresos TTM × (1 + crecimiento TTM) / valor de empresa.")
def _gas_ev(c: Company) -> Value:
    rev, g, ev = c.get("revenue_ttm"), c.get("revenue_growth_ttm_yoy"), c.get("enterprise_value")
    if not (rev.ok and g.ok and ev.ok):
        return first_missing(rev, g, ev)
    if ev.value <= 0:
        return missing(NOT_COMPUTABLE, "enterprise value <= 0")
    return Value(rev.value * (1.0 + g.value) / ev.value, OK, ev.as_of)


@metric("ev_to_gross_profit", window="MARKET", unit="RATIO", definition="Valor de empresa / beneficio bruto TTM (beneficio bruto positivo).")
def _ev_gp(c: Company) -> Value:
    gp, ev = c.get("gross_profit_ttm"), c.get("enterprise_value")
    if not (gp.ok and ev.ok):
        return first_missing(gp, ev)
    if gp.value <= 0 or ev.value <= 0:
        return missing(NOT_COMPUTABLE, "gross profit or enterprise value <= 0")
    return Value(ev.value / gp.value, OK, ev.as_of)


# ---------------------------------------------------------------------------
# Cash consistency, maintenance cash flow and shareholder returns
# ---------------------------------------------------------------------------

DA_AS_CAPEX = "calculated: D&A used as maintenance capex, capex not available (prudent)"


def maintenance_capex(capex: Optional[float], da: Optional[float]) -> Optional[float]:
    """Capex that keeps the business as it is: min(capex, D&A); D&A alone when capex is not available
    (the prudent choice), capex alone when D&A is not reported."""
    if capex is None:
        return da
    return min(capex, da) if da is not None else capex


def _maintenance_da_ttm(c: Company) -> Optional[float]:
    da = c.get("depreciation_and_amortization_ttm")
    if da.ok:
        return da.value
    fy = c.annual_latest("depreciation_and_amortization")
    return fy.value if fy.ok else None


@metric("fcf_positive_years_share", window="5Y", unit="RATIO",
        definition="Proporción de los últimos 5 ejercicios (mínimo 3 con dato) en los que el flujo de caja libre fue positivo.")
def _fcf_pos_share(c: Company) -> Value:
    fys = c.fiscal_years(5)
    vals = []
    for _, _, end in fys:
        cfo, capex = annual_value(c, "operating_cash_flow", end), annual_value(c, "capex", end)
        if cfo is not None and capex is not None:
            vals.append(cfo - capex)
    if len(vals) < 3:
        return missing(NOT_COMPUTABLE, f"only {len(vals)} fiscal years with FCF (need >= 3)")
    return Value(sum(1 for v in vals if v > 0) / len(vals), OK, fys[0][2], f"{sum(1 for v in vals if v > 0)}/{len(vals)} FYs")


@metric("maintenance_fcf_ttm", window="TTM", unit="USD",
        definition="Caja TTM antes de inversión de crecimiento y tras remuneración en acciones: "
                   "flujo operativo − min(capex, amortización) − remuneración en acciones.")
def _maint_fcf_ttm(c: Company) -> Value:
    cfo, capex = c.get("operating_cash_flow_ttm"), c.get("capex_ttm")
    da = _maintenance_da_ttm(c)
    if not cfo.ok or (not capex.ok and da is None):
        return first_missing(cfo, capex)
    sbc = c.get("stock_based_compensation_ttm")
    sbc_val = sbc.value if sbc.ok else 0.0
    maint_capex = maintenance_capex(capex.value if capex.ok else None, da)
    if not capex.ok:
        note = f"{DA_AS_CAPEX}; capex {capex.status}: {capex.note}"
    else:
        note = "" if da is not None else "no D&A reported: full capex used"
    return Value(cfo.value - maint_capex - sbc_val, OK, cfo.as_of, note)


@metric("normalized_maintenance_fcf_ttm", window="5Y", unit="USD",
        definition="Caja normal prudente antes de inversión de crecimiento: el menor entre la caja de mantenimiento TTM y "
                   "los ingresos TTM multiplicados por la mediana de 5 ejercicios del margen de caja de mantenimiento.")
def _norm_maint_fcf(c: Company) -> Value:
    import statistics

    ttm_v = c.get("maintenance_fcf_ttm")
    if not ttm_v.ok:
        return ttm_v
    rev = c.get("revenue_ttm")
    if not (rev.ok and rev.value > 0):
        return ttm_v
    margins = []
    for _, _, end in c.fiscal_years(5):
        o = annual_value(c, "operating_cash_flow", end)
        cx = annual_value(c, "capex", end)
        da = annual_value(c, "depreciation_and_amortization", end)
        sb = annual_value(c, "stock_based_compensation", end) or 0.0
        rv = annual_value(c, "revenue", end)
        mcx = maintenance_capex(cx, da)
        if o is not None and mcx is not None and rv is not None and rv > 0:
            margins.append((o - mcx - sb) / rv)
    flag = f"; {DA_AS_CAPEX}" if DA_AS_CAPEX in ttm_v.note else ""
    if len(margins) < 3:
        return Value(ttm_v.value, OK, ttm_v.as_of, "fewer than 3 FYs for normalization: TTM used" + flag)
    norm = rev.value * statistics.median(margins)
    if norm < ttm_v.value:
        return Value(norm, OK, ttm_v.as_of, f"capped by 5Y median maintenance margin ({statistics.median(margins):.1%})" + flag)
    return Value(ttm_v.value, OK, ttm_v.as_of, f"TTM below 5Y median maintenance margin ({statistics.median(margins):.1%})" + flag)


@_derived_series("maintenance_fcf_to_ebitda_annual",
                 "Conversión de caja antes de capex de crecimiento: "
                 "(flujo operativo − min(capex, amortización) − remuneración en acciones) / (beneficio operativo + amortización).")
def _maint_conv_s(c, end, prev):
    cfo, capex = annual_value(c, "operating_cash_flow", end), annual_value(c, "capex", end)
    da = annual_value(c, "depreciation_and_amortization", end)
    sbc = annual_value(c, "stock_based_compensation", end) or 0.0
    oi = annual_value(c, "operating_income", end)
    mcx = maintenance_capex(capex, da)
    if cfo is None or mcx is None or oi is None:
        return None
    return _pos_ratio(cfo - mcx - sbc, oi + (da or 0.0))


@metric("dividend_yield_ttm", window="MARKET", unit="RATIO",
        definition="Rentabilidad por dividendo TTM: dividendos pagados TTM / capitalización.")
def _div_yield(c: Company) -> Value:
    div, mc = c.get("dividends_paid_ttm"), c.get("market_cap")
    if not (div.ok and mc.ok):
        return first_missing(div, mc)
    if mc.value <= 0:
        return missing(NOT_COMPUTABLE, "market cap <= 0")
    return Value(div.value / mc.value, OK, div.as_of)


@metric("dividend_coverage_ttm", window="TTM", unit="RATIO",
        definition="Cobertura del dividendo por caja de mantenimiento: caja de mantenimiento TTM / dividendos pagados TTM "
                   "(solo para empresas que pagan dividendo).")
def _div_cov(c: Company) -> Value:
    div = c.get("dividends_paid_ttm")
    if not div.ok or div.value <= 0:
        return missing(NOT_APPLICABLE, "no dividend paid")
    mcf = c.get("maintenance_fcf_ttm")
    if not mcf.ok:
        return mcf
    return Value(mcf.value / div.value, OK, mcf.as_of)


@metric("dividend_cuts_5y", window="5Y", unit="COUNT",
        definition="Número de recortes anuales (> 5 %) del dividendo por acción en los últimos 5 ejercicios "
                   "(ignora la vuelta a la normalidad tras un dividendo extraordinario de un solo año; solo pagadoras).")
def _div_cuts(c: Company) -> Value:
    fys = c.fiscal_years(5)
    dps: List[Optional[float]] = []
    for _, _, end in fys:
        dv = annual_value(c, "dividends_paid", end)
        sh = annual_value(c, "shares_diluted_weighted_avg", end)
        if dv is not None and dv > 0 and sh and sh > 0:
            dps.append(dv / sh)
        elif dv == 0:
            dps.append(0.0)
        else:
            dps.append(None)
    paid = sum(1 for x in dps if x is not None and x > 0)
    if paid < 2:
        return missing(NOT_APPLICABLE, "fewer than 2 fiscal years with dividends paid")
    cuts = 0
    for i in range(len(dps) - 1):
        cur, prev = dps[i], dps[i + 1]
        if prev is not None and prev > 0 and cur is not None and cur < prev * 0.95:
            prev2 = dps[i + 2] if i + 2 < len(dps) else None
            if prev2 is not None and prev2 > 0 and prev > prev2 * 1.5 and cur >= prev2 * 0.95:
                continue  # one-year special dividend reverting to a rising regular dividend
            cuts += 1
    return Value(float(cuts), OK, fys[0][2], f"{paid} FYs with dividends")


@metric("shareholder_yield_ttm", window="MARKET", unit="RATIO",
        definition="Rentabilidad total para el accionista TTM: (dividendos + recompras − emisión de acciones) / capitalización.")
def _sh_yield(c: Company) -> Value:
    mc = c.get("market_cap")
    if not mc.ok or mc.value <= 0:
        return first_missing(mc)
    div, rep, iss = c.get("dividends_paid_ttm"), c.get("share_repurchases_ttm"), c.get("share_issuance_proceeds_ttm")
    if not (div.ok or rep.ok):
        return missing(NOT_REPORTED, "neither dividends nor repurchases reported")
    total = (div.value if div.ok else 0.0) + (rep.value if rep.ok else 0.0) - (iss.value if iss.ok else 0.0)
    return Value(total / mc.value, OK, mc.as_of)


@metric("maintenance_fcf_margin", window="TTM", unit="RATIO",
        definition="Margen de caja de mantenimiento TTM: caja de mantenimiento TTM / ingresos TTM.")
def _maint_fcf_margin(c: Company) -> Value:
    return _ratio(c.get("maintenance_fcf_ttm"), c.get("revenue_ttm"))


@metric("maintenance_fcf_positive_years_share", window="5Y", unit="RATIO",
        definition="Proporción de los últimos 5 ejercicios (mínimo 3 con dato) en los que la caja de mantenimiento "
                   "(flujo operativo − min(capex, amortización) − SBC) fue positiva.")
def _maint_fcf_pos_share(c: Company) -> Value:
    fys = c.fiscal_years(5)
    vals, by_da = [], 0
    for _, _, end in fys:
        cfo = annual_value(c, "operating_cash_flow", end)
        capex = annual_value(c, "capex", end)
        da = annual_value(c, "depreciation_and_amortization", end)
        sbc = annual_value(c, "stock_based_compensation", end) or 0.0
        mcx = maintenance_capex(capex, da)
        if cfo is not None and mcx is not None:
            by_da += capex is None
            vals.append(cfo - mcx - sbc)
    if len(vals) < 3:
        return missing(NOT_COMPUTABLE, f"only {len(vals)} fiscal years with maintenance FCF (need >= 3)")
    pos = sum(1 for v in vals if v > 0)
    note = f"{pos}/{len(vals)} FYs" + (f"; {by_da} FYs: {DA_AS_CAPEX}" if by_da else "")
    return Value(pos / len(vals), OK, fys[0][2], note)


def _rnd_ttm_or_zero(c: Company) -> float:
    rnd = c.get("research_and_development_ttm")
    return max(0.0, rnd.value) if rnd.ok else 0.0


@metric("normalized_maintenance_fcf_rnd_to_ev", window="MARKET", unit="RATIO",
        definition="Caja normal prudente de mantenimiento (tras SBC) más el 50 % del gasto en I+D / valor de empresa.")
def _norm_maint_fcf_rnd_ev(c: Company) -> Value:
    nmf, ev = c.get("normalized_maintenance_fcf_ttm"), c.get("enterprise_value")
    if not (nmf.ok and ev.ok):
        return first_missing(nmf, ev)
    if ev.value <= 0:
        return missing(NOT_COMPUTABLE, "enterprise value <= 0 (net cash above market cap)")
    rnd = _rnd_ttm_or_zero(c)
    return Value((nmf.value + 0.5 * rnd) / ev.value, OK, ev.as_of)


@metric("normalized_operating_income_rnd_to_ev", window="MARKET", unit="RATIO",
        definition="Beneficio operativo normalizado (ingresos TTM × mediana de margen operativo de 5 ejercicios; "
                   "si faltan ejercicios, beneficio operativo TTM) más el 50 % de la I+D / valor de empresa.")
def _norm_oi_rnd_ev(c: Company) -> Value:
    import statistics

    ev, rev = c.get("enterprise_value"), c.get("revenue_ttm")
    if not ev.ok:
        return ev
    if ev.value <= 0:
        return missing(NOT_COMPUTABLE, "enterprise value <= 0 (net cash above market cap)")
    om_s = c.get("operating_margin_annual")
    om_vals = [v for _, _, v in om_s.value[:5] if v is not None] if om_s.ok else []
    if len(om_vals) >= 3 and rev.ok and rev.value > 0:
        oi_norm = rev.value * statistics.median(om_vals)
        note = f"5Y median op margin ({statistics.median(om_vals):.1%})"
    else:
        oi = c.get("operating_income_ttm")
        if not oi.ok:
            return oi
        oi_norm = oi.value
        note = "TTM operating income (<3 FYs)"
    rnd = _rnd_ttm_or_zero(c)
    return Value((oi_norm + 0.5 * rnd) / ev.value, OK, ev.as_of, note)


@metric("economic_fcf_after_sbc_rnd_to_ev", window="MARKET", unit="RATIO",
        definition="Caja económica real TTM (flujo operativo − amortización − SBC + 50 % I+D; sin amortización usa capex) "
                   "/ valor de empresa. Restar siempre la amortización evita premiar a quien infrainvierte.")
def _econ_fcf_sbc_rnd_ev(c: Company) -> Value:
    cfo, ev = c.get("operating_cash_flow_ttm"), c.get("enterprise_value")
    if not (cfo.ok and ev.ok):
        return first_missing(cfo, ev)
    if ev.value <= 0:
        return missing(NOT_COMPUTABLE, "enterprise value <= 0 (net cash above market cap)")
    da = _maintenance_da_ttm(c)
    if da is not None:
        maint_charge = da
        note = ""
    else:
        cap = c.get("capex_ttm")
        if not cap.ok:
            return cap
        maint_charge = cap.value
        note = "no D&A reported: capex used"
    sbc = c.get("stock_based_compensation_ttm")
    sbc_val = sbc.value if sbc.ok else 0.0
    rnd = _rnd_ttm_or_zero(c)
    return Value((cfo.value - maint_charge - sbc_val + 0.5 * rnd) / ev.value, OK, ev.as_of, note)


@metric("debt_funded_payout_excess", window="TTM", unit="RATIO",
        definition="Ratio (dividendos + recompras) / FCF cuando la deuda neta supera 1,5 veces el beneficio operativo "
                   "(3,0 si reparte con FCF ≤ 0); 0,0 si no hay apalancamiento relevante.")
def _debt_funded_payout(c: Company) -> Value:
    nd_oi = c.get("net_debt_to_operating_income")
    if not nd_oi.ok:
        return Value(0.0, OK, c.cutoff, "net_debt_to_operating_income unavailable: not flagged")
    dfp = param("debt_funded_payout")
    if nd_oi.value <= dfp["leverage_above"]:
        return Value(0.0, OK, nd_oi.as_of, f"net_debt/OI {nd_oi.value:.2f}x <= {dfp['leverage_above']:g}x")
    div, rep = c.get("dividends_paid_ttm"), c.get("share_repurchases_ttm")
    payout = (div.value if div.ok else 0.0) + (rep.value if rep.ok else 0.0)
    if payout <= 0:
        return Value(0.0, OK, nd_oi.as_of, "no cash payout")
    fcf = c.get("fcf_ttm")
    if not fcf.ok:
        return fcf
    if fcf.value <= 0:
        return Value(dfp["non_positive_fcf_value"], OK, fcf.as_of,
                     f"payout with non-positive FCF and net_debt/OI > {dfp['leverage_above']:g}x")
    return Value(payout / fcf.value, OK, fcf.as_of, f"payout/FCF with net_debt/OI={nd_oi.value:.2f}x")


@metric("reinvestment_to_da_ttm", window="TTM", unit="RATIO",
        definition="Inversión total en el negocio (capex + I+D) / amortización TTM. Incluye I+D para no penalizar "
                   "a negocios de software o ingeniería que invierten vía cuenta de resultados.")
def _reinvest_to_da(c: Company) -> Value:
    da = _maintenance_da_ttm(c)
    if da is None or da <= 0:
        return missing(NOT_APPLICABLE, "D&A not reported or <= 0")
    cap = c.get("capex_ttm")
    if not cap.ok:
        return cap
    rnd = _rnd_ttm_or_zero(c)
    return Value((cap.value + rnd) / da, OK, cap.as_of)


# ---------------------------------------------------------------------------
# Growth over the annual reports (2 or 3 years): companies with a short history (spin-offs, IPOs, former
# foreign filers) can be measured from their first 10-K, which carries the comparative years
# ---------------------------------------------------------------------------

def _annual_cagr(c: Company, value_of) -> Value:
    """CAGR from the latest fiscal year to the one 3 years before, or 2 if there is no third; consecutive years only."""
    fys = c.fiscal_years(4)
    if len(fys) < 3:
        return missing(NOT_COMPUTABLE, f"only {len(fys)} fiscal years (2 years of growth needed)")
    end = fys[0][2]
    now = value_of(c, end)
    if now is None:
        return missing(NOT_COMPUTABLE, f"latest fiscal year {end} incomplete", end)
    for back in (3, 2):
        if len(fys) <= back or abs(days_between(fys[back][2], end) - 365 * back) > 20:
            continue
        then = value_of(c, fys[back][2])
        if then is None:
            continue
        v = _cagr(Value(now, OK, end), Value(then, OK), back)
        return Value(v.value, OK, end, f"{back} fiscal years ({fys[back][2]} to {end})") if v.ok else v
    return missing(NOT_COMPUTABLE, "no comparable fiscal year 2 or 3 years before", end)


def _cagr_3y_or_annual(c: Company, three_year: str, value_of) -> Value:
    """The 3-year CAGR of the last twelve months; when it cannot be computed (short history), the annual CAGR
    over 2 or 3 fiscal years, marked."""
    v = c.get(three_year)
    if v.ok or v.note.startswith(NON_POSITIVE):
        return v
    a = _annual_cagr(c, value_of)
    if not a.ok:
        return a if a.note.startswith(NON_POSITIVE) else v
    return Value(a.value, OK, a.as_of, f"annual CAGR over {a.note} ({three_year}: {v.status})")


@metric("revenue_cagr_3y_or_annual", window="3Y", unit="RATIO",
        definition="Crecimiento anual compuesto de los ingresos en 3 años (últimos doce meses); si no se puede calcular por "
                   "historia corta, entre el último ejercicio y el de 3 años antes (2 si no hay tercero).")
def _rev_cagr_3y_or_annual(c: Company) -> Value:
    return _cagr_3y_or_annual(c, "revenue_cagr_3y", lambda c, end: annual_value(c, "revenue", end))


@metric("fcf_share_cagr_3y_or_annual", window="3Y", unit="RATIO",
        definition="Crecimiento anual compuesto del flujo de caja libre por acción en 3 años (últimos doce meses); si no se "
                   "puede calcular por historia corta, entre el último ejercicio y el de 3 años antes (2 si no hay tercero).")
def _fcfps_cagr_3y_or_annual(c: Company) -> Value:
    return _cagr_3y_or_annual(c, "fcf_share_cagr_3y", lambda c, end: _fcfps_s(c, end, None))


# ---------------------------------------------------------------------------
# Compounders: ROIC with the loss years, quality of growth, leverage with losses, owner earnings
# (chosen by the historical study config/studies/growth_persistence.json)
# ---------------------------------------------------------------------------

def _with_losses_rows(c: Company):
    """[(fiscal year, end, operating invested capital, NOPAT)] of the score's ROIC, where a year without NOPAT (an
    operating loss, or no tax rate of its own yet) takes operating income × (1 − roic.fallback_tax_rate)."""
    from src.financials.annual_series import invested_capital_and_nopat

    key = "_with_losses_rows"
    if key not in c._values:
        rate = param("roic")["fallback_tax_rate"]
        rows = []
        for fy, end, oic, nopat in invested_capital_and_nopat(c):
            if nopat is None:
                ebit = annual_value(c, "operating_income", end)
                nopat = ebit * (1.0 - rate) if ebit is not None else None
            rows.append((fy, end, oic, nopat))
        c._values[key] = Value(rows, OK)
    return c._values[key].value


def _series_value(s, label: str) -> Value:
    if not s:
        return missing(NOT_REPORTED, "no annual report")
    return Value(s, OK, s[0][1]) if s[0][2] is not None else missing(NOT_COMPUTABLE, f"{label} of the latest fiscal year", s[0][1])


@metric("nopat_with_losses_annual", window="ANNUAL_SERIES", unit="SERIES",
        definition="NOPAT del score por ejercicio; en un ejercicio con pérdida operativa o sin tipo impositivo propio, "
                   "beneficio operativo × (1 − tipo legal de respaldo, roic.fallback_tax_rate).")
def _nopat_wl(c: Company) -> Value:
    return _series_value([(fy, end, n) for fy, end, _, n in _with_losses_rows(c)], "NOPAT")


@metric("roic_with_losses_annual", window="ANNUAL_SERIES", unit="SERIES",
        definition="ROIC del score por ejercicio (mismo capital invertido medio y NOPAT) que también existe en los años de "
                   "pérdidas o sin tipo propio (NOPAT con el tipo legal): permite ver un ROIC que sube desde negativo.")
def _roic_wl(c: Company) -> Value:
    rows = _with_losses_rows(c)
    min_ic = param("roic")["min_invested_capital_to_revenue"]
    out = []
    for i, (fy, end, oic, nopat) in enumerate(rows):
        prev = rows[i + 1] if i + 1 < len(rows) else None
        val = None
        if prev is not None and nopat is not None and oic is not None and prev[2] is not None:
            avg = (oic + prev[2]) / 2.0
            rev = annual_value(c, "revenue", end)
            if avg > 0 and not (rev and abs(avg) / rev < min_ic):
                val = nopat / avg
        out.append((fy, end, val))
    return _series_value(out, "ROIC")


@metric("revenue_per_share_cagr_3y_or_annual", window="3Y", unit="RATIO",
        definition="Crecimiento anual compuesto de los ingresos por acción diluida en 3 años (últimos doce meses); si no se "
                   "puede calcular, entre el último ejercicio y el de 3 años antes (2 si no hay tercero).")
def _rps_cagr_3y_or_annual(c: Company) -> Value:
    return _cagr_3y_or_annual(c, "revenue_per_share_cagr_3y", lambda c, end: _rps_s(c, end, None))


@_latest_fy_metric("acquisitions_to_revenue_3y", "Pagos por adquisiciones (netos de la caja adquirida) de los últimos 3 "
                   "ejercicios / ingresos del último ejercicio; un ejercicio sin el concepto cuenta como cero (solo se declara al comprar).")
def _acq_rev(c, fys):
    rev = annual_value(c, "revenue", fys[0][2])
    if not rev or rev <= 0:
        return None
    return sum(abs(annual_value(c, "acquisitions_net_of_cash", end) or 0.0) for _, _, end in c.fiscal_years(3)) / rev


@_latest_fy_metric("goodwill_share_of_asset_growth_3y", "Parte del aumento de los activos en 3 ejercicios que es fondo de "
                   "comercio (entre −1 y 2); sin valor si los activos crecieron menos del 5 %.")
def _gw_share(c, fys):
    f4 = c.fiscal_years(4)
    if len(f4) < 4:
        return None
    e0, e3 = f4[0][2], f4[3][2]
    a0, a3 = annual_value(c, "total_assets", e0), annual_value(c, "total_assets", e3)
    if a0 is None or a3 is None or a0 - a3 <= 0.05 * a3:
        return None
    g0, g3 = annual_value(c, "goodwill", e0) or 0.0, annual_value(c, "goodwill", e3) or 0.0
    return max(-1.0, min(2.0, (g0 - g3) / (a0 - a3)))


@_latest_fy_metric("net_debt_to_operating_income_or_loss", "Deuda neta / beneficio operativo del último ejercicio; con "
                   "pérdida operativa, net_cash_value si tiene caja neta y net_debt_value (lo peor) si tiene deuda neta.")
def _nd_oi_loss(c, fys):
    oi = annual_value(c, "operating_income", fys[0][2])
    nd = c.get("net_debt_annual")
    if oi is None or not nd.ok or nd.value[0][2] is None:
        return None
    n = nd.value[0][2]
    if oi > 0:
        return n / oi
    p = param("net_debt_to_operating_income_or_loss")
    return p["net_cash_value"] if n <= 0 else p["net_debt_value"]


@metric("owner_earnings_ttm", window="TTM", unit="USD",
        definition="Caja del accionista TTM: caja de mantenimiento tras SBC (flujo operativo − min(capex, amortización) − SBC) "
                   "+ 50 % de la I+D (la I+D no declarada cuenta como cero).")
def _owner_earnings(c: Company) -> Value:
    mf = c.get("maintenance_fcf_ttm")
    if not mf.ok:
        return mf
    rnd = c.get("research_and_development_ttm")
    return Value(mf.value + 0.5 * (rnd.value if rnd.ok else 0.0), OK, mf.as_of)


# ---------------------------------------------------------------------------
# Small & micro cap asymmetry: pre-R&D margins/cash, dilution quality,
# balance-sheet cash cushion and revenue growth volatility
# (chosen by the historical study config/studies/small_cap_asymmetry.json)
# ---------------------------------------------------------------------------

@metric("pre_rnd_operating_margin_ttm", window="TTM", unit="RATIO",
        definition="Margen operativo TTM antes de I+D: (beneficio operativo TTM + 100 % I+D TTM) / ingresos TTM "
                   "(I+D no declarada cuenta como cero). Mide la rentabilidad del negocio base antes de invertir en producto.")
def _pre_rnd_op_margin(c: Company) -> Value:
    oi, rev = c.get("operating_income_ttm"), c.get("revenue_ttm")
    if not (oi.ok and rev.ok):
        return first_missing(oi, rev)
    if rev.value <= 0:
        return missing(NOT_COMPUTABLE, "non-positive revenue")
    rnd = c.get("research_and_development_ttm")
    return Value((oi.value + (rnd.value if rnd.ok else 0.0)) / rev.value, OK, oi.as_of)


@metric("pre_rnd_maintenance_fcf_ttm", window="TTM", unit="USD",
        definition="Caja de mantenimiento tras SBC TTM reconociendo el 100 % de la I+D como inversión de crecimiento "
                   "(I+D no declarada cuenta como cero).")
def _pre_rnd_mf(c: Company) -> Value:
    mf = c.get("maintenance_fcf_ttm")
    if not mf.ok:
        return mf
    rnd = c.get("research_and_development_ttm")
    return Value(mf.value + (rnd.value if rnd.ok else 0.0), OK, mf.as_of)


@metric("pre_rnd_maintenance_fcf_to_ev", window="TTM", unit="RATIO",
        definition="Caja de mantenimiento tras SBC + 100 % I+D TTM / valor de empresa.")
def _pre_rnd_mf_to_ev(c: Company) -> Value:
    return _ratio(c.get("pre_rnd_maintenance_fcf_ttm"), c.get("enterprise_value"))


@metric("sbc_to_gross_profit_ttm", window="TTM", unit="RATIO",
        definition="Remuneración en acciones TTM / beneficio bruto TTM (sin dato de remuneración: 0).")
def _sbc_to_gp(c: Company) -> Value:
    gp = c.get("gross_profit_ttm")
    if not gp.ok:
        return gp
    if gp.value <= 0:
        return missing(NOT_COMPUTABLE, "non-positive gross profit")
    sbc = c.get("stock_based_compensation_ttm")
    return Value((sbc.value if sbc.ok else 0.0) / gp.value, OK, gp.as_of)


@metric("net_cash_to_assets", window="LATEST", unit="RATIO",
        definition="Caja neta (−deuda neta) / activos totales: positivo cuando la caja supera a la deuda financiera.")
def _net_cash_to_assets(c: Company) -> Value:
    nd, ta = c.get("net_debt"), c.get("total_assets")
    if not (nd.ok and ta.ok):
        return first_missing(nd, ta)
    if ta.value <= 0:
        return missing(NOT_COMPUTABLE, "non-positive assets")
    return Value(-nd.value / ta.value, OK, nd.as_of)


@metric("revenue_growth_volatility", window="ANNUAL_SERIES", unit="RATIO",
        definition="Desviación típica del crecimiento anual de los ingresos en los últimos 3–5 ejercicios "
                   "(mismo cálculo que change_std sobre revenue_annual).")
def _rev_growth_volatility(c: Company) -> Value:
    from src.scoring.aggregate import change_std

    rev = c.get("revenue_annual")
    if not rev.ok:
        return rev
    val, note = change_std(rev.value, {}, min_transitions=3)
    if val is None:
        return missing(NOT_COMPUTABLE, note, rev.as_of)
    return Value(val, OK, rev.as_of)


@metric("revenue_growth_spike_ratio", window="TTM", unit="RATIO",
        definition="Cociente entre el crecimiento de ingresos TTM YoY y max(CAGR 3a de ventas por acción, suelo de config): "
                   "detecta picos puntuales de 1 año frente al ritmo sostenido.")
def _rev_growth_spike_ratio(c: Company) -> Value:
    gt = c.get("revenue_growth_ttm_yoy")
    g3 = c.get("revenue_per_share_cagr_3y_or_annual")
    if not (gt.ok and g3.ok):
        return first_missing(gt, g3)
    floor = float(param("revenue_growth_spike_floor"))
    base = max(float(g3.value), floor)
    return Value(float(gt.value) / base, OK, gt.as_of,
                 f"TTM {gt.value:.1%} / max(3Y/sh {g3.value:.1%}, {floor:.0%})")

