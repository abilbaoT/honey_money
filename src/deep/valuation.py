"""Projections, DCF per scenario, reverse DCF, no-growth value and comparison metrics (Python only).

Cash flow = (free cash flow − stock-based compensation), the same yield FAST uses.

Scenario shape (Round 7):
- When `half_life` is provided, `growth` is Year 1 revenue growth and for years t = 1..explicit_years:
      g_t = terminal_growth + (growth - terminal_growth) * 0.5 ** ((t - 1) / half_life)
  Over the fade years (explicit_years + 1 .. explicit_years + fade_years), growth fades linearly
  from g_{explicit_years} to terminal_growth.
- With `recovery` as well (profiles with scenarios.recovery), year 1 is the atypical year (a dip or a peak) and
  from year 2 the growth restarts at `recovery` and fades with the half life:
      g_1 = growth;  g_t = terminal_growth + (recovery - terminal_growth) * 0.5 ** ((t - 2) / half_life), t >= 2
- When `half_life` is None (legacy stored analyses / unit tests), `growth` is constant in years
  1..explicit_years and fades linearly to terminal_growth afterwards.

In both modes, the (FCF − SBC) margin moves linearly from today's to `margin_end` in year 5, and
the terminal value is a growing perpetuity. Equity = enterprise value − net debt.
"""
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class Base:
    revenue: float          # revenue of the last 12 months
    margin: float           # (FCF − SBC) / revenue of the last 12 months
    net_debt: float
    shares: float           # diluted shares
    price: float
    as_of: Optional[str] = None               # end of the last 12 months (dates of the projection years)
    net_margin_gap: Optional[float] = None    # mean/median of 3 years of (net income − cash flow) / revenue
    share_change: float = 0.0                 # yearly change of the shares, historical and capped
    reinvestment_rate: Optional[float] = None  # mean of 3 years of (NOPAT − cash flow) / revenue
    sales_to_capital: Optional[float] = None   # revenue gained in 3 years / what was reinvested in them

    @property
    def market_cap(self) -> float:
        return self.price * self.shares

    @property
    def enterprise_value(self) -> float:
        return self.market_cap + self.net_debt


@dataclass(frozen=True)
class Policy:
    discount_rate: float
    terminal_growth: float
    explicit_years: int = 5
    fade_years: int = 5


def year_end(as_of: Optional[str], t: int) -> Optional[str]:
    if not as_of:
        return None
    d = date.fromisoformat(as_of[:10])
    try:
        return d.replace(year=d.year + t).isoformat()
    except ValueError:                                   # 29 February
        return d.replace(year=d.year + t, day=28).isoformat()


def project(base: Base, growth: float, margin_end: float, p: Policy,
            half_life: Optional[float] = None, recovery: Optional[float] = None,
            margin_terminal: Optional[float] = None) -> List[Dict[str, float]]:
    """Year by year: date, revenue, margin, cash flow and, when the base has the gap, earnings per share.
    When `margin_terminal` is given, the fade years (6..10) linearly transition the (FCF − SBC) margin
    from `margin_end` (year 5) to `margin_terminal` (year 10); otherwise margin stays at `margin_end`."""
    rows, rev = [], base.revenue
    n = p.explicit_years + p.fade_years
    g_explicit_end = growth
    for t in range(1, n + 1):
        if t <= p.explicit_years:
            if half_life is not None and recovery is not None:
                g = growth if t == 1 else p.terminal_growth + (recovery - p.terminal_growth) * (0.5 ** ((t - 2) / half_life))
                g_explicit_end = g
            elif half_life is not None:
                g = p.terminal_growth + (growth - p.terminal_growth) * (0.5 ** ((t - 1) / half_life))
                g_explicit_end = g
            else:
                g = growth
            m = base.margin + (margin_end - base.margin) * t / p.explicit_years
        else:
            k = t - p.explicit_years
            g = g_explicit_end + (p.terminal_growth - g_explicit_end) * k / p.fade_years
            m = margin_end if margin_terminal is None else margin_end + (margin_terminal - margin_end) * k / p.fade_years
        rev *= 1 + g
        row = {"year": t, "period_end": year_end(base.as_of, t), "growth": g, "revenue": rev, "margin": m, "cash_flow": rev * m}
        if base.net_margin_gap is not None:
            shares = base.shares * (1 + base.share_change) ** t
            nm = m + base.net_margin_gap
            row.update(net_margin=nm, net_income=rev * nm, shares=shares, eps=rev * nm / shares)
        rows.append(row)
    return rows


def cagr_5y(rows: List[Dict[str, float]], start_revenue: float, years: int = 5) -> Optional[float]:
    if len(rows) < years or start_revenue <= 0 or rows[years - 1]["revenue"] <= 0:
        return None
    return (rows[years - 1]["revenue"] / start_revenue) ** (1.0 / years) - 1.0


def cagr_years_2_to_5(rows: List[Dict[str, float]], explicit_years: int = 5) -> Optional[float]:
    if len(rows) < explicit_years or explicit_years < 2:
        return None
    r1, r_end = rows[0]["revenue"], rows[explicit_years - 1]["revenue"]
    if r1 <= 0 or r_end <= 0:
        return None
    return (r_end / r1) ** (1.0 / (explicit_years - 1)) - 1.0


def enterprise_value(base: Base, growth: float, margin_end: float, p: Policy,
                     half_life: Optional[float] = None, recovery: Optional[float] = None,
                     margin_terminal: Optional[float] = None) -> float:
    if p.discount_rate <= p.terminal_growth:
        raise ValueError("the discount rate must exceed the terminal growth")
    rows = project(base, growth, margin_end, p, half_life=half_life, recovery=recovery, margin_terminal=margin_terminal)
    pv = sum(r["cash_flow"] / (1 + p.discount_rate) ** r["year"] for r in rows)
    last = rows[-1]
    terminal = last["cash_flow"] * (1 + p.terminal_growth) / (p.discount_rate - p.terminal_growth)
    return pv + terminal / (1 + p.discount_rate) ** last["year"]


def value_per_share(base: Base, growth: float, margin_end: float, p: Policy,
                    half_life: Optional[float] = None, recovery: Optional[float] = None,
                    margin_terminal: Optional[float] = None) -> float:
    return (enterprise_value(base, growth, margin_end, p, half_life=half_life, recovery=recovery, margin_terminal=margin_terminal) - base.net_debt) / base.shares


def _bisect_inc(f: Callable[[float], float], lo: float, hi: float) -> Optional[float]:
    """Root of an increasing function in [lo, hi] by bisection; None if outside [lo, hi]."""
    flo, fhi = f(lo), f(hi)
    if flo > 0 or fhi < 0:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        if f(mid) > 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def reverse_dcf(base: Base, p: Policy, lo: float = -0.5, hi: float = 0.8,
                half_life: Optional[float] = None) -> Optional[float]:
    """Revenue growth (constant years 1-5 when half_life is None, or year-1 growth at fixed half_life)
    that the current price discounts with today's margin kept."""
    if base.margin <= 0:
        return None
    target = base.enterprise_value
    return _bisect_inc(lambda g: enterprise_value(base, g, base.margin, p, half_life=half_life) - target, lo, hi)


def reverse_dcf_half_life(base: Base, p: Policy, run_rate_growth: float,
                          hl_bounds: Tuple[float, float] = (0.5, 25.0),
                          g_bounds: Tuple[float, float] = (-0.5, 1.5),
                          default_hl: float = 4.0) -> Dict[str, Any]:
    """Round 7 A6 reverse DCF: Year 1 = `run_rate_growth`, solve for implied `half_life_years`.

    - If price is below even immediate fade (`hl_lo`) from `run_rate_growth` (or below terminal growth
      when `run_rate_growth <= terminal_growth`), solve a sustained constant 5-year rate (`half_life = None`,
      `mode = 'constant_below'`) rather than forcing an artificial Year-1 cliff with an instant rebound.
    - If price is above sustaining `run_rate_growth` at `hl_hi`, fix `half_life = hl_hi` (or `default_hl`
      when `run_rate_growth <= terminal_growth`) and solve for implied Year 1 growth (`mode = 'year1_above'`).
    """
    if base.margin <= 0:
        return {"mode": "unsolvable", "year1_growth": None, "half_life_years": None, "cagr_5y": None}
    hl_lo, hl_hi = hl_bounds
    g_lo, g_hi = g_bounds
    target = base.enterprise_value
    g1 = run_rate_growth

    def ev_at_hl(h: float) -> float:
        return enterprise_value(base, g1, base.margin, p, half_life=h) - target

    def _pack(mode: str, y1: Optional[float], hl: Optional[float]) -> Dict[str, Any]:
        if y1 is None:
            return {"mode": "unsolvable", "year1_growth": None, "half_life_years": None, "cagr_5y": None}
        rows = project(base, y1, base.margin, p, half_life=hl)
        return {"mode": mode, "year1_growth": y1, "half_life_years": hl, "cagr_5y": cagr_5y(rows, base.revenue, p.explicit_years)}

    if abs(g1 - p.terminal_growth) > 1e-6:
        f_lo, f_hi = ev_at_hl(hl_lo), ev_at_hl(hl_hi)
        if g1 > p.terminal_growth:
            if f_lo <= 0 <= f_hi:
                return _pack("half_life", g1, _bisect_inc(ev_at_hl, hl_lo, hl_hi))
            if f_lo > 0:
                return _pack("constant_below", reverse_dcf(base, p, g_lo, g1, half_life=None), None)
            return _pack("year1_above", reverse_dcf(base, p, g1, g_hi, half_life=hl_hi), hl_hi)
        else:
            # g1 < terminal_growth: longer half-life keeps growth lower -> EV decreases with half-life
            if f_hi <= 0 <= f_lo:
                hl = _solve(ev_at_hl, hl_lo, hl_hi)
                return _pack("half_life", g1, hl)
            if f_hi > 0:
                return _pack("constant_below", reverse_dcf(base, p, g_lo, g1, half_life=None), None)
            return _pack("year1_above", reverse_dcf(base, p, g1, g_hi, half_life=default_hl), default_hl)
    # g1 == terminal_growth
    g_const = reverse_dcf(base, p, g_lo, g_hi, half_life=None)
    if g_const is not None and g_const < g1:
        return _pack("constant_below", g_const, None)
    return _pack("year1_above", reverse_dcf(base, p, g1, g_hi, half_life=default_hl), default_hl)


def reverse_dcf_half_life_by_rate(base: Base, p: Policy, step: float, run_rate_growth: float,
                                  hl_bounds: Tuple[float, float] = (0.5, 25.0),
                                  g_bounds: Tuple[float, float] = (-0.5, 1.5),
                                  default_hl: float = 4.0) -> Dict[float, Dict[str, Any]]:
    return {
        r: reverse_dcf_half_life(base, replace(p, discount_rate=r), run_rate_growth, hl_bounds, g_bounds, default_hl)
        for r in (round(p.discount_rate - step, 6), p.discount_rate, round(p.discount_rate + step, 6))
    }


def reverse_dcf_implied_margin(base: Base, p: Policy, year1_growth: float,
                               half_life: Optional[float] = None,
                               lo: float = -0.2, hi: float = 0.8) -> Optional[float]:
    """Year-5 (FCF − SBC) margin that matches the current enterprise value when starting from `base.margin`
    and growing at `year1_growth` (fading with `half_life` if given). Useful for pre-profitable firms
    where holding a negative starting margin forever makes growth-based reverse DCF unsolvable."""
    if base.revenue <= 0 or base.enterprise_value <= 0:
        return None
    target = base.enterprise_value
    return _bisect_inc(
        lambda m: enterprise_value(base, year1_growth, m, p, half_life=half_life) - target,
        lo, hi,
    )


def no_growth_value(normalized_maintenance_fcf: float, net_debt: float, shares: float,
                    discount_rate: float) -> Tuple[float, float]:
    """(enterprise_no_growth_value, per_share_no_growth_value) = normal maintenance FCF / r − net debt."""
    if discount_rate <= 0 or shares <= 0:
        raise ValueError("discount_rate and shares must be positive")
    ngv_ev = normalized_maintenance_fcf / discount_rate
    return ngv_ev, (ngv_ev - net_debt) / shares


def margin_of_safety(value: Optional[float], price: Optional[float]) -> Optional[float]:
    """(value - price) / value when value > 0; None when value is missing, non-positive or near zero (<5% of price)."""
    if value is None or price is None or price <= 0 or value <= 0 or value < 0.05 * price:
        return None
    return (value - price) / value


def maximum_acceptable_price(base_low: Optional[float], weighted_value: Optional[float]) -> Optional[float]:
    """DEEP ceiling (Option A, approved 2026-11-28): the lower of the base scenario's low value (discount rate
    + step) and the probability-weighted value, rounded to cents; None when neither is positive. The only
    definition: technical plan, portfolio, mechanical sheet and the Scenarios tab all read it from here."""
    cands = [float(x) for x in (base_low, weighted_value) if x is not None and x > 0]
    return round(min(cands), 2) if cands else None


def scenario_range(base: Base, growth: float, margin_end: float, p: Policy, step: float,
                   half_life: Optional[float] = None, recovery: Optional[float] = None,
                   margin_terminal: Optional[float] = None) -> Dict[str, float]:
    """Value per share at the policy discount rate and at ± step (ordered low <= high even for negative FCF)."""
    def at(r: float) -> float:
        return value_per_share(base, growth, margin_end, Policy(r, p.terminal_growth, p.explicit_years, p.fade_years),
                               half_life=half_life, recovery=recovery, margin_terminal=margin_terminal)
    lo_r, hi_r = at(p.discount_rate + step), at(p.discount_rate - step)
    return {"low": min(lo_r, hi_r), "mid": at(p.discount_rate), "high": max(lo_r, hi_r)}


def comparison(values: Dict[str, float], price: float, probabilities: Dict[str, float]) -> Dict[str, float]:
    """Asymmetry (project memory): the mean upside of the base and bull scenarios minus the fall of
    the bear one; and the probability-weighted value."""
    bear = values["bear"] / price - 1
    up = (values["base"] + values["bull"]) / 2 / price - 1
    weighted = sum(values[k] * probabilities[k] for k in probabilities)
    return {"bear_change": bear, "base_bull_mean_change": up, "asymmetry": up - max(0.0, -bear),
            "weighted_value": weighted, "weighted_change": weighted / price - 1}


def _solve(f: Callable[[float], float], lo: float, hi: float) -> Optional[float]:
    """Root of a decreasing function in [lo, hi] by bisection; None if there is none."""
    if f(lo) < 0 or f(hi) > 0:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) > 0 else (lo, mid)
    return (lo + hi) / 2


def implied_return(base: Base, scenarios: Dict[str, tuple], p: Policy, weights: Optional[Dict[str, float]] = None) -> Optional[float]:
    """Annual return implied by today's price: the discount rate at which the scenario (or the
    probability-weighted cash flows of several scenarios) is worth the price.
    scenarios: {name: (growth, margin) | (growth, margin, half_life) | (growth, margin, half_life, terminal_growth)
                | (growth, margin, half_life, terminal_growth, recovery)
                | (growth, margin, half_life, terminal_growth, recovery, margin_terminal)}."""
    weights = weights or {k: 1.0 for k in scenarios}
    max_tg = max((spec[3] if len(spec) >= 4 and spec[3] is not None else p.terminal_growth) for spec in scenarios.values())

    def _one(spec: tuple, q: Policy) -> float:
        tg = spec[3] if len(spec) >= 4 and spec[3] is not None else q.terminal_growth
        qs = replace(q, terminal_growth=tg)
        mt = spec[5] if len(spec) >= 6 else None
        if len(spec) >= 3:
            return value_per_share(base, spec[0], spec[1], qs, half_life=spec[2],
                                   recovery=spec[4] if len(spec) >= 5 else None, margin_terminal=mt)
        return value_per_share(base, spec[0], spec[1], qs, margin_terminal=mt)

    def value(r: float) -> float:
        q = replace(p, discount_rate=r)
        return sum(w * _one(scenarios[k], q) for k, w in weights.items()) - base.price

    return _solve(value, max_tg + 0.001, 1.0)


def reverse_dcf_by_rate(base: Base, p: Policy, step: float, lo: float = -0.5, hi: float = 0.8) -> Dict[float, Optional[float]]:
    """Growth that the price discounts at the policy rate and at ± step."""
    return {r: reverse_dcf(base, replace(p, discount_rate=r), lo, hi)
            for r in (round(p.discount_rate - step, 6), p.discount_rate, round(p.discount_rate + step, 6))}


def sensitivity(base: Base, growth: float, margin_end: float, p: Policy, steps: Dict[str, float],
                half_life: Optional[float] = None, recovery: Optional[float] = None,
                margin_terminal: Optional[float] = None) -> List[Dict[str, float]]:
    """Value per share when each assumption moves ± its step, the others fixed; largest effect first.
    steps: {revenue_growth, fcf_margin, discount_rate, terminal_growth[, half_life_years]} (with a recovery, the
    growth step moves year 1 and the recovery together; with margin_terminal, fcf_margin shifts both together)."""
    rec = recovery
    mt = margin_terminal
    mid = value_per_share(base, growth, margin_end, p, half_life=half_life, recovery=rec, margin_terminal=mt)
    moves = {
        "revenue_growth": lambda d: value_per_share(base, growth + d, margin_end, p, half_life=half_life,
                                                    recovery=None if rec is None else rec + d, margin_terminal=mt),
        "fcf_margin": lambda d: value_per_share(base, growth, margin_end + d, p, half_life=half_life, recovery=rec,
                                                margin_terminal=None if mt is None else mt + d),
        "discount_rate": lambda d: value_per_share(base, growth, margin_end, replace(p, discount_rate=p.discount_rate + d),
                                                   half_life=half_life, recovery=rec, margin_terminal=mt),
        "terminal_growth": lambda d: value_per_share(base, growth, margin_end, replace(p, terminal_growth=p.terminal_growth + d),
                                                     half_life=half_life, recovery=rec, margin_terminal=mt),
    }
    if half_life is not None:
        moves["half_life_years"] = lambda d: value_per_share(base, growth, margin_end, p, half_life=max(0.5, half_life + d),
                                                             recovery=rec, margin_terminal=mt)
    out = []
    for name, step in steps.items():
        if name not in moves:
            continue
        down, up = moves[name](-step), moves[name](step)
        out.append({"variable": name, "step": step, "down": down, "up": up, "mid": mid,
                    "effect": max(abs(down - mid), abs(up - mid)) / abs(mid) if mid else None})
    return sorted(out, key=lambda x: -(x["effect"] or 0))


def implied_sales_to_capital(base: Base, growth: float, margin_end: float, p: Policy,
                             half_life: Optional[float] = None, recovery: Optional[float] = None) -> Optional[float]:
    """Revenue gained in years 1-5 per dollar reinvested, if the company keeps reinvesting the same share
    of its revenue as in the last 3 years (NOPAT − cash flow). None if it does not reinvest (that share ≤ 0)."""
    if base.reinvestment_rate is None or base.reinvestment_rate <= 0:
        return None
    rows = project(base, growth, margin_end, p, half_life=half_life, recovery=recovery)[: p.explicit_years]
    reinvested = sum(r["revenue"] for r in rows) * base.reinvestment_rate
    return (rows[-1]["revenue"] - base.revenue) / reinvested
