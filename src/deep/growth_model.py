"""General, strategy-agnostic, LLM-free revenue growth estimation engine.

Single cohesive module organized in 4 decoupled economic blocks (all parameters in
`config/growth_model.json`, zero price/multiple inputs):

1. Economic Model Classification & Dynamic Economic Peers:
   - 7 financial-footprint archetypes (MIT, 100% point-in-time from SEC accounts, no SIC lock-in).
   - Dynamic peer group matched by economic structure (gross margin, CapEx, R&D, turnover, volatility).
   - Automatic SEC sector reliability filter (flags catch-all SICs, margin mismatch, >50% non-US sales).
2. Clean Momentum Engine (key for Small Caps and Years 1-2):
   - Fixes the `Q*4 / TTM - 1` run-rate understatement via true YoY 2-quarter / 1-quarter trends.
   - Strips M&A distortion using cash acquisitions and goodwill jumps (no LLM required).
   - Incorporates balance-sheet leading indicators (deferred revenue, receivables, inventory spreads),
     trajectory stability and GDP-adjusted excess growth.
3. Fundamental Reinvestment & Cycle Engine (key for Compounders):
   - Computes economic reinvestment rate x ROIC (covering both net physical CapEx and capitalized R&D
     plus organic operating-asset expansion so asset-light models are not penalized).
   - Detects cyclical margin peaks (current margin vs 5y median + volatility), payout limits and leverage.
4. Scale Ceiling + Persistence & Decay Trajectory Engine:
   - Inflation-invariant scale pressure (`log10(revenue / US nominal GDP)` + position vs economic peer P90
     + SEC sector share only when reliability passes).
   - Company-specific half-life decay from initial growth toward the macro/peer anchor, outputting
     A1..A5, CAGR 2y/3y/5y, empirical uncertainty band (P25/P50/P75) and terminal growth hint.

Both the historical study (`honey_money study growth-model`) and live DEEP use these exact functions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import json
import math
from pathlib import Path
import statistics
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.paths import config_dir

CONFIG_PATH = config_dir() / "growth_model.json"
FF48_PATH = config_dir() / "industries_ff48.json"

_CFG_CACHE: Optional[Dict[str, Any]] = None
_FF48_CACHE: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# 0. Configuration, FF48 helper & Point-in-Time Annual Data Extraction
# ---------------------------------------------------------------------------

def load_config() -> Dict[str, Any]:
    global _CFG_CACHE
    if _CFG_CACHE is None:
        _CFG_CACHE = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return _CFG_CACHE


def clear_cache() -> None:
    global _CFG_CACHE, _FF48_CACHE
    _CFG_CACHE = None
    _FF48_CACHE = None


def _ff48_cfg() -> Dict[str, Any]:
    global _FF48_CACHE
    if _FF48_CACHE is None:
        _FF48_CACHE = json.loads(FF48_PATH.read_text(encoding="utf-8"))
    return _FF48_CACHE


def ff48_of(sic: Any) -> str:
    cfg = _ff48_cfg()
    try:
        code = int(str(sic or "").strip())
    except ValueError:
        return str(cfg["other"])
    for name, ranges in cfg["industries"].items():
        if any(lo <= code <= hi for lo, hi in ranges):
            return name
    return str(cfg["other"])


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def fiscal_year_of(end: str) -> int:
    """Fiscal year of an annual period end: the calendar year it ends in, except for 52/53-week years that end in the
    first week of January (the Saturday or Sunday nearest to 31 December), which belong to the year before. Without it
    a year ending on 1 January 2022 and the next one ending on 31 December 2022 collide and one fiscal year is lost."""
    d = date.fromisoformat(str(end)[:10])
    return d.year - 1 if d.month == 1 and d.day <= 7 else d.year


def _safe_div(num: Optional[float], den: Optional[float], min_abs_den: float = 1e-9) -> Optional[float]:
    if num is None or den is None or abs(den) <= min_abs_den:
        return None
    return num / den


def _std(values: Sequence[float]) -> Optional[float]:
    if len(values) < 2:
        return None
    return float(statistics.stdev(values))


def _median(values: Sequence[Optional[float]]) -> Optional[float]:
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return float(statistics.median(clean)) if clean else None


def _percentile(values: Sequence[float], q: float) -> Optional[float]:
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not clean:
        return None
    if len(clean) == 1:
        return clean[0]
    pos = _clamp(q, 0.0, 1.0) * (len(clean) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return clean[lo]
    frac = pos - lo
    return clean[lo] * (1.0 - frac) + clean[hi] * frac


@dataclass
class AnnualRecord:
    """Single fiscal-year financial snapshot strictly known on or before a cutoff."""

    fy: int
    filed: str
    revenue: float
    gross_profit: Optional[float] = None
    operating_income: Optional[float] = None
    rnd: Optional[float] = None
    ocf: Optional[float] = None
    capex: Optional[float] = None
    da: Optional[float] = None
    sbc: Optional[float] = None
    acquisitions: Optional[float] = None
    dividends: Optional[float] = None
    total_assets: Optional[float] = None
    current_assets: Optional[float] = None
    current_liabilities: Optional[float] = None
    cash_and_st: Optional[float] = None
    goodwill: Optional[float] = None
    receivables: Optional[float] = None
    inventory: Optional[float] = None
    deferred_revenue: Optional[float] = None
    total_debt: Optional[float] = None
    equity: Optional[float] = None
    pretax_income: Optional[float] = None
    tax_expense: Optional[float] = None

    @property
    def gross_margin(self) -> Optional[float]:
        return _safe_div(self.gross_profit, self.revenue)

    @property
    def operating_margin(self) -> Optional[float]:
        return _safe_div(self.operating_income, self.revenue)

    @property
    def fcf(self) -> Optional[float]:
        if self.ocf is None:
            return None
        return self.ocf - abs(self.capex or 0.0)

    @property
    def fcf_sbc(self) -> Optional[float]:
        if self.ocf is None:
            return None
        return self.ocf - abs(self.capex or 0.0) - abs(self.sbc or 0.0)

    @property
    def fcf_sbc_margin(self) -> Optional[float]:
        return _safe_div(self.fcf_sbc, self.revenue)

    @property
    def maintenance_fcf_sbc_margin(self) -> Optional[float]:
        if self.ocf is None or self.revenue <= 0:
            return None
        cap = abs(self.capex or 0.0)
        maint_cap = min(cap, abs(self.da)) if self.da is not None else cap
        return (self.ocf - maint_cap - abs(self.sbc or 0.0)) / self.revenue


@dataclass
class PeerPoint:
    """Compact economic-footprint record for a peer company at a point-in-time cutoff."""

    cik: str
    sic4: str
    ff48: str
    revenue: float
    archetype: str
    gross_margin: Optional[float] = None
    capex_to_rev: Optional[float] = None
    rnd_to_rev: Optional[float] = None
    asset_turnover: Optional[float] = None
    rev_vol_5y: Optional[float] = None
    g1: Optional[float] = None
    g3: Optional[float] = None
    g5: Optional[float] = None
    operating_margin: Optional[float] = None
    fcf_sbc_margin: Optional[float] = None


def extract_annual_history_from_usgaap(
    facts_root: Dict[str, Any],
    cutoff: str,
    concept_tags: Dict[str, List[str]],
) -> Dict[int, AnnualRecord]:
    """Fast point-in-time annual extractor directly from a company's SEC `facts` dict.

    Uses the exact tag precedence of `config/financial_data.json` (us-gaap + ifrs-full when present)
    so historical study panels and live analyses share one definition.
    """
    us_gaap = facts_root.get("us-gaap") or {}
    ifrs = facts_root.get("ifrs-full") or {}

    def _iter_tag(tag: str):
        for ns in (us_gaap, ifrs):
            node = ns.get(tag)
            if not node:
                continue
            units = node.get("units") or {}
            rows = units.get("USD")
            if rows:
                yield from rows

    def _flow(concept: str, largest_total: bool = False) -> Dict[int, Tuple[str, float]]:
        out: Dict[int, Tuple[str, float]] = {}
        for rank, tag in enumerate(concept_tags.get(concept) or ()):
            for f in _iter_tag(tag):
                if f.get("form") not in ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"):
                    continue
                fl = f.get("filed") or ""
                if not fl or fl > cutoff or not f.get("start") or not f.get("end"):
                    continue
                try:
                    days = (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days
                    fy = fiscal_year_of(f["end"])
                    v = float(f["val"])
                except (ValueError, TypeError):
                    continue
                if not (335 <= days <= 395):
                    continue
                prev = out.get(fy)
                if prev is None:
                    out[fy] = (fl, v)
                else:
                    # Prefer earliest known filing for strict PIT or larger total when same filing
                    if largest_total:
                        if fl > prev[0] or (fl == prev[0] and abs(v) > abs(prev[1])):
                            out[fy] = (fl, v)
                    elif fl > prev[0] and rank == 0:
                        out[fy] = (fl, v)
        return out

    def _instant(concept: str) -> Dict[int, Tuple[str, float]]:
        out: Dict[int, Tuple[str, float]] = {}
        for tag in concept_tags.get(concept) or ():
            for f in _iter_tag(tag):
                if f.get("form") not in ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"):
                    continue
                fl = f.get("filed") or ""
                end = f.get("end") or ""
                if not fl or fl > cutoff or not end:
                    continue
                try:
                    fy = fiscal_year_of(end)
                    v = float(f["val"])
                except (ValueError, TypeError):
                    continue
                prev = out.get(fy)
                if prev is None or fl > prev[0]:
                    out[fy] = (fl, v)
            if out:
                # Keep filling missing years from lower-priority tags without overwriting higher-priority tags
                continue
        return out

    def _instant_multi(concept: str) -> Dict[int, Tuple[str, float]]:
        out: Dict[int, Tuple[str, float]] = {}
        for tag in concept_tags.get(concept) or ():
            tag_vals: Dict[int, Tuple[str, float]] = {}
            for f in _iter_tag(tag):
                if f.get("form") not in ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"):
                    continue
                fl = f.get("filed") or ""
                end = f.get("end") or ""
                if not fl or fl > cutoff or not end:
                    continue
                try:
                    fy = fiscal_year_of(end)
                    v = float(f["val"])
                except (ValueError, TypeError):
                    continue
                prev = tag_vals.get(fy)
                if prev is None or fl > prev[0]:
                    tag_vals[fy] = (fl, v)
            for fy, tup in tag_vals.items():
                if fy not in out:
                    out[fy] = tup
        return out

    rev = _flow("revenue", largest_total=True)
    if not rev:
        return {}

    gp = _flow("gross_profit")
    cor = _flow("cost_of_revenue")
    oi = _flow("operating_income")
    rnd = _flow("research_and_development")
    ocf = _flow("operating_cash_flow")
    capex = _flow("capex")
    da = _flow("depreciation_and_amortization", largest_total=True)
    sbc = _flow("stock_based_compensation")
    acq = _flow("acquisitions_net_of_cash")
    div = _flow("dividends_paid")
    pretax = _flow("pretax_income")
    tax = _flow("income_tax_expense")

    assets = _instant_multi("total_assets")
    cur_a = _instant_multi("total_current_assets")
    cur_l = _instant_multi("total_current_liabilities")
    cash_st = _instant_multi("cash_and_short_term_investments")
    cash = _instant_multi("cash_and_equivalents")
    st_inv = _instant_multi("short_term_investments")
    gw = _instant_multi("goodwill")
    rec = _instant_multi("accounts_receivable")
    inv = _instant_multi("inventory")
    def_cur = _instant_multi("deferred_revenue_current")
    def_non = _instant_multi("deferred_revenue_noncurrent")
    debt_tot = _instant_multi("debt_total")
    debt_cur = _instant_multi("debt_current")
    st_bor = _instant_multi("short_term_borrowings")
    ltd_cur = _instant_multi("long_term_debt_current")
    ltd_non = _instant_multi("long_term_debt_noncurrent")
    ltd = _instant_multi("long_term_debt")
    eq = _instant_multi("stockholders_equity")

    def _val(m: Dict[int, Tuple[str, float]], fy: int) -> Optional[float]:
        t = m.get(fy)
        return t[1] if t is not None else None

    records: Dict[int, AnnualRecord] = {}
    for fy, (fl, r) in sorted(rev.items()):
        if r <= 0:
            continue
        gp_v = _val(gp, fy)
        if gp_v is None:
            cor_v = _val(cor, fy)
            if cor_v is not None and cor_v >= 0:
                gp_v = r - cor_v
        if gp_v is not None and (gp_v > r * 1.02 or gp_v < -r * 2.0):
            gp_v = None

        c_st = _val(cash_st, fy)
        if c_st is None:
            c0, s0 = _val(cash, fy), _val(st_inv, fy)
            if c0 is not None or s0 is not None:
                c_st = (c0 or 0.0) + (s0 or 0.0)

        dc, dn = _val(def_cur, fy), _val(def_non, fy)
        def_rev = ((dc or 0.0) + (dn or 0.0)) if (dc is not None or dn is not None) else None

        dt = _val(debt_tot, fy)
        if dt is None:
            short_d = _val(debt_cur, fy)
            if short_d is None:
                short_d = (_val(st_bor, fy) or 0.0) + (_val(ltd_cur, fy) or 0.0)
                if _val(st_bor, fy) is None and _val(ltd_cur, fy) is None:
                    short_d = None
            long_d = _val(ltd_non, fy) if _val(ltd_non, fy) is not None else _val(ltd, fy)
            if short_d is not None or long_d is not None:
                dt = max(0.0, (short_d or 0.0) + (long_d or 0.0))

        records[fy] = AnnualRecord(
            fy=fy,
            filed=fl,
            revenue=r,
            gross_profit=gp_v,
            operating_income=_val(oi, fy),
            rnd=abs(_val(rnd, fy)) if _val(rnd, fy) is not None else None,
            ocf=_val(ocf, fy),
            capex=abs(_val(capex, fy)) if _val(capex, fy) is not None else None,
            da=abs(_val(da, fy)) if _val(da, fy) is not None else None,
            sbc=abs(_val(sbc, fy)) if _val(sbc, fy) is not None else None,
            acquisitions=abs(_val(acq, fy)) if _val(acq, fy) is not None else None,
            dividends=abs(_val(div, fy)) if _val(div, fy) is not None else None,
            total_assets=_val(assets, fy),
            current_assets=_val(cur_a, fy),
            current_liabilities=_val(cur_l, fy),
            cash_and_st=c_st,
            goodwill=_val(gw, fy),
            receivables=_val(rec, fy),
            inventory=_val(inv, fy),
            deferred_revenue=def_rev,
            total_debt=dt,
            equity=_val(eq, fy),
            pretax_income=_val(pretax, fy),
            tax_expense=_val(tax, fy),
        )
    return records


def extract_annual_history_from_facts(cf: Any, cutoff: str) -> Dict[int, AnnualRecord]:
    """Extract point-in-time `AnnualRecord` dict from a live `CompanyFacts` instance."""
    annual_map = getattr(cf, "annual", None) or {}
    instants_map = getattr(cf, "instants", None) or {}

    def _ann_map(concept: str) -> Dict[int, Tuple[str, float]]:
        out: Dict[int, Tuple[str, float]] = {}
        for end, fact in sorted((annual_map.get(concept) or {}).items(), reverse=True):
            if end <= cutoff and fact is not None and getattr(fact, "val", None) is not None:
                fy = fiscal_year_of(end)
                out.setdefault(fy, (end, float(fact.val)))
        return out

    def _ins_map(concept: str) -> Dict[int, float]:
        out: Dict[int, float] = {}
        for end, fact in sorted((instants_map.get(concept) or {}).items(), reverse=True):
            if end <= cutoff and fact is not None and getattr(fact, "val", None) is not None:
                fy = fiscal_year_of(end)
                out.setdefault(fy, float(fact.val))
        return out

    rev = _ann_map("revenue")
    if not rev:
        return {}
    gp = _ann_map("gross_profit")
    cor = _ann_map("cost_of_revenue")
    oi = _ann_map("operating_income")
    rnd = _ann_map("research_and_development")
    ocf = _ann_map("operating_cash_flow")
    capex = _ann_map("capex")
    da = _ann_map("depreciation_and_amortization")
    sbc = _ann_map("stock_based_compensation")
    acq = _ann_map("acquisitions_net_of_cash")
    div = _ann_map("dividends_paid")
    pretax = _ann_map("pretax_income")
    tax = _ann_map("income_tax_expense")

    assets = _ins_map("total_assets")
    cur_a = _ins_map("total_current_assets")
    cur_l = _ins_map("total_current_liabilities")
    cash_st = _ins_map("cash_and_short_term_investments")
    cash = _ins_map("cash_and_equivalents")
    st_inv = _ins_map("short_term_investments")
    gw = _ins_map("goodwill")
    rec = _ins_map("accounts_receivable")
    inv = _ins_map("inventory")
    def_cur = _ins_map("deferred_revenue_current")
    def_non = _ins_map("deferred_revenue_noncurrent")
    debt_tot = _ins_map("debt_total")
    debt_cur = _ins_map("debt_current")
    ltd_non = _ins_map("long_term_debt_noncurrent")
    ltd = _ins_map("long_term_debt")
    eq = _ins_map("stockholders_equity")

    def _av(m: Dict[int, Tuple[str, float]], fy: int) -> Optional[float]:
        return m[fy][1] if fy in m else None

    out: Dict[int, AnnualRecord] = {}
    for fy, (end_dt, r) in sorted(rev.items()):
        if r <= 0:
            continue
        gp_v = _av(gp, fy)
        if gp_v is None and _av(cor, fy) is not None:
            gp_v = r - float(_av(cor, fy) or 0.0)
        c_st = cash_st.get(fy)
        if c_st is None and (fy in cash or fy in st_inv):
            c_st = (cash.get(fy) or 0.0) + (st_inv.get(fy) or 0.0)
        def_rev = ((def_cur.get(fy) or 0.0) + (def_non.get(fy) or 0.0)) if (fy in def_cur or fy in def_non) else None
        dt = debt_tot.get(fy)
        if dt is None and (fy in debt_cur or fy in ltd_non or fy in ltd):
            dt = max(0.0, (debt_cur.get(fy) or 0.0) + (ltd_non.get(fy) if fy in ltd_non else (ltd.get(fy) or 0.0)))
        out[fy] = AnnualRecord(
            fy=fy,
            filed=end_dt,
            revenue=r,
            gross_profit=gp_v,
            operating_income=_av(oi, fy),
            rnd=abs(_av(rnd, fy)) if _av(rnd, fy) is not None else None,
            ocf=_av(ocf, fy),
            capex=abs(_av(capex, fy)) if _av(capex, fy) is not None else None,
            da=abs(_av(da, fy)) if _av(da, fy) is not None else None,
            sbc=abs(_av(sbc, fy)) if _av(sbc, fy) is not None else None,
            acquisitions=abs(_av(acq, fy)) if _av(acq, fy) is not None else None,
            dividends=abs(_av(div, fy)) if _av(div, fy) is not None else None,
            total_assets=assets.get(fy),
            current_assets=cur_a.get(fy),
            current_liabilities=cur_l.get(fy),
            cash_and_st=c_st,
            goodwill=gw.get(fy),
            receivables=rec.get(fy),
            inventory=inv.get(fy),
            deferred_revenue=def_rev,
            total_debt=dt,
            equity=eq.get(fy),
            pretax_income=_av(pretax, fy),
            tax_expense=_av(tax, fy),
        )
    return out


def extract_quarterly_momentum_from_facts(cf: Any) -> Dict[str, Optional[float]]:
    """True YoY recent quarterly growth from `CompanyFacts` (fixes the `Q*4 / TTM - 1` bug)."""
    from src.deep import signals as S

    rev_q = S.quarters(cf, "revenue")
    if len(rev_q) < 5:
        return {"last_q_yoy": None, "recent_2q_yoy": None, "ttm_yoy": None, "rev_ttm": None}
    rt = S.ttm_series(rev_q, 6)
    rev_ttm = rt[0][1] if rt else None
    ttm_yoy = None
    if len(rt) >= 5 and rt[4][1] > 0:
        # Check ~1 year spacing
        if abs((S._d(rt[0][0]) - S._d(rt[4][0])).days - 365) <= 45:
            ttm_yoy = rt[0][1] / rt[4][1] - 1.0

    last_q_yoy = None
    if rev_q[4][1] > 0 and abs((S._d(rev_q[0][0]) - S._d(rev_q[4][0])).days - 365) <= 45:
        last_q_yoy = rev_q[0][1] / rev_q[4][1] - 1.0

    recent_2q_yoy = None
    if len(rev_q) >= 6:
        cur_2q = rev_q[0][1] + rev_q[1][1]
        prev_2q = rev_q[4][1] + rev_q[5][1]
        if prev_2q > 0 and abs((S._d(rev_q[0][0]) - S._d(rev_q[4][0])).days - 365) <= 45:
            recent_2q_yoy = cur_2q / prev_2q - 1.0

    return {
        "last_q_yoy": last_q_yoy,
        "recent_2q_yoy": recent_2q_yoy,
        "ttm_yoy": ttm_yoy,
        "rev_ttm": rev_ttm,
    }


def non_us_revenue_share_from_signals(sigs: Sequence[Any]) -> Optional[float]:
    """Infer non-US revenue share from XBRL `StatementGeographical` segment signals when reported."""
    from src.contracts import parse_geo_share

    us_tokens = ("united states", "u.s.", "us ", "estados unidos", "north america", "domestic", "americas")
    non_us_strict = ("latin america", "brazil", "mexico", "argentina", "europe", "emea", "asia", "china", "international", "rest of")
    us_share = 0.0
    non_us_share = 0.0
    found = False
    for s in sigs:
        name = getattr(s, "name", "") or ""
        if not name.startswith("segment:StatementGeographical:"):
            continue
        pct = parse_geo_share(getattr(s, "detail", "") or "")
        if pct is None:
            continue
        lbl = name.split(":", 2)[2].lower() + " "
        found = True
        if any(tok in lbl for tok in non_us_strict):
            non_us_share += pct
        elif any(tok in lbl for tok in ("united states", "u.s.", "us ", "estados unidos", "domestic")):
            us_share += pct
        elif not any(tok in lbl for tok in us_tokens):
            non_us_share += pct
    if not found:
        return None
    if us_share > 0 and non_us_share == 0:
        return max(0.0, min(1.0, 1.0 - us_share))
    if non_us_share > 0:
        return max(0.0, min(1.0, non_us_share))
    return None


# ---------------------------------------------------------------------------
# 1. Economic Model Classification & Dynamic Economic Peers
# ---------------------------------------------------------------------------

def _economic_footprint(history: Dict[int, AnnualRecord], fy: int) -> Dict[str, Optional[float]]:
    """Compute core financial-footprint ratios for fiscal year `fy`."""
    rec = history.get(fy)
    if rec is None or rec.revenue <= 0:
        return {
            "gross_margin": None, "capex_to_rev": None, "rnd_to_rev": None,
            "deferred_to_rev": None, "inventory_to_rev": None,
            "asset_turnover": None, "rev_vol_5y": None, "op_margin_vol_5y": None,
        }
    # Annual YoY growth rates & operating margins over up to 5 trailing years (strictly <= fy)
    fys = sorted(y for y in history if y <= fy)
    g1s: List[float] = []
    oms: List[float] = []
    for y in fys[-6:]:
        r_cur = history[y]
        if r_cur.operating_margin is not None:
            oms.append(r_cur.operating_margin)
        r_prev = history.get(y - 1)
        if r_prev and r_prev.revenue > 0:
            g1s.append(_clamp(r_cur.revenue / r_prev.revenue - 1.0, -0.60, 2.0))
    return {
        "gross_margin": rec.gross_margin,
        "capex_to_rev": _safe_div(rec.capex, rec.revenue),
        "rnd_to_rev": _safe_div(rec.rnd, rec.revenue),
        "deferred_to_rev": _safe_div(rec.deferred_revenue, rec.revenue),
        "inventory_to_rev": _safe_div(rec.inventory, rec.revenue),
        "asset_turnover": _safe_div(rec.revenue, rec.total_assets),
        "rev_vol_5y": _std(g1s[-5:]),
        "op_margin_vol_5y": _std(oms[-5:]),
        "pos_years_share_5y": (sum(1 for x in g1s[-5:] if x > 0) / len(g1s[-5:])) if g1s else None,
    }


def classify_economic_archetype(
    footprint: Dict[str, Optional[float]],
    ff48: str = "",
    sic4: str = "",
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify a company into one of 7 transparent economic-model archetypes (zero SIC lock-in)."""
    c = (cfg or load_config())["economic_classification"]["archetypes"]
    gm = footprint.get("gross_margin")
    cap = footprint.get("capex_to_rev")
    rnd = footprint.get("rnd_to_rev")
    defn = footprint.get("deferred_to_rev")
    inv = footprint.get("inventory_to_rev")
    turn = footprint.get("asset_turnover")
    rvol = footprint.get("rev_vol_5y")
    omvol = footprint.get("op_margin_vol_5y")
    pos_share = footprint.get("pos_years_share_5y")

    # 1. IP / Pharma / R&D-intensive life sciences (biotech/pharma R&D, including SIC 8731 & physical-drug inventory)
    ph = c["IP_PHARMA_RND"]
    is_pharma_code = ff48 in set(ph.get("pharma_ff48") or ()) or str(sic4 or "").strip() in set(ph.get("pharma_sic4") or ())
    has_rnd_inventory = (
        rnd is not None and rnd >= float(ph.get("min_rnd_with_inventory", 0.22))
        and inv is not None and inv >= float(ph.get("min_inventory_to_rev", 0.005))
        and (defn is None or defn < c["SOFTWARE_DIGITAL"]["min_deferred_to_rev"])
    )
    if (
        gm is not None and gm >= ph["min_gross_margin"]
        and rnd is not None and rnd >= ph["min_rnd_to_rev"]
        and (
            is_pharma_code
            or has_rnd_inventory
            or (
                (turn is None or turn <= ph["max_asset_turnover"])
                and (defn is None or defn < c["SOFTWARE_DIGITAL"]["min_deferred_to_rev"])
                and ff48 not in set(c["SOFTWARE_DIGITAL"]["tech_ff48"])
            )
        )
    ):
        aid = "IP_PHARMA_RND"
    # 2. Software / Digital Platforms (including high-CapEx AI hyperscalers with high GM + high R&D)
    elif (
        gm is not None and gm >= c["SOFTWARE_DIGITAL"]["min_gross_margin"]
        and (
            (defn is not None and defn >= c["SOFTWARE_DIGITAL"]["min_deferred_to_rev"])
            or (rnd is not None and rnd >= c["SOFTWARE_DIGITAL"]["min_rnd_tech_high_capex"] and ff48 in set(c["SOFTWARE_DIGITAL"]["tech_ff48"]))
            or (rnd is not None and rnd >= c["SOFTWARE_DIGITAL"]["min_rnd_to_rev"] and (cap is None or cap <= c["SOFTWARE_DIGITAL"]["max_capex_to_rev_no_deferred"]))
        )
    ):
        aid = "SOFTWARE_DIGITAL"
    # 3. High-turnover Retail / Distribution
    elif (
        turn is not None and turn >= c["HIGH_TURNOVER_RETAIL"]["min_asset_turnover"]
        and (gm is None or gm <= c["HIGH_TURNOVER_RETAIL"]["max_gross_margin"])
        and ((inv is not None and inv >= c["HIGH_TURNOVER_RETAIL"]["min_inventory_to_rev"]) or ff48 in set(c["HIGH_TURNOVER_RETAIL"]["retail_ff48"]))
    ):
        aid = "HIGH_TURNOVER_RETAIL"
    # 4. Industrial / Commodities / Cyclical
    #    Outside explicitly cyclical FF48s, require downside volatility (not pure hyper-growth deceleration).
    elif (
        (gm is None or gm <= c["INDUSTRIAL_CYCLICAL"]["max_gross_margin"])
        and (
            ff48 in set(c["INDUSTRIAL_CYCLICAL"]["cyclical_ff48"])
            or (
                (pos_share is None or pos_share <= float(c["INDUSTRIAL_CYCLICAL"].get("max_pos_years_share_for_vol", 0.85)))
                and (cap is None or cap > 0.03)
                and (
                    (rvol is not None and rvol >= c["INDUSTRIAL_CYCLICAL"]["min_rev_vol_5y"])
                    or (omvol is not None and omvol >= c["INDUSTRIAL_CYCLICAL"]["min_op_margin_vol_5y"])
                )
            )
        )
    ):
        aid = "INDUSTRIAL_CYCLICAL"
    # 5. Capital-intensive stable (utilities, rail, pipelines, infrastructure)
    elif (
        cap is not None and cap >= c["CAPITAL_INTENSIVE_STABLE"]["min_capex_to_rev"]
        and (rvol is None or rvol < c["CAPITAL_INTENSIVE_STABLE"]["max_rev_vol_5y"])
    ):
        aid = "CAPITAL_INTENSIVE_STABLE"
    # 6. Asset-light brands, platforms & services
    elif (
        gm is not None and gm >= c["ASSET_LIGHT_BRAND_PLATFORM"]["min_gross_margin"]
        and (cap is None or cap <= c["ASSET_LIGHT_BRAND_PLATFORM"]["max_capex_to_rev"])
    ):
        aid = "ASSET_LIGHT_BRAND_PLATFORM"
    else:
        aid = "GENERAL_MIXED"

    return {
        "archetype": aid,
        "label": c[aid]["label"],
        "footprint": footprint,
    }


def assess_sec_sector_reliability(
    sic4: str,
    company_gm: Optional[float],
    sic_peers: Sequence[PeerPoint],
    non_us_revenue_share: Optional[float] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Decide objectively whether US-listed SIC4 revenue share is a trustworthy market proxy."""
    rcfg = (cfg or load_config())["economic_classification"]["sec_sector_reliability"]
    reasons: List[str] = []
    sic_s = str(sic4 or "").strip()

    if not sic_s or len(sic_peers) < int(rcfg["min_sic4_peers"]):
        reasons.append(f"pocas cotizadas comparables en SIC {sic_s or '?'} ({len(sic_peers)} < {rcfg['min_sic4_peers']})")
    if sic_s in set(rcfg["catch_all_sic4"]):
        reasons.append(f"código SIC {sic_s} genérico / cajón de sastre")
    if non_us_revenue_share is not None and non_us_revenue_share > float(rcfg["max_non_us_revenue_share"]):
        reasons.append(f"{non_us_revenue_share * 100:.0f} % de ingresos fuera de EE. UU.")

    sic_med_gm = _median([p.gross_margin for p in sic_peers])
    gm_gap = abs(company_gm - sic_med_gm) if (company_gm is not None and sic_med_gm is not None) else None
    if gm_gap is not None and gm_gap > float(rcfg["max_gross_margin_gap"]):
        reasons.append(
            f"modelo económico distinto al SIC {sic_s} (margen bruto {company_gm * 100:.0f} % vs mediana {sic_med_gm * 100:.0f} %)"
        )

    return {
        "reliable": len(reasons) == 0,
        "reasons": reasons,
        "sic4": sic_s,
        "sic_peer_count": len(sic_peers),
        "sic_median_gm": sic_med_gm,
        "gm_gap": gm_gap,
        "non_us_revenue_share": non_us_revenue_share,
    }


def build_economic_peers(
    target: PeerPoint,
    universe: Sequence[PeerPoint],
    non_us_revenue_share: Optional[float] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Select dynamic economic peers by financial footprint + assess SEC SIC4 reliability."""
    ecfg = (cfg or load_config())["economic_classification"]
    pcfg = ecfg["peers"]
    scales = pcfg["feature_scales"]
    weights = pcfg["feature_weights"]
    lo_g, hi_g = float(pcfg["peer_cagr_bounds"][0]), float(pcfg["peer_cagr_bounds"][1])
    k = int(pcfg["k"])

    others = [p for p in universe if p.cik != target.cik and p.revenue > 0]
    sic_peers = [p for p in others if target.sic4 and p.sic4 == target.sic4]
    reliability = assess_sec_sector_reliability(
        target.sic4, target.gross_margin, sic_peers, non_us_revenue_share=non_us_revenue_share, cfg=cfg
    )

    same_ff_and_arch = [p for p in others if p.ff48 == target.ff48 and p.archetype == target.archetype]
    same_arch = [p for p in others if p.archetype == target.archetype]
    same_ff = [p for p in others if p.ff48 == target.ff48]

    if len(same_ff_and_arch) >= int(pcfg["min_archetype_peers"]):
        pool, mode = same_ff_and_arch, f"FF48 {target.ff48} + arquetipo {target.archetype}"
    elif len(same_arch) >= int(pcfg["min_archetype_peers"]):
        pool, mode = same_arch, f"arquetipo económico {target.archetype}"
    elif len(same_ff) >= int(pcfg["min_ff48_peers"]):
        pool, mode = same_ff, f"sector FF48 {target.ff48}"
    else:
        pool, mode = others, "universo económico SEC"

    def _dist(p: PeerPoint) -> float:
        d = 0.0
        w_sum = 0.0
        for attr in ("gross_margin", "capex_to_rev", "rnd_to_rev", "asset_turnover", "rev_vol_5y"):
            tv = getattr(target, attr)
            pv = getattr(p, attr)
            if tv is not None and pv is not None:
                sc = float(scales[attr])
                wt = float(weights[attr])
                d += wt * ((tv - pv) / sc) ** 2
                w_sum += wt
        base = (d / w_sum) if w_sum > 0 else 1.0
        # Slight preference for same FF48 when scoring across the broader archetype pool
        if p.ff48 != target.ff48:
            base += 0.35
        return base

    ranked = sorted(pool, key=_dist)[: min(k, len(pool))]
    revs = [p.revenue for p in ranked]
    sec_revs = [p.revenue for p in sic_peers] + ([target.revenue] if target.revenue > 0 else [])
    sec_total = sum(sec_revs) if sec_revs else None

    def _bounded_med(vals: Sequence[Optional[float]]) -> Optional[float]:
        m = _median(vals)
        return _clamp(m, lo_g, hi_g) if m is not None else None

    med_g1 = _bounded_med([p.g1 for p in ranked])
    med_g3 = _bounded_med([p.g3 for p in ranked])
    med_g5 = _bounded_med([p.g5 for p in ranked])
    peer_rev_vol = _median([p.rev_vol_5y for p in ranked])

    return {
        "mode": mode,
        "peer_count": len(ranked),
        "peer_median_rev": _median(revs),
        "peer_p90_rev": _percentile(revs, 0.90) if revs else None,
        "peer_leader_rev": max(revs) if revs else None,
        "peer_median_gm": _median([p.gross_margin for p in ranked]),
        "peer_median_op_margin": _median([p.operating_margin for p in ranked]),
        "peer_median_fcf_sbc_margin": _median([p.fcf_sbc_margin for p in ranked]),
        "peer_median_g1": med_g1,
        "peer_median_g3": med_g3,
        "peer_median_g5": med_g5,
        "peer_rev_vol": peer_rev_vol,
        "company_vs_peer_g1": (target.g1 - med_g1) if (target.g1 is not None and med_g1 is not None) else None,
        "company_vs_peer_g3": (target.g3 - med_g3) if (target.g3 is not None and med_g3 is not None) else None,
        "sec_sector_reliability": reliability,
        "sec_sector_revenue": sec_total if reliability["reliable"] else None,
        "sec_sector_share": (_safe_div(target.revenue, sec_total) if reliability["reliable"] else None),
    }


# ---------------------------------------------------------------------------
# 2. Clean Momentum Engine (key for Small Caps & Years 1-2)
# ---------------------------------------------------------------------------

def compute_momentum_features(
    history: Dict[int, AnnualRecord],
    fy: int,
    gdp_ctx: Optional[Dict[str, Optional[float]]] = None,
    quarterly: Optional[Dict[str, Optional[float]]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Short-term clean growth, M&A-adjusted organic growth, trajectory stability and balance leads."""
    mcfg = (cfg or load_config())["momentum"]
    lo_g, hi_g = float(mcfg["growth_clamp"][0]), float(mcfg["growth_clamp"][1])
    rec = history.get(fy)
    if rec is None or rec.revenue <= 0:
        return {"momentum_growth": None, "flags": []}

    def _cagr(n: int) -> Optional[float]:
        prev = history.get(fy - n)
        if prev and prev.revenue > 0:
            return _clamp((rec.revenue / prev.revenue) ** (1.0 / n) - 1.0, lo_g, hi_g)
        return None

    g1 = _cagr(1)
    g2 = _cagr(2)
    g3 = _cagr(3)
    g5 = _cagr(5)

    # Trailing 5-year annual growth stats & position vs 5y revenue peak
    fys = sorted(y for y in history if fy - 5 <= y <= fy)
    hist_g1s: List[float] = []
    for y in fys:
        p = history.get(y - 1)
        if p and p.revenue > 0:
            hist_g1s.append(_clamp(history[y].revenue / p.revenue - 1.0, lo_g, hi_g))
    rev_vol_5y = _std(hist_g1s[-5:])
    pos_years_share = (sum(1 for x in hist_g1s[-5:] if x > 0) / len(hist_g1s[-5:])) if hist_g1s else None
    peak_rev = max(history[y].revenue for y in fys[-5:]) if fys else rec.revenue
    rev_to_5y_peak = _safe_div(rec.revenue, peak_rev)
    accel_1v3 = (g1 - g3) if (g1 is not None and g3 is not None) else None

    # Clean quarterly trend (when live CompanyFacts quarters are provided)
    q = quarterly or {}
    recent_2q_yoy = _clamp(q["recent_2q_yoy"], lo_g, hi_g) if q.get("recent_2q_yoy") is not None else None
    last_q_yoy = _clamp(q["last_q_yoy"], lo_g, hi_g) if q.get("last_q_yoy") is not None else None
    recent_delta = (recent_2q_yoy - g1) if (recent_2q_yoy is not None and g1 is not None) else None

    # M&A distortion & organic growth estimate (100% deterministic from XBRL cash flow & goodwill)
    prev1 = history.get(fy - 1)
    prev3 = history.get(fy - 3)
    acq_1y_to_rev = _safe_div(rec.acquisitions, prev1.revenue if prev1 else rec.revenue)
    acq_3y_sum = sum(history[y].acquisitions or 0.0 for y in (fy, fy - 1, fy - 2) if y in history)
    acq_3y_any = any(history[y].acquisitions is not None for y in (fy, fy - 1, fy - 2) if y in history)
    avg_rev_3y = _median([history[y].revenue for y in (fy, fy - 1, fy - 2) if y in history])
    acq_3y_to_rev = _safe_div(acq_3y_sum, avg_rev_3y) if acq_3y_any else None

    gw_jump_1y = None
    if rec.goodwill is not None and prev1 and prev1.goodwill is not None:
        gw_jump_1y = max(0.0, rec.goodwill - prev1.goodwill) / rec.revenue
    gw_jump_3y = None
    if rec.goodwill is not None and prev3 and prev3.goodwill is not None:
        gw_jump_3y = max(0.0, rec.goodwill - prev3.goodwill) / rec.revenue

    ma_1y = max((x for x in (acq_1y_to_rev, gw_jump_1y) if x is not None), default=0.0)
    ma_3y = max((x for x in (acq_3y_to_rev, gw_jump_3y) if x is not None), default=0.0)
    ma_mult = float(mcfg["ma_revenue_multiplier"])
    # Cap M&A discount so organic growth never drops absurdly below reasonable bounds
    est_organic_g1 = None
    if g1 is not None:
        ma_discount = min(max(0.0, ma_1y) * ma_mult, max(0.0, g1 + 0.10))
        est_organic_g1 = _clamp(g1 - ma_discount, lo_g, hi_g)

    # Balance-sheet leading indicators (YoY vs revenue growth)
    def _bs_spread(attr: str) -> Optional[float]:
        if g1 is None or prev1 is None:
            return None
        v0, v1 = getattr(rec, attr), getattr(prev1, attr)
        if v0 is None or v1 is None or v1 <= 0 or v0 < 0:
            return None
        yoy = _clamp(v0 / v1 - 1.0, -0.80, 2.0)
        return yoy - g1

    deferred_spread = _bs_spread("deferred_revenue")
    receivables_spread = _bs_spread("receivables")
    inventory_spread = _bs_spread("inventory")

    # GDP-adjusted excess growth
    gdp = gdp_ctx or {}
    g1_vs_gdp = (g1 - gdp["gdp_g1"]) if (g1 is not None and gdp.get("gdp_g1") is not None) else None
    g3_vs_gdp = (g3 - gdp["gdp_g3"]) if (g3 is not None and gdp.get("gdp_g3") is not None) else None

    # Clean blended short-term momentum signal (reweights available components)
    bw = mcfg["blend_weights"]
    parts = [
        (est_organic_g1, float(bw["organic_g1"])),
        (recent_2q_yoy, float(bw["recent_2q_yoy"])),
        (g3, float(bw["g3"])),
    ]
    avail = [(v, w) for v, w in parts if v is not None]
    mom_growth = (sum(v * w for v, w in avail) / sum(w for _, w in avail)) if avail else g1

    flags: List[str] = []
    if ma_1y >= float(mcfg["ma_high_intensity_1y"]) or ma_3y >= float(mcfg["ma_high_intensity_3y"]):
        flags.append("high_ma_intensity")
    if receivables_spread is not None and receivables_spread >= float(mcfg["receivables_warning_spread"]):
        flags.append("receivables_ahead_of_sales")
    if inventory_spread is not None and inventory_spread >= float(mcfg["inventory_warning_spread"]):
        flags.append("inventory_ahead_of_sales")
    if deferred_spread is not None and deferred_spread >= float(mcfg["deferred_positive_spread"]):
        flags.append("deferred_revenue_tailwind")

    return {
        "g1": g1,
        "g2": g2,
        "g3": g3,
        "g5": g5,
        "accel_1v3": accel_1v3,
        "rev_vol_5y": rev_vol_5y,
        "positive_years_share_5y": pos_years_share,
        "rev_to_5y_peak": rev_to_5y_peak,
        "recent_2q_yoy": recent_2q_yoy,
        "last_q_yoy": last_q_yoy,
        "recent_momentum_delta": recent_delta,
        "acq_1y_to_rev": acq_1y_to_rev,
        "acq_3y_to_rev": acq_3y_to_rev,
        "goodwill_jump_3y_to_rev": gw_jump_3y,
        "ma_intensity_1y": ma_1y,
        "ma_intensity_3y": ma_3y,
        "estimated_organic_g1": est_organic_g1,
        "deferred_rev_spread": deferred_spread,
        "receivables_spread": receivables_spread,
        "inventory_spread": inventory_spread,
        "g1_vs_gdp": g1_vs_gdp,
        "g3_vs_gdp": g3_vs_gdp,
        "momentum_growth": mom_growth,
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# 3. Fundamental Reinvestment & Cycle Engine (key for Compounders)
# ---------------------------------------------------------------------------

def _invested_capital(rec: AnnualRecord, op_cash_ratio: float) -> Optional[float]:
    if rec.total_assets is None:
        return None
    op_cash = op_cash_ratio * rec.revenue
    excess_cash = max(0.0, (rec.cash_and_st or 0.0) - op_cash)
    # Non-interest-bearing liabilities ≈ total_liabilities - total_debt
    if rec.equity is not None and rec.total_debt is not None:
        return rec.equity + rec.total_debt - excess_cash
    if rec.current_liabilities is not None:
        return rec.total_assets - excess_cash - rec.current_liabilities
    return rec.total_assets - excess_cash


def _effective_tax_rate(rec: AnnualRecord, fallback: float) -> float:
    if rec.pretax_income is not None and rec.pretax_income > 0 and rec.tax_expense is not None:
        eff = rec.tax_expense / rec.pretax_income
        if 0.0 <= eff <= 0.45:
            return eff
    return fallback


def compute_reinvestment_features(
    history: Dict[int, AnnualRecord],
    fy: int,
    archetype: str = "GENERAL_MIXED",
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Internal compounding power (economic reinvestment x ROIC), payout/debt limits & cycle peaks."""
    rcfg = (cfg or load_config())["reinvestment"]
    rec = history.get(fy)
    if rec is None or rec.revenue <= 0:
        return {"fundamental_growth": None, "cycle_peak": False, "flags": []}

    prev1 = history.get(fy - 1)
    tax_r = _effective_tax_rate(rec, float(rcfg["fallback_tax_rate"]))
    nopat = rec.operating_income * (1.0 - tax_r) if rec.operating_income is not None else None

    op_cash_r = float(rcfg["operating_cash_to_rev"])
    ic0 = _invested_capital(rec, op_cash_r)
    ic1 = _invested_capital(prev1, op_cash_r) if prev1 else None
    avg_ic = (0.5 * (ic0 + ic1)) if (ic0 is not None and ic1 is not None) else ic0
    ic_floor = float(rcfg["min_ic_to_rev"]) * rec.revenue

    roic_lo, roic_hi = float(rcfg["roic_bounds"][0]), float(rcfg["roic_bounds"][1])
    roic = None
    if nopat is not None and avg_ic is not None and avg_ic >= ic_floor:
        roic = _clamp(nopat / avg_ic, roic_lo, roic_hi)

    roa = _safe_div(nopat, rec.total_assets)
    asset_turnover = _safe_div(rec.revenue, rec.total_assets)
    capex_to_rev = _safe_div(rec.capex, rec.revenue)
    capex_to_da = _safe_div(rec.capex, rec.da)
    net_capex_to_rev = _safe_div((rec.capex or 0.0) - (rec.da or 0.0), rec.revenue) if (rec.capex is not None and rec.da is not None) else None
    rnd_to_rev = _safe_div(rec.rnd, rec.revenue)
    rnd_yoy = None
    if rec.rnd is not None and prev1 and prev1.rnd and prev1.rnd > 0:
        rnd_yoy = _clamp(rec.rnd / prev1.rnd - 1.0, -0.50, 1.50)

    # Organic operating assets (excluding cash & goodwill) growth YoY
    def _org_op_assets(r: Optional[AnnualRecord]) -> Optional[float]:
        if r is None or r.total_assets is None:
            return None
        val = r.total_assets - (r.cash_and_st or 0.0) - (r.goodwill or 0.0)
        return val if val > 0 else None

    ooa0, ooa1 = _org_op_assets(rec), _org_op_assets(prev1)
    org_op_assets_g1 = _clamp(ooa0 / ooa1 - 1.0, -0.50, 1.50) if (ooa0 and ooa1) else None

    # Economic reinvestment rate (includes net CapEx + NWC expansion + capitalized share of R&D)
    rnd_cap = float(rcfg["rnd_capitalization_share"])
    rnd_yrs = float(rcfg["rnd_amortization_years"])
    rnd_v = rec.rnd or 0.0
    net_capex = ((rec.capex or 0.0) - (rec.da or 0.0)) if (rec.capex is not None and rec.da is not None) else 0.0

    # Working capital change (ex-cash)
    delta_nwc = 0.0
    if (
        rec.current_assets is not None and rec.current_liabilities is not None
        and prev1 and prev1.current_assets is not None and prev1.current_liabilities is not None
    ):
        nwc0 = (rec.current_assets - (rec.cash_and_st or 0.0)) - rec.current_liabilities
        nwc1 = (prev1.current_assets - (prev1.cash_and_st or 0.0)) - prev1.current_liabilities
        delta_nwc = nwc0 - nwc1

    econ_reinvest_usd = max(0.0, net_capex) + max(0.0, delta_nwc) + rnd_cap * rnd_v
    econ_nopat = (nopat + rnd_cap * rnd_v) if nopat is not None else None
    econ_ic = (avg_ic + rnd_cap * rnd_v * (rnd_yrs * 0.5)) if (avg_ic is not None and avg_ic > 0) else None
    econ_roic = _clamp(econ_nopat / max(econ_ic, ic_floor), roic_lo, roic_hi) if (econ_nopat is not None and econ_ic is not None) else roic

    rr_lo, rr_hi = float(rcfg["reinvestment_rate_bounds"][0]), float(rcfg["reinvestment_rate_bounds"][1])
    fg_lo, fg_hi = float(rcfg["fundamental_growth_bounds"][0]), float(rcfg["fundamental_growth_bounds"][1])
    reinvestment_rate = None
    fundamental_growth = None
    if econ_nopat is not None and econ_nopat > 0:
        reinvestment_rate = _clamp(econ_reinvest_usd / econ_nopat, rr_lo, rr_hi)
        if econ_roic is not None:
            fundamental_growth = _clamp(reinvestment_rate * econ_roic, fg_lo, fg_hi)

    # Financial constraints (leverage & cash payout)
    ebitda = (rec.operating_income + (rec.da or 0.0)) if rec.operating_income is not None else None
    net_debt = ((rec.total_debt or 0.0) - (rec.cash_and_st or 0.0)) if (rec.total_debt is not None or rec.cash_and_st is not None) else None
    nd_to_ebitda = _safe_div(net_debt, ebitda) if (net_debt is not None and ebitda is not None and ebitda > 0) else None
    div_payout_fcf = _safe_div(rec.dividends, rec.fcf) if (rec.dividends is not None and rec.fcf is not None and rec.fcf > 0) else None

    # Cycle & peak-margin detector (strictly trailing history <= fy)
    hist_fys = sorted(y for y in history if fy - 5 <= y <= fy)
    prior_fys = [y for y in hist_fys if y < fy]
    om_hist = [history[y].operating_margin for y in hist_fys if history[y].operating_margin is not None]
    om_prior_med = _median([history[y].operating_margin for y in prior_fys])
    gm_prior_med = _median([history[y].gross_margin for y in prior_fys])
    fs_hist = [history[y].fcf_sbc_margin for y in hist_fys if history[y].fcf_sbc_margin is not None]
    fs_prior_med = _median([history[y].fcf_sbc_margin for y in prior_fys])
    om_vol_5y = _std(om_hist)
    fs_vol_5y = _std(fs_hist)
    om_vs_5y_med = (rec.operating_margin - om_prior_med) if (rec.operating_margin is not None and om_prior_med is not None) else None
    gm_vs_5y_med = (rec.gross_margin - gm_prior_med) if (rec.gross_margin is not None and gm_prior_med is not None) else None
    fs_cur = rec.fcf_sbc_margin
    fs_vs_5y_med = (fs_cur - fs_prior_med) if (fs_cur is not None and fs_prior_med is not None) else None
    maint_fs = rec.maintenance_fcf_sbc_margin
    sbc_to_rev = _safe_div(rec.sbc, rec.revenue) if rec.sbc is not None else 0.0
    nopat_margin = _safe_div(nopat, rec.revenue)
    prev3_rec = history.get(fy - 3)
    op_leverage_3y = (
        (rec.operating_margin - prev3_rec.operating_margin)
        if (rec.operating_margin is not None and prev3_rec and prev3_rec.operating_margin is not None)
        else None
    )

    cp = rcfg["cycle_peak"]
    cycle_peak = bool(
        om_vs_5y_med is not None and om_vs_5y_med >= float(cp["min_op_margin_excess"])
        and (
            archetype == "INDUSTRIAL_CYCLICAL"
            or (om_vol_5y is not None and om_vol_5y >= float(cp["min_op_margin_vol_5y"]))
            or (gm_vs_5y_med is not None and gm_vs_5y_med >= float(cp["min_gross_margin_excess"]))
        )
    )

    flags: List[str] = []
    if cycle_peak:
        flags.append("cyclical_margin_peak")
    if nd_to_ebitda is not None and nd_to_ebitda >= float(rcfg["high_leverage_nd_ebitda"]):
        flags.append("high_leverage")
    if div_payout_fcf is not None and div_payout_fcf >= float(rcfg["high_payout_fcf"]):
        flags.append("high_dividend_payout")

    return {
        "gross_margin": rec.gross_margin,
        "operating_margin": rec.operating_margin,
        "nopat_margin": nopat_margin,
        "fcf_margin": _safe_div(rec.fcf, rec.revenue),
        "fcf_sbc_margin": fs_cur,
        "maintenance_fcf_sbc_margin": maint_fs,
        "sbc_to_rev": sbc_to_rev,
        "fcf_sbc_margin_5y_med": fs_prior_med,
        "fcf_sbc_margin_vs_5y_med": fs_vs_5y_med,
        "fcf_sbc_margin_vol_5y": fs_vol_5y,
        "op_leverage_3y": op_leverage_3y,
        "roic": roic,
        "econ_roic": econ_roic,
        "roa": roa,
        "asset_turnover": asset_turnover,
        "capex_to_rev": capex_to_rev,
        "capex_to_da": capex_to_da,
        "net_capex_to_rev": net_capex_to_rev,
        "rnd_to_rev": rnd_to_rev,
        "rnd_yoy": rnd_yoy,
        "organic_op_assets_g1": org_op_assets_g1,
        "reinvestment_rate": reinvestment_rate,
        "fundamental_growth": fundamental_growth,
        "net_debt_to_ebitda": nd_to_ebitda,
        "dividend_payout_fcf": div_payout_fcf,
        "op_margin_vol_5y": om_vol_5y,
        "op_margin_vs_5y_med": om_vs_5y_med,
        "gross_margin_vs_5y_med": gm_vs_5y_med,
        "cycle_peak": cycle_peak,
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# 4. Scale Ceiling + Persistence & Decay Trajectory Engine
# ---------------------------------------------------------------------------

def compute_scale_features(
    revenue: float,
    gdp_ctx: Optional[Dict[str, Optional[float]]] = None,
    peers: Optional[Dict[str, Any]] = None,
    years_history: int = 0,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Inflation-invariant scale ceiling (rev / nominal GDP + position vs economic peer P90)."""
    full_cfg = cfg or load_config()
    scfg = full_cfg["scale_and_decay"]
    mcfg = full_cfg["macro_anchor"]
    gdp = gdp_ctx or {}
    p = peers or {}

    gdp_usd = gdp.get("gdp_usd")
    rev_to_gdp = _safe_div(revenue, gdp_usd) if (revenue > 0 and gdp_usd and gdp_usd > 0) else None
    log_rev_to_gdp = math.log10(rev_to_gdp) if (rev_to_gdp and rev_to_gdp > 0) else None

    rev_to_peer_med = _safe_div(revenue, p.get("peer_median_rev"))
    rev_to_peer_p90 = _safe_div(revenue, p.get("peer_p90_rev"))
    rev_to_peer_leader = _safe_div(revenue, p.get("peer_leader_rev"))

    # Smooth 0..1 scale drag score: 0 for small firms, 1 for mega-cap leaders
    lo_lg = float(scfg["log_rev_to_gdp_small"])
    hi_lg = float(scfg["log_rev_to_gdp_mega"])
    gdp_drag = _clamp((log_rev_to_gdp - lo_lg) / max(hi_lg - lo_lg, 1e-6), 0.0, 1.0) if log_rev_to_gdp is not None else 0.5
    p90_drag = _clamp(rev_to_peer_p90 / max(float(scfg["peer_p90_ratio_ref"]), 1e-6), 0.0, 1.0) if rev_to_peer_p90 is not None else gdp_drag
    scale_drag = float(scfg["scale_gdp_weight"]) * gdp_drag + float(scfg["scale_peer_weight"]) * p90_drag

    # Long-run growth anchor (nominal GDP + economic peer median 5y CAGR, clamped)
    gdp_ref = gdp.get("gdp_g5") if gdp.get("gdp_g5") is not None else float(mcfg["default_nominal_gdp_growth"])
    peer_g5 = p.get("peer_median_g5") if p.get("peer_median_g5") is not None else p.get("peer_median_g3")
    if peer_g5 is not None:
        raw_anchor = float(mcfg["gdp_weight_in_anchor"]) * gdp_ref + float(mcfg["peer_weight_in_anchor"]) * peer_g5
    else:
        raw_anchor = gdp_ref
    long_run_anchor = _clamp(raw_anchor, float(mcfg["min_long_run_anchor"]), float(mcfg["max_long_run_anchor"]))

    return {
        "revenue_usd": revenue,
        "log10_revenue": math.log10(revenue) if revenue > 0 else None,
        "rev_to_gdp": rev_to_gdp,
        "log_rev_to_gdp": log_rev_to_gdp,
        "rev_to_peer_median": rev_to_peer_med,
        "rev_to_peer_p90": rev_to_peer_p90,
        "rev_to_peer_leader": rev_to_peer_leader,
        "sec_sector_share": p.get("sec_sector_share"),
        "sec_sector_reliable": bool((p.get("sec_sector_reliability") or {}).get("reliable")),
        "years_history": years_history,
        "scale_drag": scale_drag,
        "long_run_anchor": long_run_anchor,
    }


def project_growth_trajectory(
    archetype: str,
    momentum: Dict[str, Any],
    reinvestment: Dict[str, Any],
    scale: Dict[str, Any],
    peers: Optional[Dict[str, Any]] = None,
    horizon: int = 5,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Combine Momentum, Reinvestment & Scale into a company-specific decay trajectory A1..A5.

    Every weight and half-life adjustment is read from `config/growth_model.json` so empirical
    calibration in Step 3.1 updates behavior cleanly with zero code changes.
    """
    scfg = (cfg or load_config())["scale_and_decay"]
    p = peers or {}

    # 1. Size-adaptive blend of initial Year-1 growth:
    #    Smaller companies rely more on clean momentum; larger compounders rely more on reinvestment.
    ew = scfg["engine_weights_by_size"]
    rtg = scale.get("rev_to_gdp")
    s_lo = float(ew["small_max_rev_to_gdp"])
    s_hi = float(ew["large_min_rev_to_gdp"])
    if rtg is None:
        size_alpha = 0.5
    elif rtg <= s_lo:
        size_alpha = 0.0
    elif rtg >= s_hi:
        size_alpha = 1.0
    else:
        size_alpha = (math.log10(rtg) - math.log10(s_lo)) / max(math.log10(s_hi) - math.log10(s_lo), 1e-6)

    w_mom = ew["small"]["momentum"] * (1.0 - size_alpha) + ew["large"]["momentum"] * size_alpha
    w_rei = ew["small"]["reinvestment"] * (1.0 - size_alpha) + ew["large"]["reinvestment"] * size_alpha
    w_anc = ew["small"]["peer_anchor"] * (1.0 - size_alpha) + ew["large"]["peer_anchor"] * size_alpha

    mom_g = momentum.get("momentum_growth")
    rei_g = reinvestment.get("fundamental_growth")
    peer_g = p.get("peer_median_g3") if p.get("peer_median_g3") is not None else scale["long_run_anchor"]

    comps = [(mom_g, w_mom, "momentum"), (rei_g, w_rei, "reinvestment"), (peer_g, w_anc, "peer_anchor")]
    avail = [(v, w, k) for v, w, k in comps if v is not None]
    if avail:
        tot_w = sum(w for _, w, _ in avail)
        y1_start = sum(v * w for v, w, _ in avail) / tot_w
        eff_weights = {k: round(w / tot_w, 3) for _, w, k in avail}
    else:
        y1_start = scale["long_run_anchor"]
        eff_weights = {"peer_anchor": 1.0}

    # 2. Company-specific persistence (half-life in years)
    hl = float(scfg["base_half_life_by_archetype"].get(archetype, scfg["base_half_life_by_archetype"]["GENERAL_MIXED"]))
    adj = scfg["half_life_adjustments"]
    hl += float(adj["scale_drag_penalty"]) * float(scale.get("scale_drag") or 0.5)

    rvol = momentum.get("rev_vol_5y")
    if rvol is not None and rvol < 0.08:
        hl += float(adj["stability_bonus"]) * (1.0 - rvol / 0.08)
    econ_roic = reinvestment.get("econ_roic")
    if econ_roic is not None and econ_roic > 0.15:
        hl += float(adj["high_roic_bonus"]) * min(1.0, (econ_roic - 0.15) / 0.15)
    ma_int = max(float(momentum.get("ma_intensity_1y") or 0.0), float(momentum.get("ma_intensity_3y") or 0.0) * 0.6)
    if ma_int > 0.05:
        hl += float(adj["ma_intensity_penalty"]) * min(1.0, ma_int / 0.30)
    if reinvestment.get("cycle_peak"):
        hl += float(adj["cycle_peak_penalty"])
    if "high_leverage" in (reinvestment.get("flags") or ()):
        hl += float(adj["high_leverage_penalty"])

    hl_lo, hl_hi = float(scfg["half_life_bounds"][0]), float(scfg["half_life_bounds"][1])
    half_life = _clamp(hl, hl_lo, hl_hi)

    # 3. Exponential excess-growth decay toward long_run_anchor
    anchor = float(scale["long_run_anchor"])
    excess0 = y1_start - anchor
    decay_per_yr = 0.5 ** (1.0 / half_life)
    path: List[float] = []
    for yr in range(horizon):
        g_t = anchor + excess0 * (decay_per_yr ** yr)
        path.append(g_t)

    def _compound(rates: Sequence[float]) -> Optional[float]:
        if not rates:
            return None
        prod = 1.0
        for r in rates:
            prod *= max(0.05, 1.0 + r)
        return prod ** (1.0 / len(rates)) - 1.0

    cagr_2y = _compound(path[:2])
    cagr_3y = _compound(path[:3])
    cagr_5y = _compound(path[:5])

    # 4. Empirical uncertainty band (half-width around P50 for P25 / P75)
    bw = scfg["band_half_width"]
    half_w = float(bw["base"])
    if rvol is not None:
        half_w += float(bw["per_rev_vol"]) * min(0.40, rvol)
    half_w += float(bw["per_ma_intensity"]) * min(0.50, ma_int)
    if reinvestment.get("cycle_peak"):
        half_w += float(bw["cycle_peak_add"])
    if size_alpha < 0.25:
        half_w += float(bw["small_size_add"]) * (1.0 - size_alpha / 0.25)
    half_w = _clamp(half_w, float(bw["min_width"]), float(bw["max_width"]))

    t_lo, t_hi = float(scfg["terminal_bounds"][0]), float(scfg["terminal_bounds"][1])
    y5 = path[-1] if path else anchor
    terminal_hint = _clamp(0.65 * anchor + 0.35 * y5, t_lo, t_hi)

    return {
        "y1": path[0] if len(path) >= 1 else None,
        "y2": path[1] if len(path) >= 2 else None,
        "path_a1_a5": path,
        "cagr_2y": cagr_2y,
        "cagr_3y": cagr_3y,
        "cagr_5y_p50": cagr_5y,
        "cagr_5y_p25": (cagr_5y - half_w) if cagr_5y is not None else None,
        "cagr_5y_p75": (cagr_5y + half_w) if cagr_5y is not None else None,
        "band_half_width": half_w,
        "half_life_years": round(half_life, 2),
        "long_run_anchor": anchor,
        "terminal_hint": terminal_hint,
        "effective_weights": eff_weights,
        "size_alpha": round(size_alpha, 3),
    }


# ---------------------------------------------------------------------------
# 5. Unified Entry Point & Flat Feature Vector (for Study 3.1 & Live DEEP)
# ---------------------------------------------------------------------------

def make_peer_point(
    cik: str,
    sic4: str,
    history: Dict[int, AnnualRecord],
    fy: int,
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[PeerPoint]:
    """Build a compact `PeerPoint` for fiscal year `fy` from a company's annual history."""
    rec = history.get(fy)
    if rec is None or rec.revenue <= 0:
        return None
    ff48 = ff48_of(sic4)
    fp = _economic_footprint(history, fy)
    arch = classify_economic_archetype(fp, ff48=ff48, sic4=sic4, cfg=cfg)["archetype"]

    def _cagr(n: int) -> Optional[float]:
        prev = history.get(fy - n)
        if prev and prev.revenue > 0:
            return _clamp((rec.revenue / prev.revenue) ** (1.0 / n) - 1.0, -0.60, 2.0)
        return None

    return PeerPoint(
        cik=cik,
        sic4=str(sic4 or ""),
        ff48=ff48,
        revenue=rec.revenue,
        archetype=arch,
        gross_margin=fp["gross_margin"],
        capex_to_rev=fp["capex_to_rev"],
        rnd_to_rev=fp["rnd_to_rev"],
        asset_turnover=fp["asset_turnover"],
        rev_vol_5y=fp["rev_vol_5y"],
        g1=_cagr(1),
        g3=_cagr(3),
        g5=_cagr(5),
        operating_margin=rec.operating_margin,
        fcf_sbc_margin=rec.fcf_sbc_margin,
    )


def evaluate_company_growth(
    cik: str,
    sic4: str,
    history: Dict[int, AnnualRecord],
    fy: int,
    universe_peers: Sequence[PeerPoint],
    gdp_ctx: Optional[Dict[str, Optional[float]]] = None,
    quarterly: Optional[Dict[str, Optional[float]]] = None,
    non_us_revenue_share: Optional[float] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Run all 4 blocks end-to-end for one company at fiscal year `fy`."""
    rec = history.get(fy)
    if rec is None or rec.revenue <= 0:
        return None
    c = cfg or load_config()
    ff48 = ff48_of(sic4)
    fp = _economic_footprint(history, fy)
    eco = classify_economic_archetype(fp, ff48=ff48, sic4=sic4, cfg=c)
    target_pt = make_peer_point(cik, sic4, history, fy, cfg=c)
    if target_pt is None:
        return None
    peers = build_economic_peers(target_pt, universe_peers, non_us_revenue_share=non_us_revenue_share, cfg=c)
    momentum = compute_momentum_features(history, fy, gdp_ctx=gdp_ctx, quarterly=quarterly, cfg=c)
    reinvestment = compute_reinvestment_features(history, fy, archetype=eco["archetype"], cfg=c)
    years_hist = sum(1 for y in history if y <= fy)
    scale = compute_scale_features(rec.revenue, gdp_ctx=gdp_ctx, peers=peers, years_history=years_hist, cfg=c)
    trajectory = project_growth_trajectory(
        eco["archetype"], momentum, reinvestment, scale, peers=peers, horizon=5, cfg=c
    )
    return {
        "cik": cik,
        "fy": fy,
        "sic4": str(sic4 or ""),
        "ff48": ff48,
        "config_version": c["version"],
        "economic_model": eco,
        "peers": peers,
        "momentum": momentum,
        "reinvestment": reinvestment,
        "scale": scale,
        "trajectory": trajectory,
    }


def extract_feature_vector(evaluation: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten `evaluate_company_growth()` output into a clean tabular row for Study 3.1."""
    eco = evaluation["economic_model"]
    peers = evaluation["peers"]
    mom = evaluation["momentum"]
    rei = evaluation["reinvestment"]
    sc = evaluation["scale"]
    tr = evaluation["trajectory"]
    return {
        "cik": evaluation["cik"],
        "fy": evaluation["fy"],
        "sic4": evaluation["sic4"],
        "ff48": evaluation["ff48"],
        "archetype": eco["archetype"],
        # Block 1: Economic peers & reliability
        "peer_count": peers["peer_count"],
        "peer_median_g1": peers["peer_median_g1"],
        "peer_median_g3": peers["peer_median_g3"],
        "peer_median_g5": peers["peer_median_g5"],
        "peer_median_op_margin": peers.get("peer_median_op_margin"),
        "peer_median_fcf_sbc_margin": peers.get("peer_median_fcf_sbc_margin"),
        "peer_rev_vol": peers["peer_rev_vol"],
        "company_vs_peer_g1": peers["company_vs_peer_g1"],
        "company_vs_peer_g3": peers["company_vs_peer_g3"],
        "sec_sector_reliable": 1 if sc["sec_sector_reliable"] else 0,
        "sec_sector_share": sc["sec_sector_share"],
        # Block 2: Clean momentum & M&A
        "g1": mom["g1"],
        "g2": mom["g2"],
        "g3": mom["g3"],
        "g5": mom["g5"],
        "accel_1v3": mom["accel_1v3"],
        "rev_vol_5y": mom["rev_vol_5y"],
        "positive_years_share_5y": mom["positive_years_share_5y"],
        "rev_to_5y_peak": mom["rev_to_5y_peak"],
        "recent_2q_yoy": mom["recent_2q_yoy"],
        "recent_momentum_delta": mom["recent_momentum_delta"],
        "acq_1y_to_rev": mom["acq_1y_to_rev"],
        "acq_3y_to_rev": mom["acq_3y_to_rev"],
        "goodwill_jump_3y_to_rev": mom["goodwill_jump_3y_to_rev"],
        "ma_intensity_1y": mom["ma_intensity_1y"],
        "ma_intensity_3y": mom["ma_intensity_3y"],
        "estimated_organic_g1": mom["estimated_organic_g1"],
        "deferred_rev_spread": mom["deferred_rev_spread"],
        "receivables_spread": mom["receivables_spread"],
        "inventory_spread": mom["inventory_spread"],
        "g1_vs_gdp": mom["g1_vs_gdp"],
        "g3_vs_gdp": mom["g3_vs_gdp"],
        "momentum_growth": mom["momentum_growth"],
        # Block 3: Reinvestment & cycle
        "gross_margin": rei["gross_margin"],
        "operating_margin": rei["operating_margin"],
        "nopat_margin": rei.get("nopat_margin"),
        "fcf_margin": rei["fcf_margin"],
        "fcf_sbc_margin": rei.get("fcf_sbc_margin"),
        "maintenance_fcf_sbc_margin": rei.get("maintenance_fcf_sbc_margin"),
        "sbc_to_rev": rei.get("sbc_to_rev"),
        "fcf_sbc_margin_5y_med": rei.get("fcf_sbc_margin_5y_med"),
        "fcf_sbc_margin_vs_5y_med": rei.get("fcf_sbc_margin_vs_5y_med"),
        "fcf_sbc_margin_vol_5y": rei.get("fcf_sbc_margin_vol_5y"),
        "op_leverage_3y": rei.get("op_leverage_3y"),
        "roic": rei["roic"],
        "econ_roic": rei["econ_roic"],
        "roa": rei["roa"],
        "asset_turnover": rei["asset_turnover"],
        "capex_to_rev": rei["capex_to_rev"],
        "capex_to_da": rei["capex_to_da"],
        "net_capex_to_rev": rei["net_capex_to_rev"],
        "rnd_to_rev": rei["rnd_to_rev"],
        "rnd_yoy": rei["rnd_yoy"],
        "organic_op_assets_g1": rei["organic_op_assets_g1"],
        "reinvestment_rate": rei["reinvestment_rate"],
        "fundamental_growth": rei["fundamental_growth"],
        "net_debt_to_ebitda": rei["net_debt_to_ebitda"],
        "dividend_payout_fcf": rei["dividend_payout_fcf"],
        "op_margin_vol_5y": rei["op_margin_vol_5y"],
        "op_margin_vs_5y_med": rei["op_margin_vs_5y_med"],
        "gross_margin_vs_5y_med": rei["gross_margin_vs_5y_med"],
        "cycle_peak": 1 if rei["cycle_peak"] else 0,
        # Block 4: Scale & pre-calibration trajectory
        "log10_revenue": sc["log10_revenue"],
        "rev_to_gdp": sc["rev_to_gdp"],
        "log_rev_to_gdp": sc["log_rev_to_gdp"],
        "rev_to_peer_median": sc["rev_to_peer_median"],
        "rev_to_peer_p90": sc["rev_to_peer_p90"],
        "rev_to_peer_leader": sc["rev_to_peer_leader"],
        "years_history": sc["years_history"],
        "scale_drag": sc["scale_drag"],
        "long_run_anchor": sc["long_run_anchor"],
        "prior_y1": tr["y1"],
        "prior_y2": tr["y2"],
        "prior_cagr_3y": tr["cagr_3y"],
        "prior_cagr_5y": tr["cagr_5y_p50"],
        "prior_half_life": tr["half_life_years"],
    }


# ---------------------------------------------------------------------------
# 6. Calibrated Out-of-Sample Quantile Inference & Live DEEP Entry Point
# ---------------------------------------------------------------------------

def solve_coherent_path(y1_hat: float, cagr5_hat: float, anchor: float) -> Dict[str, Any]:
    """Build a single smooth, monotonic A1..A5 trajectory consistent with calibrated Y1 and CAGR 5y.

    Never allows artificial inversions (e.g. A1 < CAGR5 when growing above anchor).
    Solves for decay factor `r` in `g_t = anchor + (y1 - anchor) * r^t` so 5y compounded == cagr5_hat.
    """
    a = float(_clamp(anchor, 0.015, 0.075))
    c5 = float(_clamp(cagr5_hat, -0.35, 0.60))
    y1 = float(_clamp(y1_hat, -0.40, 0.80))

    if c5 > a and y1 < c5:
        y1 = c5 + 0.35 * (c5 - a)
    elif c5 < a and y1 > c5:
        y1 = c5 - 0.35 * (a - c5)

    ex0 = y1 - a
    if abs(ex0) < 1e-4 or abs(y1 - c5) < 1e-4:
        path = [c5] * 5
        hl = None
    else:
        target_prod = (1.0 + c5) ** 5

        def _prod_for(r: float) -> float:
            p = 1.0
            for t in range(5):
                p *= max(0.05, 1.0 + a + ex0 * (r ** t))
            return p

        p_lo = _prod_for(0.05)
        p_hi = _prod_for(1.0)
        if (ex0 > 0 and target_prod <= p_lo) or (ex0 < 0 and target_prod >= p_lo):
            r_sol = 0.05
        elif (ex0 > 0 and target_prod >= p_hi) or (ex0 < 0 and target_prod <= p_hi):
            r_sol = 1.0
        else:
            lo, hi = 0.05, 1.0
            for _ in range(32):
                mid = 0.5 * (lo + hi)
                pm = _prod_for(mid)
                if (ex0 > 0 and pm < target_prod) or (ex0 < 0 and pm > target_prod):
                    lo = mid
                else:
                    hi = mid
            r_sol = 0.5 * (lo + hi)
        path = [a + ex0 * (r_sol ** t) for t in range(5)]
        hl = round(math.log(0.5) / math.log(r_sol), 2) if 0.05 <= r_sol < 0.995 else None

    def _comp(xs: Sequence[float]) -> float:
        p = 1.0
        for v in xs:
            p *= max(0.05, 1.0 + v)
        return p ** (1.0 / len(xs)) - 1.0

    term = _clamp(0.65 * a + 0.35 * path[-1], -0.01, 0.035)
    return {
        "path_a1_a5": [round(x, 4) for x in path],
        "cagr_2y": round(_comp(path[:2]), 4),
        "cagr_3y": round(_comp(path[:3]), 4),
        "cagr_5y": round(_comp(path[:5]), 4),
        "half_life_years": hl,
        "terminal_hint": round(term, 4),
    }


def _size_bucket_of(rev_to_gdp: Optional[float], cfg: Dict[str, Any]) -> str:
    ew = cfg["scale_and_decay"]["engine_weights_by_size"]
    rtg = rev_to_gdp if rev_to_gdp is not None else 0.0001
    if rtg <= float(ew["small_max_rev_to_gdp"]):
        return "Small"
    if rtg >= float(ew["large_min_rev_to_gdp"]):
        return "Large"
    return "Mid"


def predict_calibrated_growth(
    evaluation: Dict[str, Any],
    gdp_ctx: Optional[Dict[str, Optional[float]]] = None,
    recent_2q_yoy: Optional[float] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run the empirically calibrated excess-over-GDP quantile model on an `evaluate_company_growth()` dict.

    Returns coherent `path_a1_a5`, `cagr_2y`, `cagr_3y`, `cagr_5y` (`p25`/`p50`/`p75`),
    `half_life_years`, `terminal_hint`, `size_bucket`, `archetype`, and all economic diagnostics.
    Falls back cleanly to the structural trajectory if calibrated coefficients are absent.
    """
    c = cfg or load_config()
    cal_cfg = c.get("calibrated_quantile_model") or {}
    horizons = cal_cfg.get("horizons") or {}
    eco = evaluation["economic_model"]
    peers = evaluation["peers"]
    mom = evaluation["momentum"]
    rei = evaluation["reinvestment"]
    sc = evaluation["scale"]
    tr = evaluation["trajectory"]
    size_bucket = _size_bucket_of(sc.get("rev_to_gdp"), c)

    gdp = gdp_ctx or {}
    def_gdp = float(c["macro_anchor"]["default_nominal_gdp_growth"])
    gdp_g1 = gdp["gdp_g1"] if gdp.get("gdp_g1") is not None else def_gdp
    gdp_g5 = gdp["gdp_g5"] if gdp.get("gdp_g5") is not None else def_gdp
    tw = float(cal_cfg.get("gdp_anchor_trail_weight", 0.45))
    b_lo, b_hi = cal_cfg.get("gdp_anchor_bounds", [0.035, 0.055])
    gdp_anchor_pit = _clamp(tw * gdp_g5 + (1.0 - tw) * def_gdp, float(b_lo), float(b_hi))

    if "y1" not in horizons or "cagr5" not in horizons:
        return {
            "source": "structural_prior",
            "model_version": c["version"],
            "archetype": eco["archetype"],
            "archetype_label": eco["label"],
            "size_bucket": size_bucket,
            "peer_mode": peers["mode"],
            "peer_count": peers["peer_count"],
            "peer_median_g5": peers.get("peer_median_g5"),
            "peer_median_op_margin": peers.get("peer_median_op_margin"),
            "peer_median_fcf_sbc_margin": peers.get("peer_median_fcf_sbc_margin"),
            "sec_sector_reliable": sc["sec_sector_reliable"],
            "sec_sector_reasons": (peers.get("sec_sector_reliability") or {}).get("reasons") or [],
            "y1_p50": tr["y1"],
            "cagr_2y": tr["cagr_2y"],
            "cagr_3y": tr["cagr_3y"],
            "cagr_5y_p25": tr["cagr_5y_p25"],
            "cagr_5y_p50": tr["cagr_5y_p50"],
            "cagr_5y_p75": tr["cagr_5y_p75"],
            "path_a1_a5": tr["path_a1_a5"],
            "half_life_years": tr["half_life_years"],
            "terminal_hint": tr["terminal_hint"],
            "long_run_anchor": sc["long_run_anchor"],
            "scale_drag": sc["scale_drag"],
            "estimated_organic_g1": mom.get("estimated_organic_g1"),
            "recent_2q_yoy": recent_2q_yoy,
            "fundamental_growth": rei.get("fundamental_growth"),
            "fcf_sbc_margin_now": rei.get("fcf_sbc_margin"),
            "maintenance_fcf_sbc_margin": rei.get("maintenance_fcf_sbc_margin"),
            "fcf_sbc_margin_5y_med": rei.get("fcf_sbc_margin_5y_med"),
            "margin_5y_p25": None,
            "margin_5y_p50": None,
            "margin_5y_p75": None,
            "margin_terminal": None,
            "margin_terminal_bear": None,
            "margin_terminal_bull": None,
            "steady_state_margin": None,
            "cycle_peak": bool(rei.get("cycle_peak")),
            "flags": list(mom.get("flags") or ()) + list(rei.get("flags") or ()),
        }

    # Build enriched non-collinear feature map matching Step 3.1 / 3B.1 calibration
    vec = extract_feature_vector(evaluation)
    org_g1 = vec["estimated_organic_g1"] if vec["estimated_organic_g1"] is not None else vec["g1"]
    org_vs_gdp = (org_g1 - gdp_g1) if org_g1 is not None else None
    sc_drag = vec["scale_drag"] if vec["scale_drag"] is not None else 0.5
    arch = str(vec["archetype"])
    vec["organic_g1_vs_gdp"] = org_vs_gdp
    vec["hi_growth_hinge"] = max(0.0, org_g1 - 0.25) if org_g1 is not None else 0.0
    vec["ix_sw_x_org_g1"] = (org_vs_gdp or 0.0) if arch == "SOFTWARE_DIGITAL" else 0.0
    vec["ix_ph_x_org_g1"] = (org_vs_gdp or 0.0) if arch == "IP_PHARMA_RND" else 0.0
    vec["ix_scale_x_org_g1"] = (org_vs_gdp or 0.0) * sc_drag

    # Margin & growth-reinvestment derived features (exact match with growth_study._enrich_features_and_gdp)
    gm_v = vec.get("gross_margin")
    fs_v = vec.get("fcf_sbc_margin")
    maint_v = vec.get("maintenance_fcf_sbc_margin")
    peer_fs = vec.get("peer_median_fcf_sbc_margin")
    nopat_m = vec.get("nopat_margin")
    roic_v = vec.get("econ_roic")
    vec["ix_gm_x_org_g1"] = (gm_v * org_vs_gdp) if (gm_v is not None and org_vs_gdp is not None) else 0.0
    vec["expansion_capex_gap"] = _clamp(maint_v - fs_v, -0.30, 0.40) if (maint_v is not None and fs_v is not None) else 0.0
    vec["margin_vs_peer_fcf"] = _clamp(fs_v - peer_fs, -0.60, 0.60) if (fs_v is not None and peer_fs is not None) else None
    eff_roic = _clamp(roic_v if roic_v is not None else 0.15, 0.08, 0.60)
    # GAAP operating_income (and NOPAT) already deducts SBC -> never double-subtract SBC!
    steady_m_ref = _clamp(nopat_m * (1.0 - 0.035 / eff_roic), -0.35, 0.55) if nopat_m is not None else None
    vec["steady_state_margin"] = steady_m_ref
    vec["steady_state_margin_gap"] = (
        _clamp(steady_m_ref - fs_v, -0.50, 0.50) if (steady_m_ref is not None and fs_v is not None) else None
    )

    def _build_x(hspec: Dict[str, Any]) -> List[float]:
        fnames = hspec["feature_names"]
        nstats = hspec["num_stats"]
        x: List[float] = []
        for fn in fnames:
            if fn.startswith("arch:"):
                x.append(1.0 if arch == fn.split(":", 1)[1] else 0.0)
            else:
                med, std = nstats[fn]
                raw = vec.get(fn)
                val = float(raw) if (raw is not None and math.isfinite(float(raw))) else float(med)
                x.append(_clamp((val - float(med)) / max(float(std), 1e-6), -4.0, 4.0))
        return x

    def _score_horizon(hspec: Dict[str, Any]) -> Tuple[float, float, float]:
        x = _build_x(hspec)
        ms = (hspec.get("by_size") or {}).get(size_bucket) or hspec["global"]

        def _dot(qspec: Dict[str, Any]) -> float:
            return float(qspec["intercept"]) + sum(xi * float(ci) for xi, ci in zip(x, qspec["coef"])) + gdp_anchor_pit

        q50 = _dot(ms["p50"])
        q25 = min(_dot(ms["p25"]), q50)
        q75 = max(_dot(ms["p75"]), q50)
        return q25, q50, q75

    def _score_margin_horizon(mspec: Dict[str, Any]) -> Tuple[float, float, float]:
        x = _build_x(mspec)
        ms = (mspec.get("by_archetype") or {}).get(arch) or mspec["global"]

        def _dot_m(qspec: Dict[str, Any]) -> float:
            return float(qspec["intercept"]) + sum(xi * float(ci) for xi, ci in zip(x, qspec["coef"]))

        q50 = _clamp(_dot_m(ms["p50"]), -0.35, 0.55)
        q25 = _clamp(min(_dot_m(ms["p25"]), q50), -0.35, 0.55)
        q75 = _clamp(max(_dot_m(ms["p75"]), q50), -0.35, 0.55)
        return q25, q50, q75

    y1_25, y1_50, y1_75 = _score_horizon(horizons["y1"])
    c5_25, c5_50, c5_75 = _score_horizon(horizons["cagr5"])

    q_w = float(cal_cfg.get("quarterly_y1_weight", 0.30))
    if recent_2q_yoy is not None and math.isfinite(float(recent_2q_yoy)):
        q2_clamped = _clamp(float(recent_2q_yoy), -0.35, 0.80)
        y1_eff = (1.0 - q_w) * y1_50 + q_w * q2_clamped
    else:
        y1_eff = y1_50

    anchor = sc["long_run_anchor"] if sc.get("long_run_anchor") is not None else gdp_anchor_pit
    coh = solve_coherent_path(y1_eff, c5_50, anchor)
    coh_bear = solve_coherent_path(min(y1_25, c5_25), c5_25, anchor)
    coh_bull = solve_coherent_path(max(y1_75, c5_75), c5_75, anchor)

    # Calibrated Year-5 (FCF - SBC) margin + growth-linked steady-state terminal margin (Year 10)
    m5_25 = m5_50 = m5_75 = None
    mt_bear = mt_base = mt_bull = None
    if "margin_5y" in horizons and fs_v is not None:
        m5_25, m5_50, m5_75 = _score_margin_horizon(horizons["margin_5y"])
        w_ss = _clamp(float(cal_cfg.get("terminal_margin_steady_weight", 0.35)), 0.0, 1.0)

        def _steady_at(g_term: float) -> Optional[float]:
            if nopat_m is None:
                return None
            return _clamp(nopat_m * (1.0 - max(0.0, g_term) / eff_roic), -0.35, 0.55)

        ss_base = _steady_at(coh["terminal_hint"])
        ss_bear = _steady_at(coh_bear["terminal_hint"])
        ss_bull = _steady_at(coh_bull["terminal_hint"])
        mt_base = ((1.0 - w_ss) * m5_50 + w_ss * ss_base) if ss_base is not None else m5_50
        mt_bear = min(((1.0 - w_ss) * m5_25 + w_ss * ss_bear) if ss_bear is not None else m5_25, mt_base)
        mt_bull = max(((1.0 - w_ss) * m5_75 + w_ss * ss_bull) if ss_bull is not None else m5_75, mt_base)

    return {
        "source": "calibrated_quantile_v1",
        "model_version": c["version"],
        "archetype": eco["archetype"],
        "archetype_label": eco["label"],
        "size_bucket": size_bucket,
        "peer_mode": peers["mode"],
        "peer_count": peers["peer_count"],
        "peer_median_g3": peers.get("peer_median_g3"),
        "peer_median_g5": peers.get("peer_median_g5"),
        "peer_median_gm": peers.get("peer_median_gm"),
        "peer_median_op_margin": peers.get("peer_median_op_margin"),
        "peer_median_fcf_sbc_margin": peers.get("peer_median_fcf_sbc_margin"),
        "sec_sector_reliable": sc["sec_sector_reliable"],
        "sec_sector_reasons": (peers.get("sec_sector_reliability") or {}).get("reasons") or [],
        "y1_p50": coh["path_a1_a5"][0],
        "y1_model_raw": round(y1_50, 4),
        "cagr_2y": coh["cagr_2y"],
        "cagr_3y": coh["cagr_3y"],
        "cagr_5y_p25": round(c5_25, 4),
        "cagr_5y_p50": round(c5_50, 4),
        "cagr_5y_p75": round(c5_75, 4),
        "path_a1_a5": coh["path_a1_a5"],
        "half_life_years": coh["half_life_years"],
        "terminal_hint": coh["terminal_hint"],
        "terminal_bear": coh_bear["terminal_hint"],
        "terminal_bull": coh_bull["terminal_hint"],
        "long_run_anchor": round(anchor, 4),
        "gdp_anchor_pit": round(gdp_anchor_pit, 4),
        "scale_drag": round(float(sc["scale_drag"]), 3),
        "rev_to_gdp": sc.get("rev_to_gdp"),
        "rev_to_peer_p90": sc.get("rev_to_peer_p90"),
        "estimated_organic_g1": mom.get("estimated_organic_g1"),
        "recent_2q_yoy": recent_2q_yoy,
        "fundamental_growth": rei.get("fundamental_growth"),
        "econ_roic": rei.get("econ_roic"),
        "reinvestment_rate": rei.get("reinvestment_rate"),
        "fcf_sbc_margin_now": round(fs_v, 4) if fs_v is not None else None,
        "maintenance_fcf_sbc_margin": round(maint_v, 4) if maint_v is not None else None,
        "fcf_sbc_margin_5y_med": rei.get("fcf_sbc_margin_5y_med"),
        "steady_state_margin": round(steady_m_ref, 4) if steady_m_ref is not None else None,
        "margin_5y_p25": round(m5_25, 4) if m5_25 is not None else None,
        "margin_5y_p50": round(m5_50, 4) if m5_50 is not None else None,
        "margin_5y_p75": round(m5_75, 4) if m5_75 is not None else None,
        "margin_terminal_bear": round(mt_bear, 4) if mt_bear is not None else None,
        "margin_terminal": round(mt_base, 4) if mt_base is not None else None,
        "margin_terminal_bull": round(mt_bull, 4) if mt_bull is not None else None,
        "cycle_peak": bool(rei.get("cycle_peak")),
        "flags": list(mom.get("flags") or ()) + list(rei.get("flags") or ()),
    }


_PEER_UNIVERSE_CACHE: Dict[str, List[PeerPoint]] = {}
_PEER_ZIP_POOL: Dict[str, Any] = {}


def _peer_worker(args) -> Optional[Dict[str, Any]]:
    import zipfile

    zip_path, cik, sic4, concept_tags, cutoff, min_rev = args
    z = _PEER_ZIP_POOL.get(zip_path)
    if z is None:
        z = zipfile.ZipFile(zip_path)
        _PEER_ZIP_POOL[zip_path] = z
    try:
        raw = json.loads(z.read(f"CIK{cik}.json"))
    except (KeyError, ValueError, OSError):
        return None
    hist = extract_annual_history_from_usgaap(raw.get("facts") or {}, cutoff, concept_tags)
    if not hist:
        return None
    fy = max(hist)
    pt = make_peer_point(cik, sic4, hist, fy)
    if pt is None or pt.revenue < min_rev:
        return None
    return {
        "cik": pt.cik, "sic4": pt.sic4, "ff48": pt.ff48, "revenue": round(pt.revenue, 1),
        "archetype": pt.archetype,
        "gross_margin": round(pt.gross_margin, 4) if pt.gross_margin is not None else None,
        "capex_to_rev": round(pt.capex_to_rev, 4) if pt.capex_to_rev is not None else None,
        "rnd_to_rev": round(pt.rnd_to_rev, 4) if pt.rnd_to_rev is not None else None,
        "asset_turnover": round(pt.asset_turnover, 4) if pt.asset_turnover is not None else None,
        "rev_vol_5y": round(pt.rev_vol_5y, 4) if pt.rev_vol_5y is not None else None,
        "g1": round(pt.g1, 4) if pt.g1 is not None else None,
        "g3": round(pt.g3, 4) if pt.g3 is not None else None,
        "g5": round(pt.g5, 4) if pt.g5 is not None else None,
        "operating_margin": round(pt.operating_margin, 4) if pt.operating_margin is not None else None,
        "fcf_sbc_margin": round(pt.fcf_sbc_margin, 4) if pt.fcf_sbc_margin is not None else None,
    }


def load_economic_peer_universe(cutoff: str, workers: int = 6, min_revenue_usd: float = 50e6) -> List[PeerPoint]:
    """Load (or build & cache per cutoff) compact point-in-time `PeerPoint` universe for live DEEP."""
    if cutoff in _PEER_UNIVERSE_CACHE:
        return _PEER_UNIVERSE_CACHE[cutoff]
    from src.deep.collect import cache_dir
    from src.screening.config.settings import settings

    dest = cache_dir() / f"growth_peers_v3_{cutoff}.json"   # v3: fiscal_year_of for 52/53-week years
    if dest.is_file():
        try:
            raw_list = json.loads(dest.read_text(encoding="utf-8"))
            pts = [PeerPoint(**r) for r in raw_list]
            _PEER_UNIVERSE_CACHE[cutoff] = pts
            return pts
        except Exception:
            pass

    sic_path = settings.DATA_DIR / "sec_edgar" / "sic_codes.json"
    if not (settings.FACTS_ZIP_PATH.is_file() and sic_path.is_file()):
        return []

    from concurrent.futures import ProcessPoolExecutor
    import zipfile
    from src.financials.config import load_config as load_fin_cfg

    fin_cfg = load_fin_cfg().concepts
    concept_tags = {
        k: list(spec.tags.get("us-gaap") or ()) + list(spec.tags.get("ifrs-full") or ())
        for k, spec in fin_cfg.items()
    }
    sic_map = json.loads(sic_path.read_text(encoding="utf-8"))
    zip_path = str(settings.FACTS_ZIP_PATH)
    with zipfile.ZipFile(zip_path) as z:
        avail = set(z.namelist())

    fin_ff = {"Banks", "Insur", "Fin", "RlEst"}
    tasks = [
        (zip_path, cik, str(info.get("sic") or ""), concept_tags, cutoff, min_revenue_usd)
        for cik, info in sic_map.items()
        if f"CIK{cik}.json" in avail and ff48_of(info.get("sic")) not in fin_ff
    ]
    rows: List[Dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_peer_worker, tasks, chunksize=150):
            if res is not None:
                rows.append(res)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
    pts = [PeerPoint(**r) for r in rows]
    _PEER_UNIVERSE_CACHE[cutoff] = pts
    return pts


def evaluate_live_company(
    cik: str,
    sic4: str,
    cf: Any,
    cutoff: str,
    sigs: Optional[Sequence[Any]] = None,
    online: bool = False,
    peers: Optional[Sequence[PeerPoint]] = None,
    gdp_map: Optional[Dict[int, float]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Single live DEEP entry point: extracts annual + quarterly data from `cf`, runs all 4 blocks
    and returns the calibrated growth prediction (works identically with or without LLM)."""
    hist = extract_annual_history_from_facts(cf, cutoff)
    if not hist:
        return None
    fy = max(hist)
    from src.macro.fetch import nominal_gdp_by_year, nominal_gdp_context

    gmap = gdp_map if gdp_map is not None else nominal_gdp_by_year(cutoff, online=online)
    gdp_ctx = nominal_gdp_context(fy, cutoff, gdp_by_year=gmap, online=False)
    qmom = extract_quarterly_momentum_from_facts(cf)
    non_us = non_us_revenue_share_from_signals(sigs or ())
    peer_list = list(peers) if peers is not None else load_economic_peer_universe(cutoff)
    ev = evaluate_company_growth(
        cik, sic4, hist, fy, peer_list,
        gdp_ctx=gdp_ctx, quarterly=qmom, non_us_revenue_share=non_us, cfg=cfg,
    )
    if ev is None:
        return None
    return predict_calibrated_growth(ev, gdp_ctx=gdp_ctx, recent_2q_yoy=qmom.get("recent_2q_yoy"), cfg=cfg)
