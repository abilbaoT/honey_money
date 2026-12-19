"""Weekly point-in-time data engine for `federales study compare`.

Extracts SEC fundamentals from `companyfacts.zip` only when a company files a new 10-K/10-Q
(or experiences a corporate split), caches the compact snapshots, and recomputes price-dependent
FAST metrics, cross-sectional percentiles and 40-week SMAs every Friday closure.

Delisted companies (present in `companyfacts.zip`, absent from Yahoo Finance) are evaluated at
each 10-K using `dei:EntityPublicFloat` as estimated market cap against the exact peer and yield
distributions of the Friday the 10-K was filed, producing both:
- Set 1 (primary): simulated FAST (`>= 90` / `>= 85`) + `DEEP --no-llm` candidates.
- Set 2 (informative): quality-only (`mandate + covered + quality >= threshold`) + `DEEP --no-llm`.
"""
import bisect
import hashlib
import json
import logging
import math
import pickle
import zipfile
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.screening.config.settings import settings
from src.monitoring.holding import publication
from src.study import panel as P
from src.study import prices as PX

logger = logging.getLogger(__name__)

# Map catalog metric names whose values scale linearly with market cap or enterprise value.
_MC_RATIO_METRICS = {"shareholder_yield_ttm", "dividend_yield_ttm"}
_EV_RATIO_METRICS = {
    "normalized_maintenance_fcf_rnd_to_ev",
    "normalized_operating_income_rnd_to_ev",
    "economic_fcf_after_sbc_rnd_to_ev",
    "pre_rnd_maintenance_fcf_to_ev",
    "ebitda_to_ev",
    "fcf_after_sbc_to_ev",
    "gross_profit_to_ev",
    "growth_adjusted_sales_to_ev",
    "operating_income_to_ev",
}
_INV_EV_RATIO_METRICS = {"ev_to_gross_profit"}
_DIRECT_MARKET_METRICS = {"market_cap", "enterprise_value", "price"}


# ---------------------------------------------------------------------------
# Calendar & technical cache keys
# ---------------------------------------------------------------------------

def build_fridays(start: str, end: str, warmup_weeks: int = 0) -> Tuple[List[str], List[str]]:
    """Return `(all_fridays, study_fridays)` where `all_fridays` prepends `warmup_weeks` Fridays."""
    d0 = date.fromisoformat(start[:10])
    d1 = date.fromisoformat(end[:10])
    offset = (4 - d0.weekday()) % 7
    first = d0 + timedelta(days=offset)
    study: List[str] = []
    cur = first
    while cur <= d1:
        study.append(cur.isoformat())
        cur += timedelta(days=7)
    warm: List[str] = []
    for k in range(warmup_weeks, 0, -1):
        warm.append((first - timedelta(days=7 * k)).isoformat())
    return warm + study, study


def _add_days(d: str, days: int) -> str:
    return (date.fromisoformat(d[:10]) + timedelta(days=days)).isoformat()


def _available_date(stamp: str) -> str:
    accepted = pd.Timestamp(stamp).tz_convert("America/New_York")
    return (accepted.date() + timedelta(days=int(accepted.hour >= 16))).isoformat()


@lru_cache(maxsize=1)
def _acceptance_dates(sources: tuple) -> dict:
    by_accession = {}
    for path, _ in sources:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        for entity in snapshot["entities"].values():
            for filing in entity.get("periodic_filings_inspected", ()):
                accn = filing.get("accession")
                stamp = filing.get("acceptance_datetime")
                if accn and stamp and accn not in by_accession:
                    by_accession[accn] = _available_date(stamp)
    return by_accession


def _document_sources() -> tuple:
    return tuple((p, p.stat().st_mtime_ns) for p in sorted(settings.SEC_DIR.glob("sec_documentary_evidence_snapshot_*.json")))


def available_facts(data: dict) -> dict:
    """Keep late filings out of closing-price decisions without altering the SEC source."""
    facts = data.get("facts", {})
    dates = _acceptance_dates(_document_sources())
    adjusted = {}
    for taxonomy, concepts in facts.items():
        for concept, node in concepts.items():
            for unit, items in node.get("units", {}).items():
                for i, item in enumerate(items):
                    stamp = item.get("acceptance_datetime") or item.get("acceptanceDateTime")
                    day = _available_date(stamp) if stamp else dates.get(item.get("accn"))
                    if not day or not item.get("filed") or day <= item["filed"]:
                        continue
                    group = adjusted.setdefault(taxonomy, {})
                    if (concept, unit) not in group:
                        group[concept, unit] = list(items)
                    group[concept, unit][i] = dict(item, filed=day)
    if not adjusted:
        return data
    output = dict(facts)
    for taxonomy, changes in adjusted.items():
        output[taxonomy] = dict(facts[taxonomy])
        for (concept, unit), values in changes.items():
            node = output[taxonomy][concept]
            output[taxonomy][concept] = dict(node, units={**node["units"], unit: values})
    return dict(data, facts=output)


def _cache_tag(cfg, strategies, start, end, annual_only=False, *, profiles=None, universe=None,
               skip_deep=False, skip_delisted=False) -> str:
    from src.financials.config import load_config

    payload = dict(config=cfg, strategies=strategies, start=start, end=end, annual_only=annual_only,
                   profiles=profiles, universe=universe, skip_deep=skip_deep, skip_delisted=skip_delisted,
                   financial_version=load_config().version)
    root = Path(__file__).resolve().parents[1]
    sources = [root / "monitoring" / "holding.py"]
    payload["acceptance"] = _acceptance_dates(_document_sources())
    for folder in ("financials", "screening", "scoring", "deep"):
        sources.extend(sorted((root / folder).glob("*.py")))
    sources.extend([Path(__file__), Path(P.__file__), Path(PX.__file__), settings.FACTS_ZIP_PATH])
    sources.extend(settings.CONFIG_DIR / f"{k}.json" for k in
                   ("financial_data", "deep", "growth_model", "sectors", "industries", "industries_ff48"))
    study = settings.CACHE_DIR / "study"
    inputs = [study / "spy_close.csv", settings.CACHE_DIR / "splits_yahoo.parquet"]
    if cfg.get("prices"):
        inputs.append(study / f"prices_{cfg['prices']['cache_name']}.parquet")
    inputs.extend(sorted((settings.CACHE_DIR / "sec_xbrl" / "companies").glob("*.json")))
    return P.cache_key(payload, *sources, *inputs)[:16]


def _all_benchmarks(cfg: Dict[str, Any]) -> List[str]:
    syms = set(cfg["benchmarks"]["common"])
    syms.add(cfg["benchmarks"]["cash_etf"])
    if cfg["benchmarks"].get("cash_etf_alt"):
        syms.add(cfg["benchmarks"]["cash_etf_alt"])
    for s in cfg["strategies"]:
        if s.get("primary_benchmark"):
            syms.add(s["primary_benchmark"])
        syms.update(s.get("extra_benchmarks") or [])
    return sorted(syms)


# ---------------------------------------------------------------------------
# Fast vectorized implied return (matches src.scoring.valuation.implied_return)
# ---------------------------------------------------------------------------

def implied_return_vector(
    cash: np.ndarray,
    ev: np.ndarray,
    growth: np.ndarray,
    terminal_growth: float,
    fade_years: int,
    max_growth: float,
) -> np.ndarray:
    """Vectorized 80-step bisection identical to `src.scoring.valuation.implied_return`."""
    n = len(cash)
    out = np.full(n, np.nan, dtype=float)
    valid = np.isfinite(cash) & np.isfinite(ev) & np.isfinite(growth) & (cash > 0.0) & (ev > 0.0)
    if not valid.any():
        return out
    c_v = cash[valid]
    target = ev[valid] / c_v
    g1 = np.clip(growth[valid], 0.0, max_growth)
    m = len(g1)
    # Build unit cash-flow paths (cash_0 = 1.0)
    flows = np.empty((fade_years, m), dtype=float)
    cf = np.ones(m, dtype=float)
    denom = max(fade_years - 1, 1)
    for t in range(1, fade_years + 1):
        cf = cf * (1.0 + g1 + (terminal_growth - g1) * (t - 1) / denom)
        flows[t - 1] = cf
    t_idx = np.arange(1, fade_years + 1, dtype=float)[:, None]
    last_f = flows[-1] * (1.0 + terminal_growth)

    def pv_unit(rate: np.ndarray) -> np.ndarray:
        disc = np.power(1.0 + rate[None, :], -t_idx)
        return (flows * disc).sum(axis=0) + last_f / (rate - terminal_growth) * disc[-1]

    lo = np.full(m, terminal_growth + 1e-4, dtype=float)
    hi = np.full(m, 1.0, dtype=float)
    capped = pv_unit(hi) > target
    res = np.empty(m, dtype=float)
    res[capped] = 1.0
    active = ~capped
    if active.any():
        lo_a, hi_a, tgt_a = lo[active], hi[active], target[active]
        fl_a, lf_a = flows[:, active], last_f[active]
        for _ in range(80):
            mid = 0.5 * (lo_a + hi_a)
            disc = np.power(1.0 + mid[None, :], -t_idx)
            val = (fl_a * disc).sum(axis=0) + lf_a / (mid - terminal_growth) * disc[-1]
            above = val > tgt_a
            lo_a = np.where(above, mid, lo_a)
            hi_a = np.where(above, hi_a, mid)
        res[active] = 0.5 * (lo_a + hi_a)
    out[valid] = res
    return out


# ---------------------------------------------------------------------------
# Strategy price-input classification & snapshot extraction (worker side)
# ---------------------------------------------------------------------------

def _classify_strategy_inputs(strat: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Return `(all_specs, {input_key: kind})` where kind in {'mc_ratio','ev_ratio','mc','ev'}."""
    from src.financials.catalog import catalog
    from src.scoring.inputs import specs

    cat = catalog()
    sp = specs(strat)
    price_kinds: Dict[str, str] = {}
    for k, s in sp.items():
        m = s.get("metric")
        if not m:
            continue
        if m in _MC_RATIO_METRICS:
            price_kinds[k] = "mc_ratio"
        elif m in _EV_RATIO_METRICS:
            price_kinds[k] = "ev_ratio"
        elif m in _INV_EV_RATIO_METRICS:
            price_kinds[k] = "inv_ev_ratio"
        elif m == "market_cap":
            price_kinds[k] = "mc"
        elif m == "enterprise_value":
            price_kinds[k] = "ev"
        elif m == "price":
            price_kinds[k] = "price"
        elif m in cat and cat[m].window == "MARKET":
            raise ValueError(f"Unsupported MARKET metric {m!r} in strategy {strat.get('strategy_id')}; add to weekly.py")
    return sp, price_kinds


def _spec_no_mcap(strat: Dict[str, Any]) -> Dict[str, Any]:
    from src.scoring.inputs import specs

    hyg = dict(strat["hygiene"])
    hyg["market_cap_usd"] = [None, None]
    return {
        "hygiene": hyg,
        "mandate": strat["mandate"],
        "inputs": specs(strat),
        "recency": strat["quality"]["recency"],
        "business_model": strat["quality"]["business_model"],
    }


def _filing_events(data: Dict[str, Any], cik: str, start: str, end: str,
                   forms: set) -> Tuple[List[Tuple[str, bool]], Optional[str]]:
    """Sorted `[(event_date, is_filing)]` in `[start, end]`, plus `last_filing_date` in the whole JSON."""
    from src.financials import splits as fin_splits

    filed_dates: set = set()
    has_prior = False
    last_filed: Optional[str] = None
    facts_root = data.get("facts") or {}
    for tax in ("us-gaap", "ifrs-full", "dei"):
        for node in (facts_root.get(tax) or {}).values():
            for items in (node.get("units") or {}).values():
                for u in items:
                    if u.get("form") not in forms:
                        continue
                    fd = str(u.get("filed") or "")[:10]
                    if len(fd) != 10:
                        continue
                    if fd <= end and (last_filed is None or fd > last_filed):
                        last_filed = fd
                    if fd <= start:
                        has_prior = True
                    elif fd <= end:
                        filed_dates.add(fd)
    events: Dict[str, bool] = {}
    if has_prior:
        events[start] = True
    for fd in filed_dates:
        events[fd] = True
    for ev in fin_splits.sec_events(cik, end):
        ed = str(ev.get("effective_date") or "")[:10]
        if len(ed) == 10 and start < ed <= end and ed not in events:
            events[ed] = False
    return sorted(events.items()), last_filed


def _shares_and_expiry(c, cap: Dict[str, Any], max_fb_age: int) -> Tuple[Optional[float], Optional[str]]:
    mc = cap.get("issuer_market_cap")
    if not (mc and mc > 0):
        return None, None
    shares = float(mc)
    src = str(cap.get("calculation_source") or "").upper()
    if "DILUTED_WEIGHTED_AVERAGE" in src:
        q = (c.quarters("shares_diluted_weighted_avg") or [None])[0]
        exp = _add_days(q.end, max_fb_age) if q else None
        return shares, exp
    if "COVER" in src and c.facts.cover_classes:
        as_of = max(str(x["date"])[:10] for x in c.facts.cover_classes)
        return shares, _add_days(as_of, max_fb_age)
    return shares, None


def _snapshot_at(
    data: Dict[str, Any],
    cik: str,
    ticker: str,
    name: str,
    sic: str,
    event_date: str,
    is_filing: bool,
    strat_specs: Dict[str, Dict[str, Any]],
    price_kinds: Dict[str, Dict[str, str]],
    max_fb_age: int,
    forced_mcap: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    from src.deep import run as deep_run, signals as S
    from src.financials.catalog import Company
    from src.financials.facts import extract
    from src.financials.metrics import capitalization
    from src.screening.filter import decide
    from src.screening.sectors import industry_of

    facts = extract(data, event_date, cik)
    if not facts.has_data:
        return None
    c1 = Company(facts, {"price": 1.0, "price_effective_at": event_date, "classes_included": [ticker]}, ticker, event_date)
    cap = capitalization(c1)
    shares, shares_exp = _shares_and_expiry(c1, cap, max_fb_age)
    if shares is None:
        if forced_mcap is None or forced_mcap <= 0:
            return None
        # Fallback for delisted companies lacking cover shares: probe directly at forced_mcap with unit shares
        shares = 1.0
        shares_exp = None
    nd_v = c1.get("net_debt")
    nd = float(nd_v.value) if nd_v.ok else None
    nd_status = nd_v.status

    # Probe at a strictly positive EV so catalog ratio numerators are extracted without duplicating formulas.
    probe_price = max(1.0, ((abs(nd) * 2.0 if nd is not None else 0.0) + 1e9) / shares)
    mc_probe = shares * probe_price
    ev_probe = (mc_probe + nd) if nd is not None else None
    c_probe = Company(
        facts,
        {"price": probe_price, "price_effective_at": event_date, "classes_included": [ticker]},
        ticker,
        event_date,
    )
    if forced_mcap is not None and not (cap.get("issuer_market_cap") and cap["issuer_market_cap"] > 0):
        c_probe.market["_cap"] = {
            "issuer_market_cap": mc_probe,
            "issuer_total_shares": shares,
            "market_cap_reconciliation_status": "FORCED_PUBLIC_FLOAT",
            "calculation_source": "FORCED_PUBLIC_FLOAT",
            "fallback_note": "EntityPublicFloat",
        }

    strats_out: Dict[str, Any] = {}
    for skey, spec in strat_specs.items():
        d = decide(c_probe, sic, spec, name)
        if not d["universe"]:
            continue
        pk = price_kinds[skey]
        static_in: Dict[str, Tuple[Any, str]] = {}
        price_nums: Dict[str, Tuple[Optional[float], str]] = {}
        for ik, (val, st, _note) in d["inputs"].items():
            kind = pk.get(ik)
            if kind is None:
                static_in[ik] = (val, st)
            elif kind == "mc_ratio":
                price_nums[ik] = (float(val) * mc_probe if val is not None else None, st)
            elif kind == "ev_ratio":
                price_nums[ik] = (float(val) * ev_probe if (val is not None and ev_probe is not None) else None, st)
            elif kind == "inv_ev_ratio":
                # val = ev_probe / denom -> store denom = ev_probe / val
                price_nums[ik] = (ev_probe / float(val) if (val is not None and float(val) != 0 and ev_probe is not None) else None, st)
        strats_out[skey] = {
            "passed": bool(d["passed"]),
            "failure_type": d.get("failure_type"),
            "reasons": d.get("reasons", []),
            "soft": d.get("soft") or [],
            "classification": d["classification"],
            "static": static_in,
            "nums": price_nums,
        }
    if not strats_out:
        return None
    ind = S.industry_row({}, facts)
    ind["sic4"] = str(sic or "")
    ind["ff48"] = deep_run.ff48_of(sic)
    ind["ff12"] = industry_of(sic)
    return {
        "d": event_date,
        "filing": is_filing,
        "publication": publication(facts),
        "end": facts.latest_period_end,
        "sh": shares,
        "sh_exp": shares_exp,
        "nd": nd,
        "nd_st": nd_status,
        "ind": ind,
        "st": strats_out,
    }


def materialize_inputs(snap: Dict[str, Any], skey: str, price: float,
                       price_kinds: Dict[str, str], forced_mcap: Optional[float] = None) -> Tuple[float, Dict[str, Tuple[Any, str, str]]]:
    """Plug a Friday traded `price` (or `forced_mcap`) into a cached snapshot. Returns `(market_cap, inputs)`."""
    from src.financials.catalog import NOT_COMPUTABLE, OK

    ss = snap["st"][skey]
    mc = float(forced_mcap) if forced_mcap is not None else float(snap["sh"] * price)
    nd = snap["nd"]
    ev = (mc + nd) if nd is not None else None
    out: Dict[str, Tuple[Any, str, str]] = {k: (v, st, "") for k, (v, st) in ss["static"].items()}
    nums = ss["nums"]
    for ik, kind in price_kinds.items():
        if kind == "mc":
            out[ik] = (mc, OK, "") if mc > 0 else (None, NOT_COMPUTABLE, "")
        elif kind == "ev":
            out[ik] = (ev, OK, "") if ev is not None else (None, snap["nd_st"], "")
        elif kind == "price":
            out[ik] = (float(price), OK, "") if price > 0 else (None, NOT_COMPUTABLE, "")
        elif kind == "mc_ratio":
            num, st = nums.get(ik, (None, NOT_COMPUTABLE))
            out[ik] = (num / mc, OK, "") if (num is not None and mc > 0) else (None, st, "")
        elif kind == "ev_ratio":
            num, st = nums.get(ik, (None, NOT_COMPUTABLE))
            if num is None:
                out[ik] = (None, st, "")
            elif ev is None:
                out[ik] = (None, snap["nd_st"], "")
            elif ev <= 0:
                out[ik] = (None, NOT_COMPUTABLE, "enterprise value <= 0")
            else:
                out[ik] = (num / ev, OK, "")
        elif kind == "inv_ev_ratio":
            denom, st = nums.get(ik, (None, NOT_COMPUTABLE))
            if denom is None or denom <= 0:
                out[ik] = (None, st, "")
            elif ev is None:
                out[ik] = (None, snap["nd_st"], "")
            elif ev <= 0:
                out[ik] = (None, NOT_COMPUTABLE, "enterprise value <= 0")
            else:
                out[ik] = (ev / denom, OK, "")
    return mc, out


def _extract_listed_chunk(args) -> List[Dict[str, Any]]:
    from src.financials.config import param

    if len(args) == 6:
        chunk, strat_specs, price_kinds, start, end, annual_only = args
    else:
        chunk, strat_specs, price_kinds, start, end = args
        annual_only = False
    forms = set(param("annual_report_forms")) if annual_only else (set(param("annual_report_forms")) | set(param("interim_report_forms")))
    max_fb_age = int(param("fallback_market_cap_max_age_days"))
    out: List[Dict[str, Any]] = []
    for t in chunk:
        try:
            data = P._load(t["cik"])
            if data is None:
                continue
            data = available_facts(data)
            events, last_filed = _filing_events(data, t["cik"], start, end, forms)
            if not events:
                continue
            snaps = []
            for ev_date, is_filing in events:
                s = _snapshot_at(data, t["cik"], t["ticker"], t["name"], t["sic"],
                                 ev_date, is_filing, strat_specs, price_kinds, max_fb_age)
                if s is not None:
                    snaps.append(s)
            if snaps:
                out.append({
                    "cik": t["cik"],
                    "ticker": t["ticker"],
                    "name": t["name"],
                    "sic": t["sic"],
                    "last_filed": last_filed,
                    "snaps": snaps,
                })
        except Exception as e:
            logging.getLogger(__name__).warning(f"weekly extract {t['ticker']}: {type(e).__name__}: {e}")
    return out


def _extract_delisted_chunk(args) -> List[Dict[str, Any]]:
    from src.financials.catalog import Company
    from src.financials.config import param
    from src.financials.facts import extract

    chunk, strat_specs, price_kinds, start, end, max_float_age, scales_items = args
    max_fb_age = int(param("fallback_market_cap_max_age_days"))
    forms = set(param("annual_report_forms")) | set(param("interim_report_forms"))
    sc_dates = [x[0] for x in scales_items]
    sc_vals = [x[1] for x in scales_items]

    def scale_of(d: str) -> float:
        i = max(0, bisect.bisect_right(sc_dates, d[:10]) - 1)
        return sc_vals[i]

    out: List[Dict[str, Any]] = []
    for t in chunk:
        try:
            data = P._load(t["cik"])
            if data is None:
                continue
            data = available_facts(data)
            floats = t["floats"]  # [(end, filed, val)]
            # Distinct 10-K float filing dates in [start, end] (plus latest <= start if fresh)
            by_filed: Dict[str, Tuple[str, float]] = {}
            prior_best: Optional[Tuple[str, str, float]] = None
            for fend, filed, val in floats:
                if not filed or val <= 0:
                    continue
                fd = filed[:10]
                if fd > end:
                    continue
                if fd <= start:
                    if 0 <= P._days(fend, start) <= max_float_age:
                        if prior_best is None or (fd, fend) > (prior_best[0], prior_best[1]):
                            prior_best = (fd, fend, val)
                else:
                    if 0 <= P._days(fend, fd) <= max_float_age:
                        prev = by_filed.get(fd)
                        if prev is None or fend > prev[0]:
                            by_filed[fd] = (fend, val)
            eval_pts: List[Tuple[str, float]] = []
            if prior_best is not None:
                eval_pts.append((start, float(prior_best[2])))
            for fd in sorted(by_filed):
                eval_pts.append((fd, float(by_filed[fd][1])))
            if not eval_pts:
                continue
            # Also find true last filing date across companyfacts to compute realistic disappearance date
            _, last_filed = _filing_events(data, t["cik"], start, end, forms)
            if not last_filed:
                continue
            snaps = []
            min_cap_floor = t["min_cap_floor"]
            for fd, fval in eval_pts:
                if fval < min_cap_floor * scale_of(fd):
                    continue
                s = _snapshot_at(data, t["cik"], f"CIK{t['cik']}", t["name"], t["sic"],
                                 fd, True, strat_specs, price_kinds, max_fb_age, forced_mcap=fval)
                if s is not None:
                    s["public_float"] = fval
                    snaps.append(s)
            if not snaps:
                continue
            c_last = Company(extract(data, last_filed, t["cik"]), {}, f"CIK{t['cik']}", last_filed)
            healthy = P._last_healthy(c_last)
            out.append({
                "cik": t["cik"],
                "name": t["name"],
                "sic": t["sic"],
                "last_filed": last_filed,
                "last_healthy": healthy,
                "snaps": snaps,
            })
        except Exception as e:
            logging.getLogger(__name__).warning(f"delisted extract {t['cik']}: {type(e).__name__}: {e}")
    return out


# ---------------------------------------------------------------------------
# Fast cross-sectional FAST scoring for one Friday
# ---------------------------------------------------------------------------

def _yield_tables_for_week(
    rows: List[Dict[str, Any]],
    val_cfg: Dict[str, Any],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[float]]]:
    """Compute valuation yields identical to `src.scoring.valuation._yields` with vectorized `implied_return`."""
    from src.scoring.quality import percentile
    from src.scoring.valuation import weighted_percentiles

    floor = val_cfg.get("ev_floor_to_market_cap")
    n = len(rows)
    if n == 0:
        return {}, {yid: [] for yid in val_cfg["yields"]}
    ev_arr = np.array([
        float(r["inputs"]["valuation:enterprise_value"][0])
        if ("valuation:enterprise_value" in r["inputs"] and r["inputs"]["valuation:enterprise_value"][0] is not None)
        else np.nan
        for r in rows
    ], dtype=float)
    mc_arr = np.array([
        float(r["inputs"]["valuation:market_cap"][0])
        if ("valuation:market_cap" in r["inputs"] and r["inputs"]["valuation:market_cap"][0] is not None)
        else np.nan
        for r in rows
    ], dtype=float)

    col_vals: Dict[str, np.ndarray] = {}
    tables: Dict[str, List[float]] = {}
    for yid, y in val_cfg["yields"].items():
        x_arr = np.array([
            float(r["inputs"][f"yield:{yid}"][0]) if r["inputs"][f"yield:{yid}"][0] is not None else np.nan
            for r in rows
        ], dtype=float)
        imp = y.get("implied_return")
        if imp:
            g_arr = np.array([
                float(r["inputs"][f"yield:{yid}:growth"][0])
                if r["inputs"][f"yield:{yid}:growth"][0] is not None else np.nan
                for r in rows
            ], dtype=float)
            eff_ev = np.where(ev_arr > 0, np.maximum(ev_arr, float(floor) * mc_arr), np.nan)
            v_arr = implied_return_vector(
                x_arr, eff_ev, g_arr,
                float(imp["terminal_growth"]), int(imp["fade_years"]), float(imp["max_growth"]),
            )
        else:
            v_arr = x_arr.copy()
            if floor is not None:
                adj = np.isfinite(v_arr) & np.isfinite(ev_arr) & np.isfinite(mc_arr) & (ev_arr > 0) & (ev_arr < float(floor) * mc_arr)
                v_arr[adj] = v_arr[adj] * ev_arr[adj] / (float(floor) * mc_arr[adj])
            rate = y.get("required_return")
            if rate:
                v_arr = v_arr / float(rate)
        col_vals[yid] = v_arr
        fin = v_arr[np.isfinite(v_arr)]
        fin.sort()
        tables[yid] = fin.tolist()

    out: Dict[str, Dict[str, Any]] = {}
    weights = [(yid, float(y["weight"])) for yid, y in val_cfg["yields"].items()]
    for i, r in enumerate(rows):
        components = []
        for yid, wt in weights:
            x = col_vals[yid][i]
            if math.isfinite(x):
                components.append((wt, percentile(float(x), tables[yid])))
        out[r["ticker"]] = {"score": weighted_percentiles(components)}
    return out, tables


def _score_one_against_tables(
    row: Dict[str, Any],
    strat: Dict[str, Any],
    peers,
    yield_tables: Dict[str, List[float]],
) -> Tuple[Optional[float], Optional[float], Optional[float], bool]:
    """Score one extra row (graduated held stock or delisted company) against a week's fixed peer & yield tables."""
    from src.scoring import penalties, quality, selection, valuation as V

    q_res = quality.score(row, strat["quality"], peers)
    pen = penalties.apply(q_res["quality_before_penalties"], strat["penalties"], row["inputs"], {}, row.get("soft"))
    q_score = pen["quality"]
    covered = bool(q_res["covered"])
    val_cfg = strat["valuation"]
    floor = val_cfg.get("ev_floor_to_market_cap")
    components = []
    for yid, y in val_cfg["yields"].items():
        x = V._yield(row, yid, y, floor)
        if x is not None and yield_tables.get(yid):
            components.append((float(y["weight"]), quality.percentile(float(x), yield_tables[yid])))
    v_score = V.weighted_percentiles(components)
    comb = selection.combined(q_score, v_score, float(strat["selection"]["quality_exponent"]))
    return q_score, v_score, comb, covered


def score_week_fast(
    uni: List[Dict[str, Any]],
    extra_rows: List[Dict[str, Any]],
    strat: Dict[str, Any],
) -> Tuple[Dict[str, Tuple[Optional[float], Optional[float], Optional[float], bool, bool, bool]], Any, Dict[str, List[float]]]:
    """Score all `uni` rows plus `extra_rows` (without altering `uni` distributions).

    Returns `({ticker: (quality, valuation, combined, covered, passed, in_universe)}, peers, yield_tables)`.
    """
    from src.scoring import penalties, quality, selection, valuation as V

    q_cfg = strat["quality"]
    v_cfg = strat["valuation"]
    exp_a = float(strat["selection"]["quality_exponent"])
    peers = quality.PeerTable(uni, q_cfg)
    qual = {r["ticker"]: quality.score(r, q_cfg, peers) for r in uni}
    ys, yield_tables = _yield_tables_for_week(uni, v_cfg)
    rel = v_cfg.get("relative")
    fit = V.fit_relative(uni, rel, {t: v["quality_before_penalties"] for t, v in qual.items()}) if rel else {"used": False, "residuals": {}}
    cheap = sorted(-v for v in fit["residuals"].values()) if fit["used"] else []

    out: Dict[str, Tuple[Optional[float], Optional[float], Optional[float], bool, bool, bool]] = {}
    for r in uni:
        t = r["ticker"]
        qr = qual[t]
        pen = penalties.apply(qr["quality_before_penalties"], strat["penalties"], r["inputs"], {}, r.get("soft"))
        qs = pen["quality"]
        vs = ys[t]["score"]
        if fit["used"] and t in fit["residuals"]:
            rp = quality.percentile(-fit["residuals"][t], cheap)
            if vs is not None:
                wy, wr = float(v_cfg["yields_weight"]), float(rel["weight"])
                vs = round((wy * vs + wr * rp) / (wy + wr), 2)
            else:
                vs = round(rp, 2)
        cb = selection.combined(qs, vs, exp_a)
        out[t] = (qs, vs, cb, bool(qr["covered"]), bool(r["passed"]), True)

    for r in extra_rows:
        qs, vs, cb, cov = _score_one_against_tables(r, strat, peers, yield_tables)
        out[r["ticker"]] = (qs, vs, cb, cov, bool(r["passed"]), False)
    return out, peers, yield_tables


# ---------------------------------------------------------------------------
# Point-in-time DEEP --no-llm evaluator with disk cache
# ---------------------------------------------------------------------------

class DeepNoLlmEvaluator:
    """Lazy, cached evaluator of deterministic DEEP Layer 1 (`src/deep/signals.py:evaluate_no_llm`)."""

    def __init__(self, zip_path: Path, pit_base_rates: Dict[str, Any], cache_path: Path, *, rebuild=False):
        self.zip_path = zip_path
        self.pit_base_rates = pit_base_rates
        self.cache_path = cache_path
        self._zip: Optional[zipfile.ZipFile] = None
        self._raw_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._dirty = False
        if cache_path.is_file() and not rebuild:
            self._cache = json.loads(cache_path.read_text(encoding="utf-8"))

    def _open_raw(self, cik: str) -> Optional[Dict[str, Any]]:
        if cik in self._raw_cache:
            return self._raw_cache[cik]
        from src.fetch.sec_xbrl import company_path, merge

        if self._zip is None:
            self._zip = zipfile.ZipFile(self.zip_path)
        try:
            data = json.loads(self._zip.read(f"CIK{cik}.json"))
        except (KeyError, ValueError):
            data = None
        if data is not None:
            supp = company_path(cik)
            if supp.is_file():
                data = merge(data, json.loads(supp.read_text(encoding="utf-8")))
            data = available_facts(data)
        # Bound in-memory raw JSON cache to ~128 companies to keep RAM low.
        if len(self._raw_cache) >= 128:
            self._raw_cache.pop(next(iter(self._raw_cache)))
        self._raw_cache[cik] = data
        return data

    def _growth_dist(self, cutoff: str, g_now: Optional[float], rev_now: Optional[float]) -> Optional[Dict[str, Any]]:
        from src.deep import base_rates as BR

        return BR.lookup_growth_memory(self.pit_base_rates, cutoff, g_now, rev_now)

    def evaluate(
        self,
        strategy_id: str,
        profile: Dict[str, Any],
        cik: str,
        ticker: str,
        cutoff: str,
        price: Optional[float],
        shares: Optional[float],
        net_debt: Optional[float],
        business_model: Optional[str],
        industry_rows: Dict[str, Dict[str, Any]],
        industry_own: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        p_key = json.dumps([price, shares, net_debt, business_model])
        key = f"{strategy_id}|{profile.get('version')}|{cik}|{cutoff}|{p_key}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        from src.deep import run as deep_run, signals as S
        from src.financials.facts import extract

        data = self._open_raw(cik)
        if data is None:
            res = {"critical_reds": 0, "critical_ambers": 0, "warning_reds": 0, "warning_ambers": 0,
                   "total_reds": 0, "critical_red_names": [], "critical_amber_names": [],
                   "strengths_met": 0, "strengths_total": len(profile.get("strengths") or []),
                   "strength_names": [], "risk_level": "sin_dato", "missing_tests": ["no_facts"]}
            self._cache[key] = res
            self._dirty = True
            return res
        cf = extract(data, cutoff, cik)
        raw_gaap = (data.get("facts") or {}).get("us-gaap") or {}
        if industry_own is not None and cik not in industry_rows:
            tmp_rows = dict(industry_rows)
            tmp_rows[cik] = industry_own
            label, ps = deep_run.peers(cik, tmp_rows)
            own = industry_own
        else:
            label, ps = deep_run.peers(cik, industry_rows)
            own = industry_own or industry_rows.get(cik)
        market = (
            {"price": float(price), "shares": float(shares), "net_debt": float(net_debt)}
            if (price and price > 0 and shares and shares > 0 and net_debt is not None)
            else None
        )
        res = S.evaluate_no_llm(
            cf=cf,
            raw_us_gaap=raw_gaap,
            ticker=ticker,
            cutoff=cutoff,
            profile=profile,
            market=market,
            business_model=business_model,
            industry_own=own,
            industry_peers=ps,
            industry_label=label,
            growth_dist_fn=self._growth_dist,
        )
        self._cache[key] = res
        self._dirty = True
        return res

    def save(self) -> None:
        if self._dirty:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self._cache), encoding="utf-8")
            self._dirty = False

    def close(self) -> None:
        self.save()
        if self._zip is not None:
            self._zip.close()
            self._zip = None


# ---------------------------------------------------------------------------
# End-to-end weekly dataset preparation (cached)
# ---------------------------------------------------------------------------

def load_pit_base_rates(study_fridays: List[str], rebuild: bool = False, workers: int = 6) -> Dict[str, Any]:
    from src.deep import base_rates as BR

    zp = settings.FACTS_ZIP_PATH
    with zipfile.ZipFile(zp) as archive:
        source = [(i.filename, i.CRC) for i in archive.infolist()]
    years = sorted({d[:4] for d in study_fridays})
    cutoffs = [f"{y}-01-01" for y in years] + [f"{y}-07-01" for y in years if f"{y}-07-01" <= study_fridays[-1]]
    key = hashlib.sha256(json.dumps([source, cutoffs]).encode() + Path(BR.__file__).read_bytes()).hexdigest()[:16]
    path = settings.CACHE_DIR / "study" / f"base_rates_pit_{key}.json"
    if path.is_file() and not rebuild:
        return json.loads(path.read_text(encoding="utf-8"))
    logger.info(f"Building point-in-time DEEP growth base rates ({len(cutoffs)} cutoffs, single pass)...")
    tables = BR.build_pit_growth_tables(str(zp), cutoffs, workers=workers)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tables), encoding="utf-8")
    return tables


class MissingPricesError(RuntimeError):
    """The daily price cache of the study is missing: a simulation would treat every company as delisted."""


def _require_prices(cfg: Dict[str, Any], bench_adj: Dict[str, np.ndarray], n_listed: int, offline: bool) -> None:
    from src import i18n

    needed = list(dict.fromkeys(["SPY", cfg["benchmarks"]["cash_etf"],
                                 *(s["primary_benchmark"] for s in cfg.get("strategies", [])
                                   if s.get("primary_benchmark"))]))
    missing = [b for b in needed if b not in bench_adj]
    if not missing and n_listed > 0:
        return
    what = ", ".join(missing) if missing else i18n.choose("ninguna empresa cotizada", "no listed company")
    hint = (
        i18n.choose(
            "Repite sin --offline para descargar de nuevo los precios diarios (Yahoo).",
            "Run again without --offline to download the daily prices again (Yahoo).",
        )
        if offline
        else i18n.choose("Comprueba la conexión y repite.", "Check the connection and try again.")
    )
    raise MissingPricesError(
        i18n.choose(
            f"Faltan los precios diarios del estudio ({what} sin historial en data/cache/study/prices_*.parquet). {hint}",
            f"The study's daily prices are missing ({what} without history in data/cache/study/prices_*.parquet). {hint}",
        )
    )


def prepare_dataset(
    cfg: Dict[str, Any],
    start: Optional[str] = None,
    end: Optional[str] = None,
    rebuild: bool = False,
    offline: bool = False,
    workers: int = 6,
    strategies_override: Optional[Dict[str, Dict[str, Any]]] = None,
    profiles_override: Optional[Dict[str, Dict[str, Any]]] = None,
    skip_delisted: bool = False,
    skip_deep: bool = False,
    annual_only: bool = False,
) -> Dict[str, Any]:
    """Load/build prices, weekly SPY-deflated scales, per-company filing snapshots, weekly score matrices
    for all configured strategies, and delisted candidate lists."""
    from src.deep.config import strategy_profile
    from src.fetch.sec_universe import load_sic_codes
    from src.screening.parallel import chunked, parallel_map
    from src.strategy import load as load_strategy

    per = cfg["period"]
    s_date = start or per["start"]
    e_date = end or per["end"]
    sma_w = int(cfg["exit"]["sma_weeks"])
    sma_list = sorted(
        {sma_w}
        | {int(x) for x in (cfg["exit"].get("sma_weeks_available") or [])}
        | {int((s.get("exit_policy") or {}).get("sma_weeks", sma_w)) for s in cfg["strategies"]}
        | {int(m.get("sma_weeks", sma_w)) for s in cfg["strategies"] for m in (s.get("exit_matrix") or [])}
    )
    warmup_w = max(sma_list)
    max_gap = int(cfg["prices"]["max_gap_days"])
    max_filing_age = int(per["max_filing_age_days"])
    max_float_age = int(per["max_float_age_days"])

    strategies = (
        dict(strategies_override)
        if strategies_override is not None
        else {s["key"]: load_strategy(s["key"]) for s in cfg["strategies"]}
    )
    strat_meta = {s["key"]: s for s in cfg["strategies"]}
    cache_dir = settings.CACHE_DIR / "study"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # 1. Scan companyfacts.zip (reuses existing cached scan parquet!)
    scan_df = P.scan(cfg, rebuild=rebuild)
    tick_map = P.universe_tickers()
    sic_map = load_sic_codes()

    all_fridays, study_fridays = build_fridays(s_date, e_date, warmup_weeks=warmup_w)
    ref_date = per["reference_date"]

    # Preliminary SPY level for scale deflation
    bench_syms = _all_benchmarks(cfg)
    # Candidate listed tickers: any US-GAAP company with a ticker in SEC universe and meaningful float or revenue
    min_cand_floor = min(float(s["candidate_min_market_cap_usd"]) for s in cfg["strategies"])
    min_rev = float(cfg["prices"].get("min_annual_revenue_candidate_usd", 3e6))

    spy_s = P.spy_close(max(e_date, ref_date), offline=offline)
    scale_fn = P._scale_fn(spy_s, ref_date)
    study_scales = [float(scale_fn(d)) for d in study_fridays]
    min_scale = min(study_scales)

    listed_cands = []
    delisted_cands = []
    for r in scan_df.itertuples(index=False):
        if not r.us_gaap:
            continue
        floats = [tuple(x) for x in json.loads(r.floats)] if r.floats else []
        max_fl = max((float(x[2]) for x in floats if x[2]), default=0.0)
        has_size = (max_fl >= min_cand_floor * min_scale) or (float(r.max_revenue or 0.0) >= min_rev)
        if not has_size:
            continue
        tk = tick_map.get(r.cik)
        sic = (sic_map.get(r.cik) or {}).get("sic", "")
        if tk:
            listed_cands.append({"cik": r.cik, "ticker": tk, "name": r.name, "sic": sic, "floats": floats})
        elif max_fl >= min_cand_floor * min_scale:
            delisted_cands.append({
                "cik": r.cik, "name": r.name, "sic": sic, "floats": floats, "min_cap_floor": min_cand_floor,
            })

    # 2. Load/reuse daily prices (zero Twelve Data calls!)
    px = PX.load(
        name=cfg["prices"]["cache_name"],
        symbols=[c["ticker"] for c in listed_cands],
        start=per["price_history_start"],
        until=e_date,
        extra_benchmarks=bench_syms,
        reuse_caches=cfg["prices"].get("reuse_caches") or [],
        offline=offline,
    )
    last_px_date = px.last_date()
    if last_px_date and last_px_date < study_fridays[-1]:
        logger.info(f"Clipping end date to latest cached price date {last_px_date}")
        study_fridays = [d for d in study_fridays if d <= last_px_date]
        all_fridays = all_fridays[: warmup_w + len(study_fridays)]
        study_scales = [float(scale_fn(d)) for d in study_fridays]

    # Split listed_cands into those with usable price history vs missing in Yahoo (-> survivorship!)
    with_px_tasks = []
    px_weekly: Dict[str, Dict[str, np.ndarray]] = {}
    for c in listed_cands:
        arr = PX.weekly_arrays(px, c["ticker"], all_fridays, max_gap_days=max_gap)
        if arr is not None and np.isfinite(arr["traded"][warmup_w:]).any():
            arr["smas"] = {sw: PX.rolling_sma(arr["close"], sw) for sw in sma_list}
            arr["sma"] = arr["smas"][sma_w]
            px_weekly[c["ticker"]] = arr
            with_px_tasks.append({"cik": c["cik"], "ticker": c["ticker"], "name": c["name"], "sic": c["sic"]})
        else:
            max_fl = max((float(x[2]) for x in c["floats"] if x[2]), default=0.0)
            if max_fl >= min_cand_floor * min_scale:
                delisted_cands.append({
                    "cik": c["cik"], "name": c["name"], "sic": c["sic"],
                    "floats": c["floats"], "min_cap_floor": min_cand_floor,
                })

    bench_adj: Dict[str, np.ndarray] = {}
    for b in bench_syms:
        arr = PX.weekly_arrays(px, b, study_fridays, max_gap_days=max_gap)
        if arr is not None:
            bench_adj[b] = arr["adj"]
        else:
            logger.warning(f"Benchmark {b} has no cached price history!")
    _require_prices(cfg, bench_adj, len(with_px_tasks), offline)
    profiles = {
        k: ((profiles_override or {}).get(k) or strategy_profile(strategies[k]["strategy_id"]))
        for k in strategies
    }
    tag = _cache_tag(cfg, strategies, s_date, e_date, annual_only, profiles=profiles,
                     universe=[with_px_tasks, delisted_cands], skip_deep=skip_deep, skip_delisted=skip_delisted)

    logger.info(
        f"Universe prepared: {len(with_px_tasks)} listed with Yahoo prices, "
        f"{len(delisted_cands)} delisted/no-price candidates, {len(study_fridays)} Fridays "
        f"({study_fridays[0]} -> {study_fridays[-1]})"
    )

    strat_specs = {k: _spec_no_mcap(s) for k, s in strategies.items()}
    price_kinds = {k: _classify_strategy_inputs(s)[1] for k, s in strategies.items()}

    # 3. Extract/load filing snapshots for listed companies
    import os
    if workers and not os.getenv("FEDERALES_WORKERS"):
        os.environ["FEDERALES_WORKERS"] = str(workers)

    snaps_path = cache_dir / f"weekly_snaps_{tag}.pkl"
    if snaps_path.is_file() and not rebuild:
        logger.info(f"Loading cached listed filing snapshots: {snaps_path.name}")
        with snaps_path.open("rb") as fh:
            listed_snaps: List[Dict[str, Any]] = pickle.load(fh)
    else:
        from src.screening.sectors import profile_of

        # Skip companies whose sector profile is excluded by ALL strategies (zero change to results!)
        ex_sets = [set((s.get("hygiene") or {}).get("exclude_profiles") or []) for s in strategies.values()]
        common_excluded = set.intersection(*ex_sets) if ex_sets else set()
        if common_excluded:
            extract_tasks = [c for c in with_px_tasks if profile_of(c.get("sic", "")) not in common_excluded]
        else:
            extract_tasks = with_px_tasks
        logger.info(
            f"Extracting point-in-time filing snapshots for {len(extract_tasks)}/{len(with_px_tasks)} listed companies"
            + (" (annual 10-K fast mode)..." if annual_only else "...")
        )
        listed_snaps = []
        chunks = chunked(extract_tasks, max_chunk=25)
        for ci_idx, res in enumerate(parallel_map(
            _extract_listed_chunk,
            [(ch, strat_specs, price_kinds, study_fridays[0], study_fridays[-1], annual_only) for ch in chunks],
            initializer=P._init,
            initargs=(str(settings.FACTS_ZIP_PATH),),
        ), 1):
            listed_snaps.extend(res)
            if ci_idx % 20 == 0 or ci_idx == len(chunks):
                logger.info(f"  listed chunks: {ci_idx}/{len(chunks)} ({len(listed_snaps)} companies with snaps)")
        with snaps_path.open("wb") as fh:
            pickle.dump(listed_snaps, fh, protocol=pickle.HIGHEST_PROTOCOL)
        logger.info(f"Saved {len(listed_snaps)} listed company snapshot timelines -> {snaps_path.name}")

    # 4. Extract/load 10-K snapshots for delisted/no-price companies (Choice A3)
    delist_path = cache_dir / f"weekly_delisted_{tag}.pkl"
    if skip_delisted:
        delisted_snaps: List[Dict[str, Any]] = []
    elif delist_path.is_file() and not rebuild:
        logger.info(f"Loading cached delisted snapshots: {delist_path.name}")
        with delist_path.open("rb") as fh:
            delisted_snaps = pickle.load(fh)
    else:
        logger.info(f"Extracting 10-K EntityPublicFloat snapshots for {len(delisted_cands)} delisted/no-price companies...")
        scales_items = list(zip(study_fridays, study_scales))
        delisted_snaps = []
        chunks = chunked(delisted_cands, max_chunk=40)
        for ci_idx, res in enumerate(parallel_map(
            _extract_delisted_chunk,
            [(ch, strat_specs, price_kinds, study_fridays[0], study_fridays[-1], max_float_age, scales_items) for ch in chunks],
            initializer=P._init,
            initargs=(str(settings.FACTS_ZIP_PATH),),
        ), 1):
            delisted_snaps.extend(res)
            if ci_idx % 30 == 0 or ci_idx == len(chunks):
                logger.info(f"  delisted chunks: {ci_idx}/{len(chunks)} ({len(delisted_snaps)} companies with snaps)")
        with delist_path.open("wb") as fh:
            pickle.dump(delisted_snaps, fh, protocol=pickle.HIGHEST_PROTOCOL)
        logger.info(f"Saved {len(delisted_snaps)} delisted company timelines -> {delist_path.name}")

    # 5. Point-in-time DEEP growth base rates
    if skip_deep and skip_delisted:
        deep_eval = None
    else:
        pit_br = load_pit_base_rates(study_fridays, rebuild=rebuild, workers=workers)
        deep_eval = DeepNoLlmEvaluator(
            settings.FACTS_ZIP_PATH, pit_br, cache_dir / f"deep_no_llm_{tag}.json", rebuild=rebuild
        )

    # 6. Build or load compact weekly score matrices + delisted candidate registry
    scores_suffix = "_fast" if (skip_delisted and skip_deep) else ""
    scores_path = cache_dir / f"weekly_scores_{tag}{scores_suffix}.pkl"
    if scores_path.is_file() and not rebuild:
        logger.info(f"Loading cached weekly FAST scores: {scores_path.name}")
        with scores_path.open("rb") as fh:
            scored = pickle.load(fh)
    else:
        scored = _build_weekly_scores(
            cfg, strategies, strat_meta, price_kinds, listed_snaps, delisted_snaps,
            px_weekly, study_fridays, study_scales, warmup_w, max_filing_age, deep_eval,
            profiles_override=profiles_override,
        )
        with scores_path.open("wb") as fh:
            pickle.dump(scored, fh, protocol=pickle.HIGHEST_PROTOCOL)
        if deep_eval is not None:
            deep_eval.save()
        logger.info(f"Saved weekly FAST score matrices -> {scores_path.name}")

    # Build fast industry_row lookup function per (strategy, week) on demand from listed_snaps
    ind_timelines = {
        comp["cik"]: (
            [s["d"] for s in comp["snaps"]],
            [s["ind"] for s in comp["snaps"]],
            [s["end"] for s in comp["snaps"]],
        )
        for comp in listed_snaps
    }

    model_timelines = {
        k: [[(s["d"], s["st"][k]["classification"].get("business_model"))
             for s in comp["snaps"] if k in s["st"]] for comp in listed_snaps]
        for k in strategies
    }
    return {
        "tag": tag,
        "cfg": cfg,
        "strategies": strategies,
        "strat_meta": strat_meta,
        "profiles": profiles,
        "study_fridays": study_fridays,
        "all_fridays": all_fridays,
        "sma_offset": warmup_w,
        "sma_weeks_available": sma_list,
        "study_scales": study_scales,
        "px_weekly": px_weekly,
        "bench_adj": bench_adj,
        "scored": scored,
        "ind_timelines": ind_timelines,
        "model_timelines": model_timelines,
        "deep_eval": deep_eval,
        "counts": {
            "listed_with_prices": len(with_px_tasks),
            "listed_with_snaps": len(listed_snaps),
            "delisted_scanned": len(delisted_cands),
            "delisted_with_snaps": len(delisted_snaps),
        },
    }


def _build_weekly_scores(
    cfg: Dict[str, Any],
    strategies: Dict[str, Dict[str, Any]],
    strat_meta: Dict[str, Dict[str, Any]],
    price_kinds: Dict[str, Dict[str, str]],
    listed_snaps: List[Dict[str, Any]],
    delisted_snaps: List[Dict[str, Any]],
    px_weekly: Dict[str, Dict[str, np.ndarray]],
    study_fridays: List[str],
    study_scales: List[float],
    sma_w: int,
    max_filing_age: int,
    deep_eval: Optional[DeepNoLlmEvaluator],
    profiles_override: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    from src.deep.config import strategy_profile
    from src.deep import signals as S
    from src.scoring.inputs import is_profitable

    n_w = len(study_fridays)
    min_th = float(min(cfg["entry"]["thresholds"]))
    deep_rules = cfg["entry"]["deep_no_llm_rules"]
    macro_top_n = int(cfg["combined"].get("macro_fast_top_n", 15))
    post_days = int(cfg["survivorship"].get("post_last_filing_days", 180))
    max_hold_days = int(round(float(cfg["survivorship"].get("max_hold_years", 5.0)) * 365.25))

    # Index listed tickers and snap dates for O(log k) / pointer lookup across weeks
    tickers = [c["ticker"] for c in listed_snaps]
    ciks = [c["cik"] for c in listed_snaps]
    names = [c["name"] for c in listed_snaps]
    sics = [c["sic"] for c in listed_snaps]
    n_t = len(listed_snaps)
    traded_mat = np.full((n_t, n_w), np.nan, dtype=float)
    for i, tk in enumerate(tickers):
        traded_mat[i] = px_weekly[tk]["traded"][sma_w: sma_w + n_w]

    # Map each delisted snapshot to the first study Friday >= filing date
    delist_by_week: Dict[int, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
    for dc in delisted_snaps:
        for s in dc["snaps"]:
            wi = bisect.bisect_left(study_fridays, s["d"])
            if wi < n_w:
                delist_by_week.setdefault(wi, []).append((dc, s))

    # Precompute active snapshot pointer per (company, week)
    snap_dates = [[s["d"] for s in c["snaps"]] for c in listed_snaps]
    # Also store filing_seq[i, w] incremented when a real filing arrives (is_filing=True)
    snap_filing_date: List[List[str]] = []
    for c in listed_snaps:
        last_fd = ""
        fds = []
        for s in c["snaps"]:
            if s["filing"] or not last_fd:
                last_fd = s["d"]
            fds.append(last_fd)
        snap_filing_date.append(fds)

    out_strats: Dict[str, Any] = {}
    for skey, strat in strategies.items():
        logger.info(f"Scoring weekly FAST matrices for {skey} ({strat['strategy_id']} {strat['strategy_version']})...")
        lo_raw, hi_raw = strat["hygiene"].get("market_cap_usd", [None, None])
        qmin = float(strat["selection"]["min_quality"])
        auto_th = float(strat["selection"]["auto_threshold"])
        manual_th = float(strat["selection"]["manual_threshold"])
        pk = price_kinds[skey]
        prof = (profiles_override or {}).get(skey) or strategy_profile(strat["strategy_id"])

        q_mat = np.full((n_t, n_w), np.nan, dtype=np.float32)
        v_mat = np.full((n_t, n_w), np.nan, dtype=np.float32)
        v_prof_mat = np.full((n_t, n_w), np.nan, dtype=np.float32)
        c_mat = np.full((n_t, n_w), np.nan, dtype=np.float32)
        flags = np.zeros((n_t, n_w), dtype=np.uint8)  # 1=in_uni, 2=passed, 4=covered, 8=new_filing, 16=op_margin>0
        sh_mat = np.full((n_t, n_w), np.nan, dtype=np.float64)
        nd_mat = np.full((n_t, n_w), np.nan, dtype=np.float64)
        candidates_by_week: List[List[Tuple[float, int]]] = [[] for _ in range(n_w)]
        macro_therm: List[Dict[str, Any]] = []
        last_seen_fd = [""] * n_t
        filings = {}
        ptrs = [-1] * n_t
        ever_candidate: set = set()
        # Keep delisted qualifying observations (primary float-based + quality-only)
        delist_obs: List[Dict[str, Any]] = []
        delist_quality_obs: List[Dict[str, Any]] = []
        uni_ciks_by_week: List[List[int]] = [[] for _ in range(n_w)]

        for w, fri in enumerate(study_fridays):
            sc = study_scales[w]
            lo = None if lo_raw is None else float(lo_raw) * sc
            hi = None if hi_raw is None else float(hi_raw) * sc
            uni_rows: List[Dict[str, Any]] = []
            extra_rows: List[Dict[str, Any]] = []
            idx_of_tk: Dict[str, int] = {}

            for i in range(n_t):
                sd = snap_dates[i]
                p = ptrs[i]
                while p + 1 < len(sd) and sd[p + 1] <= fri:
                    p += 1
                ptrs[i] = p
                if p < 0:
                    continue
                price = traded_mat[i, w]
                if not (math.isfinite(price) and price > 0.0):
                    continue
                snap = listed_snaps[i]["snaps"][p]
                if skey not in snap["st"]:
                    continue
                if snap["end"] and P._days(snap["end"], fri) > max_filing_age:
                    continue
                if snap["sh_exp"] and fri > snap["sh_exp"]:
                    continue
                fd = snap_filing_date[i][p]
                is_new_filing = fd != last_seen_fd[i]
                last_seen_fd[i] = fd
                if is_new_filing:
                    flags[i, w] |= 8
                if snap.get("publication") and is_new_filing:
                    filings[i, w] = snap["publication"]
                if snap["st"][skey].get("failure_type") == "DATA_QUALITY":
                    flags[i, w] |= 32
                if is_profitable(snap["st"][skey]["static"]):
                    flags[i, w] |= 16
                sh_mat[i, w] = snap["sh"]
                if snap["nd"] is not None:
                    nd_mat[i, w] = snap["nd"]
                mc, inputs = materialize_inputs(snap, skey, price, pk)
                in_size = (lo is None or mc >= lo) and (hi is None or mc <= hi)
                ss = snap["st"][skey]
                row = {
                    "ticker": tickers[i],
                    "cik": ciks[i],
                    "name": names[i],
                    "sic": sics[i],
                    "passed": ss["passed"],
                    "soft": ss["soft"],
                    "classification": ss["classification"],
                    "inputs": inputs,
                }
                if in_size:
                    uni_rows.append(row)
                    idx_of_tk[tickers[i]] = i
                    uni_ciks_by_week[w].append(i)
                elif i in ever_candidate:
                    # Graduated or dipped past size threshold after qualifying: score without distorting uni
                    extra_rows.append(row)
                    idx_of_tk[tickers[i]] = i

            if not uni_rows:
                macro_therm.append({
                    "selected_count": 0, "manual_eligible_count": 0,
                    "selected_valuation_median": None, "deep_analysed": 0,
                })
                continue

            res_map, peers, y_tables = score_week_fast(uni_rows, extra_rows, strat)
            auto_cnt = manual_cnt = 0
            elig_for_top: List[Tuple[float, float]] = []
            cands_w: List[Tuple[float, int]] = []
            for tk, (qs, vs, cb, cov, passed, in_uni) in res_map.items():
                i = idx_of_tk[tk]
                if qs is not None:
                    q_mat[i, w] = qs
                if vs is not None:
                    v_mat[i, w] = vs
                if cb is not None:
                    c_mat[i, w] = cb
                fl = int(flags[i, w])
                if in_uni:
                    fl |= 1
                if passed:
                    fl |= 2
                if cov:
                    fl |= 4
                flags[i, w] = fl
                if in_uni and passed and cov and qs is not None and qs >= qmin and vs is not None and cb is not None:
                    elig_for_top.append((cb, vs))
                    if cb >= auto_th:
                        auto_cnt += 1
                    elif cb >= manual_th:
                        manual_cnt += 1
                    if cb >= min_th:
                        cands_w.append((cb, i))
                        ever_candidate.add(i)
            cands_w.sort(key=lambda x: (-x[0], tickers[x[1]]))
            candidates_by_week[w] = cands_w
            # vProf: valuation percentile among the profitable peers of the universe (lower = more expensive;
            # same peers as the live FAST: src/scoring/inputs.is_profitable)
            v_col = v_mat[:, w]
            ok_ref = ((flags[:, w] & 17) == 17) & np.isfinite(v_col)
            if ok_ref.sum() >= 10:
                ref_vals = np.sort(v_col[ok_ref])
                idx_v = np.where(np.isfinite(v_col))[0]
                lo_r = np.searchsorted(ref_vals, v_col[idx_v], side="left")
                hi_r = np.searchsorted(ref_vals, v_col[idx_v], side="right")
                v_prof_mat[idx_v, w] = 100.0 * (0.5 * (lo_r + hi_r)) / len(ref_vals)
            elig_for_top.sort(key=lambda x: -x[0])
            top_vals = [x[1] for x in elig_for_top[:macro_top_n]]
            macro_therm.append({
                "selected_count": auto_cnt,
                "manual_eligible_count": manual_cnt,
                "selected_valuation_median": float(np.median(top_vals)) if top_vals else None,
                "deep_analysed": 0,
            })

            # Evaluate any delisted 10-K snapshots filed in this week against this week's exact peer/yield tables
            d_items = delist_by_week.get(w)
            if d_items:
                ind_rows_w: Optional[Dict[str, Dict[str, Any]]] = None
                for dc, dsnap in d_items:
                    if skey not in dsnap["st"]:
                        continue
                    fval = float(dsnap["public_float"])
                    if (lo is not None and fval < lo) or (hi is not None and fval > hi):
                        continue
                    ss = dsnap["st"][skey]
                    if not ss["passed"]:
                        continue
                    mc_d, d_in = materialize_inputs(dsnap, skey, 1.0, pk, forced_mcap=fval)
                    drow = {
                        "ticker": f"CIK{dc['cik']}",
                        "cik": dc["cik"],
                        "name": dc["name"],
                        "sic": dc["sic"],
                        "passed": True,
                        "soft": ss["soft"],
                        "classification": ss["classification"],
                        "inputs": d_in,
                    }
                    qs, vs, cb, cov = _score_one_against_tables(drow, strat, peers, y_tables)
                    if not (cov and qs is not None and qs >= qmin):
                        continue
                    hit_primary = vs is not None and cb is not None and cb >= min_th
                    hit_qonly = qs >= min_th
                    if not (hit_primary or hit_qonly):
                        continue
                    if ind_rows_w is None:
                        ind_rows_w = {}
                        for ui in uni_ciks_by_week[w]:
                            up = ptrs[ui]
                            if up >= 0:
                                ind_rows_w[ciks[ui]] = listed_snaps[ui]["snaps"][up]["ind"]
                    synth_p = fval / dsnap["sh"] if dsnap["sh"] and dsnap["sh"] > 0 else None
                    d_deep = deep_eval.evaluate(
                        strategy_id=strat["strategy_id"],
                        profile=prof,
                        cik=dc["cik"],
                        ticker=f"CIK{dc['cik']}",
                        cutoff=fri,
                        price=synth_p,
                        shares=dsnap["sh"],
                        net_debt=dsnap["nd"],
                        business_model=ss["classification"].get("business_model"),
                        industry_rows=ind_rows_w,
                        industry_own=dsnap["ind"],
                    )
                    dp = S.passes_no_llm(d_deep, deep_rules)
                    raw_exit = _add_days(dc["last_filed"], post_days)
                    cap_exit = _add_days(fri, max_hold_days)
                    exit_d = min(raw_exit, cap_exit, study_fridays[-1])
                    if exit_d <= fri:
                        exit_wi = min(w + int(cfg["survivorship"].get("min_hold_weeks", 4)), n_w - 1)
                    else:
                        exit_wi = min(bisect.bisect_left(study_fridays, exit_d), n_w - 1)
                    rec = {
                        "cik": dc["cik"],
                        "name": dc["name"],
                        "sic": dc["sic"],
                        "entry_week": w,
                        "entry_date": fri,
                        "last_filed": dc["last_filed"],
                        "exit_week": exit_wi,
                        "exit_date": study_fridays[exit_wi],
                        "public_float_usd": round(fval, 0),
                        "quality": round(float(qs), 2),
                        "valuation": round(float(vs), 2) if vs is not None else None,
                        "combined": round(float(cb), 2) if cb is not None else None,
                        "deep_critical_reds": d_deep["critical_reds"],
                        "deep_strengths_met": d_deep["strengths_met"],
                        "deep_passed": bool(dp),
                        "last_healthy": dc["last_healthy"],
                    }
                    if hit_primary:
                        delist_obs.append(rec)
                    if hit_qonly:
                        delist_quality_obs.append(rec)

            if (w + 1) % 200 == 0 or w == n_w - 1:
                logger.info(f"  {skey}: week {w + 1}/{n_w} ({fri}), uni={len(uni_rows)}, cands>={min_th:g}={len(cands_w)}")

        out_strats[skey] = {
            "quality": q_mat,
            "valuation": v_mat,
            "valuation_profitable": v_prof_mat,
            "combined": c_mat,
            "flags": flags,
            "filings": filings,
            "shares": sh_mat,
            "net_debt": nd_mat,
            "candidates": candidates_by_week,
            "macro_thermometer": macro_therm,
            "delisted_primary": delist_obs,
            "delisted_quality_only": delist_quality_obs,
            "uni_indices": uni_ciks_by_week,
        }

    return {
        "tickers": tickers,
        "ciks": ciks,
        "names": names,
        "sics": sics,
        "strategies": out_strats,
    }


def industry_rows_for_week(dataset: Dict[str, Any], skey: str, week_idx: int) -> Dict[str, Dict[str, Any]]:
    """Reconstruct exact point-in-time `industry_rows` dict for a given strategy and week index."""
    fri = dataset["study_fridays"][week_idx]
    ciks = dataset["scored"]["ciks"]
    u_idxs = dataset["scored"]["strategies"][skey]["uni_indices"][week_idx]
    tl = dataset["ind_timelines"]
    out: Dict[str, Dict[str, Any]] = {}
    for ui in u_idxs:
        cik = ciks[ui]
        dates, inds, _ = tl[cik]
        p = bisect.bisect_right(dates, fri) - 1
        if p >= 0:
            out[cik] = inds[p]
    return out


def deep_for_week(dataset):
    """Bind both the issuer and its peers to the week being evaluated, not the final snapshot."""
    scored = dataset["scored"]

    @lru_cache(maxsize=16)
    def peers(key, week):
        return industry_rows_for_week(dataset, key, week)

    @lru_cache(maxsize=None)
    def evaluate(key, i, week):
        data = scored["strategies"][key]
        ticker = scored["tickers"][i]
        cutoff = dataset["study_fridays"][week]
        timeline = dataset["model_timelines"][key][i]
        index = bisect.bisect_right(timeline, cutoff, key=lambda point: point[0]) - 1
        price = dataset["px_weekly"][ticker]["traded"][week + dataset["sma_offset"]]

        def number(value):
            return float(value) if math.isfinite(value) else None

        return dataset["deep_eval"].evaluate(
            strategy_id=dataset["strategies"][key]["strategy_id"], profile=dataset["profiles"][key],
            cik=scored["ciks"][i], ticker=ticker, cutoff=cutoff, price=number(price),
            shares=number(data["shares"][i, week]), net_debt=number(data["net_debt"][i, week]),
            business_model=timeline[index][1] if index >= 0 else None, industry_rows=peers(key, week),
        )

    return evaluate
