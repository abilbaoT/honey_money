"""Deterministic financial analytics for Portfolio, Watchlist and Opportunity Cost.

Computes:
- Past performance in USD and EUR with exact additive decomposition (company + dividends + FX)
- Daily-chained Time-Weighted Return (TWR) in USD & EUR vs S&P 500 (SPY total return)
- Money-Weighted Return (MWR / XIRR) in USD & EUR
- Future expected annual return at today's price recalculated via `src.deep.tracking.recalculate_return`
  (zero duplicated DCF formulas; split-adjusted if splits happened after the DEEP cutoff)
- Structure & hidden risks: strategy weights vs Macro bands, FF12/FF48 sector weights, single-name
  concentration alerts, weighted 2Y weekly beta vs SPY and pairwise high-correlation alerts
- Unified Portfolio + Watchlist dataset for the Opportunity Cost ECharts scatter chart
"""
from __future__ import annotations

from datetime import date
import json
import math
from pathlib import Path
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from src import i18n
from src.deep import fmt as F
from src.deep import report as deep_report
from src.deep import tracking as deep_tracking
from src.deep import valuation as deep_val
from src.deep.config import load as load_deep_cfg
from src.labels import strategy_label, thesis_state_word
from src.portfolio.config import load as load_portfolio_cfg
from src.portfolio.market import fx_on_date, latest_close, sector_label, split_factor_between
from src.portfolio.store import splits_for_cik, splits_for_ciks
from src.screening.config.settings import settings
from src.technical import bridge as tech_bridge
from src.technical import report as tech_report


# ---------------------------------------------------------------------------
# Pure financial math helpers (XIRR, weekly returns, beta, correlation)
# ---------------------------------------------------------------------------

def xirr(cashflows: List[Tuple[str, float]]) -> Optional[float]:
    """Annualized Money-Weighted Return (XIRR) for dated cashflows `[(YYYY-MM-DD, amount)]`.
    Outflows (buys) are negative, inflows (sells, dividends, terminal value) are positive."""
    pts = [(date.fromisoformat(d[:10]), float(cf)) for d, cf in cashflows if cf is not None and math.isfinite(cf) and abs(cf) > 1e-9]
    if len(pts) < 2:
        return None
    if not (any(cf < 0 for _, cf in pts) and any(cf > 0 for _, cf in pts)):
        return None
    pts.sort(key=lambda x: x[0])
    d0 = pts[0][0]
    span_days = (pts[-1][0] - d0).days
    if span_days <= 0:
        return None

    years = [(d - d0).days / 365.25 for d, _ in pts]
    amounts = [cf for _, cf in pts]

    def npv(r: float) -> float:
        base = 1.0 + r
        if base <= 0:
            return float("inf")
        return sum(cf / (base ** t) for cf, t in zip(amounts, years))

    # Bracket root across sensible annual rate intervals
    grid = [-0.99, -0.9, -0.75, -0.5, -0.25, -0.1, 0.0, 0.05, 0.15, 0.30, 0.60, 1.0, 2.0, 5.0, 15.0, 50.0]
    lo = hi = None
    prev_r = grid[0]
    prev_v = npv(prev_r)
    for r in grid[1:]:
        v = npv(r)
        if abs(v) < 1e-8:
            return round(r, 6)
        if prev_v * v < 0:
            lo, hi = prev_r, r
            break
        prev_r, prev_v = r, v
    if lo is None or hi is None:
        return None

    flo = npv(lo)
    for _ in range(100):
        mid = (lo + hi) / 2.0
        fmid = npv(mid)
        if abs(fmid) < 1e-9 or (hi - lo) < 1e-9:
            return round(mid, 6)
        if flo * fmid <= 0:
            hi = mid
        else:
            lo, flo = mid, fmid
    return round((lo + hi) / 2.0, 6)


def weekly_returns(df: Optional[pd.DataFrame], cutoff: str, weeks: int = 104) -> pd.Series:
    """Weekly W-FRI percentage returns using `adj_close` (fallback `close`) up to `cutoff`."""
    if df is None or df.empty:
        return pd.Series(dtype=float)
    sub = df[df["date"] <= cutoff].copy()
    if sub.empty:
        return pd.Series(dtype=float)
    col = "adj_close" if "adj_close" in sub.columns else "close"
    s = pd.Series(pd.to_numeric(sub[col], errors="coerce").values, index=pd.to_datetime(sub["date"])).dropna().sort_index()
    if s.empty:
        return pd.Series(dtype=float)
    weekly = s.resample("W-FRI").last().dropna()
    rets = weekly.pct_change().dropna()
    if len(rets) > weeks:
        rets = rets.tail(weeks)
    return rets


def compute_beta_vs_spy(
    stock_df: Optional[pd.DataFrame],
    spy_df: Optional[pd.DataFrame],
    cutoff: str,
    weeks: int = 104,
    min_obs: int = 52,
) -> Optional[float]:
    rs = weekly_returns(stock_df, cutoff, weeks=weeks)
    rm = weekly_returns(spy_df, cutoff, weeks=weeks)
    aligned = pd.concat([rs, rm], axis=1, join="inner").dropna()
    if len(aligned) < min_obs:
        return None
    var_m = float(aligned.iloc[:, 1].var(ddof=1))
    if not (math.isfinite(var_m) and var_m > 0):
        return None
    cov = float(aligned.iloc[:, 0].cov(aligned.iloc[:, 1]))
    beta = cov / var_m
    return round(beta, 2) if math.isfinite(beta) else None


def compute_correlation_matrix(
    tickers: List[str],
    market_data: Dict[str, pd.DataFrame],
    cutoff: str,
    weeks: int = 104,
    min_obs: int = 52,
    amber_thr: float = 0.70,
    red_thr: float = 0.85,
) -> Dict[str, Any]:
    """Computes pairwise 2Y weekly return correlations and flags high-correlation pairs."""
    uniq = sorted({t.upper() for t in tickers if t})
    if len(uniq) < 2:
        return {"tickers": uniq, "matrix": {}, "alerts": []}

    series_map = {t: weekly_returns(market_data.get(t), cutoff, weeks=weeks) for t in uniq}
    matrix: Dict[str, Dict[str, Optional[float]]] = {t: {} for t in uniq}
    alerts: List[Dict[str, Any]] = []

    for i, t1 in enumerate(uniq):
        matrix[t1][t1] = 1.0
        for t2 in uniq[i + 1:]:
            al = pd.concat([series_map[t1], series_map[t2]], axis=1, join="inner").dropna()
            if len(al) < min_obs:
                c = None
            else:
                val = float(al.iloc[:, 0].corr(al.iloc[:, 1]))
                c = round(val, 2) if math.isfinite(val) else None
            matrix[t1][t2] = c
            matrix[t2][t1] = c
            if c is not None and c >= amber_thr:
                level = "red" if c >= red_thr else "amber"
                alerts.append({
                    "ticker_a": t1,
                    "ticker_b": t2,
                    "correlation": c,
                    "observations": int(len(al)),
                    "level": level,
                    "label": i18n.choose("Correlación muy alta", "Very high correlation") if level == "red" else i18n.choose("Correlación alta", "High correlation"),
                })
    alerts.sort(key=lambda x: (-x["correlation"], x["ticker_a"], x["ticker_b"]))
    return {"tickers": uniq, "matrix": matrix, "alerts": alerts}


# ---------------------------------------------------------------------------
# DEEP + Technical + FAST Quality lookup per (cik, strategy_id)
# ---------------------------------------------------------------------------

def latest_fast_quality_map(conn: Optional[sqlite3.Connection] = None) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Reads latest FAST run per strategy from SQLite (`fast_run` + `fast_company_result`)."""
    own_conn = False
    if conn is None:
        from src.db import connect, db_path
        if not db_path().is_file():
            return {}
        conn = connect()
        own_conn = True
    try:
        rows = conn.execute(
            "SELECT fr.cik, f.strategy_id, fr.quality, fr.valuation, fr.vprof, fr.combined "
            "FROM fast_company_result fr JOIN fast_run f ON f.id = fr.fast_run_id "
            "WHERE f.is_latest = 1 AND f.is_control = 0 AND fr.passed_filter = 1"
        ).fetchall()
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in rows:
            out[(str(r["cik"]).zfill(10), str(r["strategy_id"]))] = {
                "quality": r["quality"],
                "valuation": r["valuation"],
                "vprof": r["vprof"],
                "combined": r["combined"],
            }
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        if own_conn:
            conn.close()


_NO_DEEP_KEYS = (
    "analysis_id", "analysis_mode", "low_reliability", "needs_llm_review",
    "deep_cutoff", "discount_rate", "expected_return", "expected_return_at_analysis",
    "weighted_value", "max_acceptable_price", "attractive_low", "attractive_high", "distance_to_max_pct",
    "thesis_state", "alert_level", "alert_label", "risk_level", "fast_quality_fallback", "tech_status",
    "tech_status_es", "basic", "expected_return_color", "entry_blocked", "permission",
)


def deep_run_policy_rate(strategy_id: str) -> float:
    """Required return of a strategy (its DEEP profile), for analyses that did not store it."""
    from src.deep.run import policy
    return policy(strategy_id).discount_rate


def no_deep_snapshot() -> Dict[str, Any]:
    """Same keys as a DEEP snapshot, all empty: screens can read them without special cases."""
    return {"has_deep": False, **{k: None for k in _NO_DEEP_KEYS}}


def _load_basic_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> Optional[Dict[str, Any]]:
    res = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='basic'", (row["id"],)).fetchone()
    if not res:
        return None
    return {**json.loads(res["content"]), "analysis_id": int(row["id"]), "cutoff": row["cutoff"], "mode": row["mode"]}


def latest_basic_sheet(conn: sqlite3.Connection, cik: str, strategy_id: str) -> Optional[Dict[str, Any]]:
    """The basic sheet of the current analysis of `(cik, strategy_id)` when it is mechanical;
    None when there is no analysis or the current one is an LLM analysis."""
    from src.deep.current import current_analysis

    row = current_analysis(conn, cik, strategy_id)
    if not row or row["mode"] != "mechanical":
        return None
    return _load_basic_payload(conn, row)


def _latest_tech_plan_map(conn: sqlite3.Connection, as_of: str) -> Dict[Tuple[str, str, int], Dict[str, Any]]:
    """Batch loader for latest technical_plan per `(cik, strategy_id)` in one query."""
    rows = conn.execute(
        "SELECT cik, strategy_id, analysis_id, plan_status, cutoff FROM technical_plan "
        "WHERE cutoff <= ? ORDER BY cutoff DESC, id DESC", (as_of,)
    )
    exact = {}
    for r in rows:
        exact.setdefault((r["cik"], r["strategy_id"], r["analysis_id"]), dict(r))
    return exact


def deep_snapshot_for_pair(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    current_price_usd: Optional[float],
    as_of: str,
    splits: Optional[List[Tuple[str, float]]] = None,
    *,
    _analysis_row: Any = None,
    _analysis_preloaded: bool = False,
    _needs_llm: Optional[bool] = None,
    _tech_plan_map: Optional[Dict[Tuple[str, str, int], Dict[str, Any]]] = None,
    _bundle: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Loads current finished DEEP analysis for `(cik, strategy_id)` (LLM or mechanical under
    the single prevalence rule) and recalculates expected return at `current_price_usd`."""
    from src.deep.current import current_analysis, pending_llm_triggers

    if not strategy_id or strategy_id in ("UNASSIGNED", "EXTERNAL"):
        return no_deep_snapshot()

    if _analysis_preloaded:
        row = _analysis_row
    else:
        row = current_analysis(conn, cik, strategy_id, cutoff=as_of, exclude_controls=True)
    if not row:
        return no_deep_snapshot()

    aid = int(row["id"])
    amode = row["mode"] or "llm"
    is_mech = amode == "mechanical"
    if is_mech and _bundle is not None:
        raw_basic = _bundle.get("basic")
        basic_payload = ({**raw_basic, "analysis_id": aid, "cutoff": row["cutoff"], "mode": amode} if raw_basic else None)
    else:
        basic_payload = _load_basic_payload(conn, row) if is_mech else None
    needs_llm = bool(_needs_llm) if _needs_llm is not None else bool(pending_llm_triggers(conn, cik, strategy_id))
    sp_list = splits if splits is not None else splits_for_cik(conn, cik)

    try:
        ctx = tech_bridge.load_deep_context(
            conn,
            aid,
            as_of,
            splits=sp_list,
            include_events=False,
            include_triggers=False,
            needs_llm_override=needs_llm,
            _bundle=_bundle,
        )
    except ValueError:
        # Analysis without calculable valuation scenarios (missing market price, or not valuable by this method)
        from src.deep import permission as deep_permission

        perm = deep_permission.evaluate(conn, aid)
        return {
            **no_deep_snapshot(),
            "analysis_id": aid,
            "analysis_mode": amode,
            "low_reliability": is_mech,
            "needs_llm_review": needs_llm,
            "deep_cutoff": row["cutoff"],
            "basic": basic_payload,
            "entry_blocked": True,
            "permission": perm,
        }
    num = ctx.get("numbers") or {}
    if _bundle is not None:
        nd_sig = (_bundle.get("signals") or {}).get("net_debt")
        net_debt = nd_sig["value"] if nd_sig else None
    else:
        nd_row = conn.execute(
            "SELECT value FROM signal WHERE analysis_id=? AND name='net_debt'",
            (aid,),
        ).fetchone()
        net_debt = nd_row["value"] if nd_row else None

    vcfg = load_deep_cfg()["valuation"]
    pol_d = num.get("policy") or {}
    pol = deep_val.Policy(
        float(pol_d.get("discount_rate") or deep_run_policy_rate(strategy_id)),
        float(pol_d.get("terminal_growth", vcfg["terminal_growth"])),
        int(vcfg["explicit_years"]),
        int(vcfg["fade_years"]),
    )

    # `load_deep_context` already split-adjusts per-share valuation ranges up to `as_of`;
    # `recalculate_return` still needs `px_for_recalc` on the DEEP-cutoff share basis.
    post_split = split_factor_between(sp_list, str(row["cutoff"]), as_of)

    max_price = ctx["valuation"]["maximum_acceptable_price"]
    att_lo = ctx["valuation"]["attractive_price_range"]["low"]
    att_hi = ctx["valuation"]["attractive_price_range"]["high"]
    w_val = ctx["valuation"]["weighted_value"]

    px_for_recalc = (current_price_usd * post_split) if current_price_usd is not None else row["price"]
    exp_ret = deep_tracking.recalculate_return(
        num.get("base") or {},
        net_debt,
        num.get("scenarios") or {},
        pol,
        px_for_recalc,
    )
    if exp_ret is None:
        exp_ret = num.get("weighted_return")

    dist_max = (
        round(current_price_usd / max_price - 1.0, 4)
        if (current_price_usd is not None and max_price and max_price > 0)
        else None
    )

    # Trap risk level + FAST quality fallback from deep_selection (0 queries when preloaded in bundle)
    if _bundle is not None:
        prof = deep_report.strategy_profile(strategy_id) if strategy_id else deep_report.default_profile()
        chk_rows = deep_report._checklist({"sig": _bundle.get("signals") or {}, "profile": prof}, prof)
        reds = sum(1 for _, s in chk_rows if s and s["color"] == "red")
        risk_lvl = deep_report.risk_level(reds, prof, chk_rows) or "bajo"
        fast_q = _bundle.get("selection_quality")
    else:
        risk_lvl, fast_q = deep_report.load_risk_and_selection(
            conn, aid, strategy_id, row["fast_run_id"], cik
        )

    # Latest technical plan for this (cik, strategy_id)
    if _tech_plan_map is not None:
        tp = _tech_plan_map.get((cik, strategy_id, aid))
    else:
        tp = conn.execute(
            "SELECT plan_status, cutoff FROM technical_plan WHERE cik=? AND strategy_id=? AND analysis_id=? "
            "AND cutoff<=? ORDER BY cutoff DESC, id DESC LIMIT 1", (cik, strategy_id, aid, as_of),
        ).fetchone()

    rev = ctx["review"]
    return {
        "has_deep": True,
        "analysis_id": aid,
        "analysis_mode": amode,
        "low_reliability": is_mech,
        "needs_llm_review": needs_llm,
        "deep_cutoff": row["cutoff"],
        "discount_rate": pol.discount_rate,
        "expected_return": round(exp_ret, 6) if exp_ret is not None else None,
        "expected_return_at_analysis": num.get("weighted_return"),
        "expected_return_color": deep_report.return_color(exp_ret, pol.discount_rate),
        "weighted_value": w_val,
        "max_acceptable_price": max_price,
        "attractive_low": att_lo,
        "attractive_high": att_hi,
        "distance_to_max_pct": dist_max,
        "thesis_state": rev["thesis_state"],
        "alert_level": int(rev["alert_level"] or 0),
        "alert_label": rev["alert_label"],
        "risk_level": risk_lvl,
        "fast_quality_fallback": fast_q,
        "tech_status": tp["plan_status"] if tp else None,
        "tech_status_es": tech_report.status_label(tp["plan_status"]) if tp else None,
        "basic": basic_payload,
        "entry_blocked": bool((rev.get("permission") or {}).get("blocks_entry")),
        "permission": rev.get("permission"),
    }


# ---------------------------------------------------------------------------
# Position-level accounting & daily TWR engine
# ---------------------------------------------------------------------------

def _price_series_map(df: Optional[pd.DataFrame], col: str = "close") -> Dict[str, float]:
    if df is None or df.empty or col not in df.columns:
        return {}
    return {str(d): float(v) for d, v in zip(df["date"], df[col]) if pd.notna(v) and float(v) > 0}


def _price_on_or_before(price_map: Dict[str, float], sorted_dates: List[str], target: str) -> Optional[float]:
    if not sorted_dates:
        return None
    if target in price_map:
        return price_map[target]
    # Binary search for latest date <= target
    lo, hi = 0, len(sorted_dates) - 1
    ans = None
    while lo <= hi:
        mid = (lo + hi) // 2
        if sorted_dates[mid] <= target:
            ans = sorted_dates[mid]
            lo = mid + 1
        else:
            hi = mid - 1
    return price_map[ans] if ans is not None else None


def _recorded_fx(rows: List[Dict[str, Any]], on_or_before: str, date_key: str) -> Optional[float]:
    """EUR/USD recorded with the user's own trades/dividends (latest on or before a date): the fallback when
    there is no EUR/USD series, instead of converting at parity."""
    best = None
    for r in rows:
        dt = str(r.get(date_key) or "")[:10]
        fx = r.get("fx_eurusd")
        if dt and dt <= on_or_before and fx and float(fx) > 0 and (best is None or dt >= best[0]):
            best = (dt, float(fx))
    return best[1] if best else None


def _compute_twr_series(
    positions: List[Dict[str, Any]],
    trades_by_pos: Dict[int, List[Dict[str, Any]]],
    divs_by_pos: Dict[int, List[Dict[str, Any]]],
    splits_by_cik: Dict[str, List[Tuple[str, float]]],
    market_data: Dict[str, pd.DataFrame],
    fx_df: pd.DataFrame,
    spy_df: Optional[pd.DataFrame],
    as_of: str,
) -> Dict[str, Any]:
    """Exact daily-chained TWR in USD and EUR alongside the S&P 500 (SPY total return).

    Each day: the move of the holdings from the previous close to this close (plus confirmed dividends),
    then every trade of the day in order, each valued at its own price, so a buy and a sell on the same
    day measure the return of the money that was really invested in between. Commissions are a loss."""
    all_trades = [t for ts in trades_by_pos.values() for t in ts if not t.get("voided_at") and t["trade_date"] <= as_of]
    if not all_trades:
        return {
            "twr_usd": None, "twr_eur": None, "spy_twr_usd": None, "spy_twr_eur": None,
            "start_date": None, "series": [], "excluded_dividends": [],
        }

    start_date = min(t["trade_date"] for t in all_trades)
    pos_by_id = {int(p["id"]): p for p in positions}

    # Lookup maps for prices (split-adjusted Close as of `as_of`), SPY adj_close and FX
    px_maps: Dict[str, Tuple[Dict[str, float], List[str]]] = {}
    date_set = {start_date, as_of}
    for p in positions:
        tk = p["ticker"].upper()
        if tk not in px_maps:
            m = _price_series_map(market_data.get(tk), "close")
            sd = sorted(m.keys())
            px_maps[tk] = (m, sd)
            for d in sd:
                if start_date <= d <= as_of:
                    date_set.add(d)
    for t in all_trades:
        date_set.add(t["trade_date"])
    confirmed = [dv for ds in divs_by_pos.values() for dv in ds if dv["status"] == "confirmed"]
    for dv in confirmed:
        dt = dv.get("pay_date") or dv["ex_date"]
        if start_date <= dt <= as_of:
            date_set.add(dt)

    spy_map = _price_series_map(spy_df, "adj_close")
    spy_dates = sorted(spy_map.keys())
    for d in spy_dates:
        if start_date <= d <= as_of:
            date_set.add(d)

    fx_map = {str(d): float(r) for d, r in zip(fx_df["date"], fx_df["rate"])} if (fx_df is not None and not fx_df.empty) else {}
    fx_dates = sorted(fx_map.keys())
    dates = sorted(d for d in date_set if start_date <= d <= as_of)

    def _fx(d: str) -> Optional[float]:
        return _price_on_or_before(fx_map, fx_dates, d) or _recorded_fx(all_trades, d, "trade_date")

    trades_on: Dict[str, List[Dict[str, Any]]] = {}
    for t in sorted(all_trades, key=lambda x: (x["trade_date"], x.get("id") or 0)):
        trades_on.setdefault(t["trade_date"], []).append(t)
    divs_on: Dict[str, List[Dict[str, Any]]] = {}
    for dv in confirmed:
        dt = dv.get("pay_date") or dv["ex_date"]
        if start_date <= dt <= as_of:
            divs_on.setdefault(dt, []).append(dv)

    # Holdings on the `as_of` split-adjusted share basis (matching Yahoo Close, split-adjusted to `as_of`)
    holdings: Dict[int, float] = {int(p["id"]): 0.0 for p in positions}
    last_trade_px: Dict[int, float] = {}

    def _close(pid: int, d: str) -> Optional[float]:
        """Close on or before `d`; without market data, the price of the last trade."""
        pm, sd = px_maps[pos_by_id[pid]["ticker"].upper()]
        px = _price_on_or_before(pm, sd, d)
        return px if px is not None else last_trade_px.get(pid)

    def _value(marks: Dict[int, float]) -> float:
        return sum(sh * marks[pid] for pid, sh in holdings.items() if sh > 1e-9 and marks.get(pid) is not None)

    cum_usd = cum_eur = 1.0
    prev_val_usd = 0.0
    prev_fx: Optional[float] = None
    fx_first = _fx(start_date)
    spy_start_usd = _price_on_or_before(spy_map, spy_dates, start_date)
    spy_start_eur = (spy_start_usd / fx_first) if (spy_start_usd and fx_first) else None
    series: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []

    for d in dates:
        fx_d = _fx(d)
        marks = {pid: _close(pid, d) for pid in holdings}
        # A dividend paid when its position holds no shares (collected after the sale) has no invested
        # capital behind it: it stays out of the TWR and is reported apart in the reconciliation.
        all_day_divs = divs_on.get(d, [])
        day_divs = [dv for dv in all_day_divs if holdings.get(int(dv["position_id"]), 0.0) > 1e-9]
        for dv in all_day_divs:
            if dv not in day_divs:
                rate = float(dv["fx_eurusd"] or fx_d or 0) or None
                excluded.append({"ticker": dv["ticker"], "pay_date": d, "net_usd": round(float(dv["net_usd"]), 2),
                                 "net_eur": round(float(dv["net_usd"]) / rate, 2) if rate else None})
        div_usd = sum(float(dv["net_usd"]) for dv in day_divs)
        div_eur = sum(float(dv["net_usd"]) / float(dv["fx_eurusd"] or fx_d or 0) for dv in day_divs
                      if (dv["fx_eurusd"] or fx_d))

        # 1. Holdings from the previous close to this close (+ dividends): the only step where FX moves
        val = _value(marks)
        if prev_val_usd > 1e-6:
            f = (val + div_usd) / prev_val_usd
            if math.isfinite(f) and f > 0:
                cum_usd *= f
            if fx_d and prev_fx:
                f_e = (val / fx_d + div_eur) / (prev_val_usd / prev_fx)
                if math.isfinite(f_e) and f_e > 0:
                    cum_eur *= f_e

        # 2. Trades of the day in order, each at its own price (same factor in USD and EUR: one FX per day)
        base = val      # value the next sub-period is measured against (includes the commission paid)
        for tr in trades_on.get(d, []):
            pid = int(tr["position_id"])
            fac = split_factor_between(splits_by_cik.get(tr["cik"], []), tr["trade_date"], as_of)
            px_adj = float(tr["price_usd"]) / fac
            marks[pid] = px_adj
            last_trade_px[pid] = px_adj
            before = _value(marks)
            if base > 1e-6:
                f = before / base
                if math.isfinite(f) and f > 0:
                    cum_usd *= f
                    cum_eur *= f
            comm = float(tr["commission_usd"] or 0.0)
            shares = float(tr["shares"]) * fac
            if tr["trade_type"] == "BUY":
                holdings[pid] = holdings.get(pid, 0.0) + shares
                base = _value(marks) + comm
            else:
                if before > 1e-6 and comm:
                    f = (before - comm) / before
                    if math.isfinite(f) and f > 0:
                        cum_usd *= f
                        cum_eur *= f
                holdings[pid] = max(0.0, holdings.get(pid, 0.0) - shares)
                base = _value(marks)

        # 3. Traded positions from their last trade price to this close
        marks = {pid: _close(pid, d) for pid in holdings}
        val_end = _value(marks)
        if trades_on.get(d) and base > 1e-6 and val_end > 0:
            f = val_end / base
            if math.isfinite(f) and f > 0:
                cum_usd *= f
                cum_eur *= f

        prev_val_usd = val_end
        prev_fx = fx_d or prev_fx

        spy_px = _price_on_or_before(spy_map, spy_dates, d)
        spy_r_usd = (spy_px / spy_start_usd - 1.0) if (spy_px and spy_start_usd) else None
        spy_r_eur = ((spy_px / fx_d) / spy_start_eur - 1.0) if (spy_px and spy_start_eur and fx_d) else None
        series.append({
            "date": d,
            "portfolio_twr_usd": round(cum_usd - 1.0, 6),
            "portfolio_twr_eur": round(cum_eur - 1.0, 6) if fx_d else None,
            "spy_twr_usd": round(spy_r_usd, 6) if spy_r_usd is not None else None,
            "spy_twr_eur": round(spy_r_eur, 6) if spy_r_eur is not None else None,
            "value_usd": round(val_end, 2),
            "value_eur": round(val_end / fx_d, 2) if fx_d else None,
        })

    last = series[-1] if series else {}
    return {
        "excluded_dividends": excluded,
        "twr_usd": last.get("portfolio_twr_usd"),
        "twr_eur": last.get("portfolio_twr_eur"),
        "spy_twr_usd": last.get("spy_twr_usd"),
        "spy_twr_eur": last.get("spy_twr_eur"),
        "start_date": start_date,
        "series": series,
    }


def _wealth_bridge(flow: Dict[str, float], value_usd: float, value_eur: float, dividends_eur: float,
                   total_pl_eur: float, fx_now: Optional[float],
                   excluded_dividends: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """From the money put in to today's value, item by item, each computed on its own:
    shares at market = contributions − withdrawals + price + currency (gross amounts at each trade's rate);
    total result = price + currency + dividends − commissions. The residual against the ledger's result
    is shown, not hidden (rounding, or a trade recorded without its own rate)."""
    if not fx_now:
        return None
    price = (value_usd - flow["buy_u"] + flow["sell_u"]) / fx_now
    currency = (flow["buy_u"] - flow["sell_u"]) / fx_now - (flow["buy_e"] - flow["sell_e"])
    rows = {
        "contributions_eur": round(flow["buy_e"], 2),
        "withdrawals_eur": round(-flow["sell_e"], 2),
        "price_effect_eur": round(price, 2),
        "fx_effect_eur": round(currency, 2),
        "dividends_eur": round(dividends_eur, 2),
        "fees_eur": round(-flow["fees_e"], 2),
    }
    explained = rows["price_effect_eur"] + rows["fx_effect_eur"] + rows["dividends_eur"] + rows["fees_eur"]
    end_value = rows["contributions_eur"] + rows["withdrawals_eur"] + rows["price_effect_eur"] + rows["fx_effect_eur"]
    return {
        **rows,
        "market_value_eur": round(value_eur, 2),
        "value_residual_eur": round(value_eur - end_value, 2),
        "total_result_eur": round(total_pl_eur, 2),
        "result_residual_eur": round(total_pl_eur - explained, 2),
        "post_sale_dividends": excluded_dividends,
        "post_sale_dividends_eur": round(sum(d["net_eur"] or 0.0 for d in excluded_dividends), 2),
    }


def _latest_macro_bands(conn: Optional[sqlite3.Connection] = None, as_of: Optional[str] = None) -> Dict[str, float]:
    own_conn = False
    if conn is None:
        from src.db import connect, db_path
        if not db_path().is_file():
            return {}
        conn = connect()
        own_conn = True
    try:
        row = conn.execute(
            "SELECT payload_json FROM macro_snapshot WHERE complete = 1 AND cutoff <= ? ORDER BY cutoff DESC LIMIT 1",
            (as_of or date.today().isoformat(),),
        ).fetchone()
        if not row or not row["payload_json"]:
            return {}
        snap = json.loads(row["payload_json"])
        return dict((snap.get("allocation") or {}).get("suggested_weights") or {})
    except Exception:
        return {}
    finally:
        if own_conn:
            conn.close()


def evaluate_watchlist(
    conn: sqlite3.Connection,
    market_data: Dict[str, pd.DataFrame],
    fx_df: pd.DataFrame,
    as_of: str,
    fast_quality: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluates active and archived Watchlist items with today's price, recalculated DEEP return,
    valuation alerts and Technical status."""
    c = cfg or load_portfolio_cfg()
    near_pct = float(c["watchlist"]["near_ceiling_pct"])
    default_tw = float(c["new_money"]["default_target_position_weight"])
    fq_map = fast_quality if fast_quality is not None else latest_fast_quality_map(conn)
    fx_now = fx_on_date(fx_df, as_of)

    all_rows = [
        dict(r) for r in conn.execute(
            "SELECT w.*, COALESCE(NULLIF(c.name, ''), w.name) AS canonical_name "
            "FROM watchlist_item w LEFT JOIN company c ON c.cik = w.cik "
            "ORDER BY w.ticker, w.strategy_id"
        ).fetchall()
    ]
    active_items: List[Dict[str, Any]] = []
    archived_items: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []

    from src.deep.current import current_analyses, has_pending_llm_trigger, pending_llm_triggers_map

    splits_by_cik = splits_for_ciks(conn, [it["cik"] for it in all_rows])
    llm_triggers_map = pending_llm_triggers_map(conn)
    tech_map = _latest_tech_plan_map(conn, as_of)
    cur_map = {
        (str(a["cik"]), str(a["strategy_id"] or "")): a
        for a in current_analyses(conn, cutoff=as_of, exclude_controls=True)
    }
    wl_aids = [int(cur_map[(it["cik"], it["strategy_id"])]["id"]) for it in all_rows if (it["cik"], it["strategy_id"]) in cur_map]
    bundles = tech_bridge.preload_deep_bundles(conn, wl_aids, as_of)

    open_pos_by_cik = {
        str(r["cik"]): str(r["strategy_id"] or "EXTERNAL")
        for r in conn.execute("SELECT cik, strategy_id FROM portfolio_position WHERE status='open'").fetchall()
    }
    for it in all_rows:
        tk = it["ticker"].upper()
        cik = it["cik"]
        sid = it["strategy_id"]
        splits = splits_by_cik.get(cik, [])
        px, px_date = latest_close(market_data.get(tk), cutoff=as_of)
        arow = cur_map.get((cik, sid))
        deep = deep_snapshot_for_pair(
            conn,
            cik,
            sid,
            px,
            as_of,
            splits=splits,
            _analysis_row=arow,
            _analysis_preloaded=True,
            _needs_llm=has_pending_llm_trigger(llm_triggers_map, cik, sid),
            _tech_plan_map=tech_map,
            _bundle=bundles.get(int(arow["id"])) if arow is not None else None,
        )
        fq = fq_map.get((cik, sid)) or {}
        quality_score = fq.get("quality") if fq.get("quality") is not None else deep.get("fast_quality_fallback")

        eff_ceiling = deep.get("max_acceptable_price")
        if eff_ceiling is not None and it["target_price"] is not None:
            eff_ceiling = min(eff_ceiling, it["target_price"])
        att_hi = deep.get("attractive_high")
        att_lo = deep.get("attractive_low")

        zone = "sin_deep"
        zone_color = "none"
        zone_label = i18n.choose("Sin tesis DEEP", "No DEEP thesis")
        if px is not None and eff_ceiling is not None and eff_ceiling > 0:
            if att_hi is not None and px <= min(att_hi, eff_ceiling):
                zone, zone_color, zone_label = "attractive", "green", i18n.choose("En rango atractivo", "In attractive range")
            elif px <= eff_ceiling:
                zone, zone_color, zone_label = "below_ceiling", "green", i18n.choose("Bajo precio máximo", "Below max price")
            elif px <= eff_ceiling * (1.0 + near_pct):
                zone, zone_color, zone_label = "near_ceiling", "amber", i18n.choose("Cerca del techo", "Near ceiling")
            else:
                zone, zone_color, zone_label = "above_ceiling", "red", i18n.choose("Sobre precio máximo", "Above max price")
        elif deep.get("has_deep"):
            zone, zone_color, zone_label = "no_price", "none", i18n.choose("Sin precio reciente", "No recent price")
        elif (deep.get("permission") or {}).get("status") == "not_valuable":
            zone, zone_color, zone_label = "not_valuable", "red", i18n.choose("No valorable por este método", "Not valuable by this method")
        elif deep.get("basic"):
            zone, zone_color, zone_label = "basic_only", "none", i18n.choose("Ficha básica sin LLM: sin techo", "Basic no-LLM sheet: no ceiling")

        dist_eff = round(px / eff_ceiling - 1.0, 4) if (px is not None and eff_ceiling and eff_ceiling > 0) else None
        max_p_val = deep.get("max_acceptable_price")
        above_max = bool(px is not None and max_p_val is not None and max_p_val > 0 and px > max_p_val)
        open_sid = open_pos_by_cik.get(cik)
        in_pf_same = bool(open_sid and open_sid == sid)
        in_pf_other = (
            {"strategy_id": open_sid, "strategy_label": strategy_label(open_sid, conn=conn)}
            if (open_sid and open_sid != sid)
            else None
        )
        raw_tw = it.get("target_weight")
        eff_tw = float(raw_tw) if (raw_tw is not None and float(raw_tw) > 0) else default_tw
        enriched = {
            **it,
            "name": it.get("canonical_name") or it.get("name") or tk,
            "effective_target_weight": round(eff_tw, 4),
            "is_custom_target_weight": bool(raw_tw is not None and float(raw_tw) > 0),
            "strategy_label": strategy_label(sid, conn=conn),
            "price_usd": px,
            "price_date": px_date,
            "fx_eurusd": fx_now,
            "has_deep": deep.get("has_deep", False),
            "entry_blocked": bool(deep.get("entry_blocked")),
            "entry_block_cause": " · ".join(((deep.get("permission") or {}).get("causes") or [])) or None,
            "analysis_id": deep.get("analysis_id"),
            "deep_cutoff": deep.get("deep_cutoff"),
            "expected_return": deep.get("expected_return"),
            "expected_return_color": deep.get("expected_return_color"),
            "discount_rate": deep.get("discount_rate"),
            "max_acceptable_price": max_p_val,
            "effective_ceiling": eff_ceiling,
            "above_max_price": above_max,
            "in_portfolio": bool(open_sid),
            "in_portfolio_same_strategy": in_pf_same,
            "in_portfolio_other_strategy": in_pf_other,
            "attractive_low": att_lo,
            "attractive_high": att_hi,
            "distance_to_max_pct": dist_eff,
            "thesis_state": deep.get("thesis_state"),
            "alert_level": deep.get("alert_level"),
            "alert_label": deep.get("alert_label"),
            "risk_level": deep.get("risk_level"),
            "tech_status": deep.get("tech_status"),
            "tech_status_es": deep.get("tech_status_es"),
            "basic": deep.get("basic"),
            "fast_quality": quality_score,
            "zone": zone,
            "zone_color": zone_color,
            "zone_label": zone_label,
        }
        if it["status"] == "active":
            if deep.get("tech_status"):
                from src.portfolio.allocator import recompute_live_technical_plan
                live = recompute_live_technical_plan(conn, cik, sid, as_of, px, target_position_weight=eff_tw, price_date=px_date)
                enriched["tech_status"] = (live["plan"] or {}).get("plan_status")
                enriched["tech_status_es"] = live.get("plan_status_es") or live.get("reason")
            active_items.append(enriched)
            if zone in ("attractive", "below_ceiling"):
                alerts.append({
                    "kind": "watchlist_price",
                    "severity": "green",
                    "ticker": tk,
                    "strategy_id": sid,
                    "title": f"{tk} ({strategy_label(sid, conn=conn)}) — {zone_label}",
                    "detail": (
                        i18n.choose(
                            f"Cotiza a {F.price(px)} frente a techo {F.price(eff_ceiling)} ",
                            f"Trades at {F.price(px)} vs ceiling {F.price(eff_ceiling)} ",
                        )
                        + (
                            i18n.choose(
                                f"(rentabilidad esperada hoy {F.pct(deep['expected_return'])}).",
                                f"(expected return today {F.pct(deep['expected_return'])}).",
                            )
                            if deep.get("expected_return") is not None else "."
                        )
                    ),
                    "url": f"/company/{tk}?strategy={sid}",
                })
            if deep.get("alert_level") is not None and deep["alert_level"] >= 2:
                alerts.append({
                    "kind": "deep_alert",
                    "severity": "red" if deep["alert_level"] >= 3 else "amber",
                    "ticker": tk,
                    "strategy_id": sid,
                    "title": i18n.choose(
                        f"{tk} (Watchlist) — Alerta DEEP nivel {deep['alert_level']} ({deep['alert_label']})",
                        f"{tk} (Watchlist) — DEEP alert level {deep['alert_level']} ({deep['alert_label']})",
                    ),
                    "detail": i18n.choose(
                        f"Estado de tesis: {thesis_state_word(deep['thesis_state'])}.",
                        f"Thesis state: {thesis_state_word(deep['thesis_state'])}.",
                    ),
                    "url": f"/company/{tk}?strategy={sid}&tab=deep",
                })
        else:
            archived_items.append(enriched)

    active_items.sort(key=lambda x: -(x["expected_return"] if x["expected_return"] is not None else -999.0))
    return {
        "as_of": as_of,
        "active": active_items,
        "unique_companies_count": len({x["cik"] for x in active_items}),
        "archived": archived_items,
        "alerts": alerts,
    }


def evaluate_portfolio(
    conn: sqlite3.Connection,
    market_data: Dict[str, pd.DataFrame],
    fx_df: pd.DataFrame,
    spy_df: Optional[pd.DataFrame],
    as_of: str,
    fast_quality: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    cfg: Optional[Dict[str, Any]] = None,
    cash_eur: Optional[float] = None,
) -> Dict[str, Any]:
    """Full deterministic portfolio evaluation: past (EUR/USD, TWR vs SPY, MWR), future (DEEP
    expected return today), structure (strategy vs Macro bands, FF12/FF48, concentration) and risks
    (weighted beta vs SPY, high-correlation alerts).

    Position and sector weights (and their concentration alerts) are measured on the total capital:
    shares plus the cash the user declares in Ajustes (`cash_eur`). The strategy mix, the expected
    return and the beta are weighted over the shares only."""
    from src import user_settings

    c = cfg or load_portfolio_cfg()
    cash_eur = float(user_settings.value("cash_eur") if cash_eur is None else cash_eur)
    rcfg = c["risk"]
    fq_map = fast_quality if fast_quality is not None else latest_fast_quality_map(conn)
    positions = [dict(r) for r in conn.execute("SELECT * FROM portfolio_position ORDER BY status DESC, ticker").fetchall()]
    all_trades = [
        dict(r) for r in conn.execute(
            "SELECT * FROM portfolio_trade WHERE voided_at IS NULL ORDER BY trade_date ASC, id ASC"
        ).fetchall()
    ]
    all_divs = [
        dict(r) for r in conn.execute(
            "SELECT * FROM portfolio_dividend ORDER BY ex_date DESC, id DESC"
        ).fetchall()
    ]
    trades_by_pos: Dict[int, List[Dict[str, Any]]] = {}
    for tr in all_trades:
        trades_by_pos.setdefault(int(tr["position_id"]), []).append(tr)

    divs_by_pos: Dict[int, List[Dict[str, Any]]] = {}
    for dv in all_divs:
        divs_by_pos.setdefault(int(dv["position_id"]), []).append(dv)

    # EUR/USD of the cutoff; without the series, the rate recorded with the user's last trade (flagged),
    # never parity. Without either there is nothing in EUR to value but the cash.
    fx_now = fx_on_date(fx_df, as_of)
    fx_source = "series" if fx_now else None
    fx_date: Optional[str] = None
    if fx_now and fx_df is not None and not fx_df.empty:
        prior = fx_df[fx_df["date"] <= as_of]
        fx_date = str(prior["date"].iloc[-1]) if not prior.empty else None
    if not fx_now:
        fx_now = _recorded_fx([t for t in all_trades if t["trade_date"] <= as_of], as_of, "trade_date")
        fx_source = "last_trade" if fx_now else None
    mcfg = c["market"]
    fx_age_days = (date.fromisoformat(as_of) - date.fromisoformat(fx_date)).days if fx_date else None
    fx_stale = bool(fx_now) and (fx_source == "last_trade" or fx_age_days is None
                                 or fx_age_days > int(mcfg["max_fx_age_days"]))

    from src.financials import splits as splits_reg
    from src.deep.current import current_analyses, has_pending_llm_trigger, pending_llm_triggers_map

    splits_by_cik = splits_for_ciks(conn, [pos["cik"] for pos in positions])
    llm_triggers_map = pending_llm_triggers_map(conn)
    tech_map = _latest_tech_plan_map(conn, as_of)
    cur_map = {
        (str(a["cik"]), str(a["strategy_id"] or "")): a
        for a in current_analyses(conn, cutoff=as_of, exclude_controls=True)
    }
    pf_aids = [int(cur_map[(p["cik"], p["strategy_id"] or "EXTERNAL")]["id"]) for p in positions if (p["cik"], p["strategy_id"] or "EXTERNAL") in cur_map]
    bundles = tech_bridge.preload_deep_bundles(conn, pf_aids, as_of)

    open_positions: List[Dict[str, Any]] = []
    closed_positions: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []

    total_value_usd = 0.0
    total_value_eur = 0.0
    total_cost_open_usd = 0.0
    total_cost_open_eur = 0.0
    total_realized_usd = 0.0
    total_realized_eur = 0.0
    total_div_net_usd = 0.0
    total_div_net_eur = 0.0
    total_buy_inflow_usd = 0.0
    total_buy_inflow_eur = 0.0

    xirr_flows_usd: List[Tuple[str, float]] = []
    xirr_flows_eur: List[Tuple[str, float]] = []
    # Wealth bridge ledger: gross trade amounts (USD and EUR at each trade's rate) and commissions apart
    flow = {"buy_u": 0.0, "buy_e": 0.0, "sell_u": 0.0, "sell_e": 0.0, "fees_e": 0.0}

    for pos in positions:
        pid = int(pos["id"])
        cik = pos["cik"]
        tk = pos["ticker"].upper()
        sid = pos["strategy_id"] or "EXTERNAL"
        splits = splits_by_cik.get(cik, [])
        p_trades = [t for t in trades_by_pos.get(pid, []) if t["trade_date"] <= as_of]
        p_divs = [d for d in divs_by_pos.get(pid, []) if d["status"] == "confirmed" and (d.get("pay_date") or d["ex_date"]) <= as_of]

        held_shares = 0.0
        cost_basis_usd = 0.0
        cost_basis_eur = 0.0
        realized_usd = 0.0
        realized_eur = 0.0
        pos_buy_usd = 0.0
        pos_buy_eur = 0.0
        last_trade_price_adj: Optional[float] = None

        for tr in p_trades:
            fac = split_factor_between(splits, tr["trade_date"], as_of)
            adj_sh = float(tr["shares"]) * fac
            gross = float(tr["shares"]) * float(tr["price_usd"])
            comm = float(tr["commission_usd"] or 0.0)
            tfx = float(tr["fx_eurusd"] or fx_now)
            last_trade_price_adj = float(tr["price_usd"]) / fac
            side = "buy" if tr["trade_type"] == "BUY" else "sell"
            flow[f"{side}_u"] += gross
            flow[f"{side}_e"] += gross / tfx
            flow["fees_e"] += comm / tfx
            if tr["trade_type"] == "BUY":
                cost_u = gross + comm
                cost_e = cost_u / tfx
                held_shares += adj_sh
                cost_basis_usd += cost_u
                cost_basis_eur += cost_e
                pos_buy_usd += cost_u
                pos_buy_eur += cost_e
                xirr_flows_usd.append((tr["trade_date"], -cost_u))
                xirr_flows_eur.append((tr["trade_date"], -cost_e))
            else:
                frac = min(1.0, adj_sh / held_shares) if held_shares > 1e-9 else 1.0
                rem_u = cost_basis_usd * frac
                rem_e = cost_basis_eur * frac
                proc_u = gross - comm
                proc_e = proc_u / tfx
                realized_usd += proc_u - rem_u
                realized_eur += proc_e - rem_e
                cost_basis_usd = max(0.0, cost_basis_usd - rem_u)
                cost_basis_eur = max(0.0, cost_basis_eur - rem_e)
                held_shares = max(0.0, held_shares - adj_sh)
                xirr_flows_usd.append((tr["trade_date"], proc_u))
                xirr_flows_eur.append((tr["trade_date"], proc_e))

        div_u = sum(float(d["net_usd"]) for d in p_divs)
        div_e = sum(float(d["net_usd"]) / float(d["fx_eurusd"] or fx_now) for d in p_divs)
        for d in p_divs:
            ddt = d.get("pay_date") or d["ex_date"]
            xirr_flows_usd.append((ddt, float(d["net_usd"])))
            xirr_flows_eur.append((ddt, float(d["net_usd"]) / float(d["fx_eurusd"] or fx_now)))

        px, px_date = latest_close(market_data.get(tk), cutoff=as_of)
        eff_px = px if px is not None else last_trade_price_adj
        is_open = held_shares > 1e-6          # on `as_of` (a position closed later was still open then)
        from src.fetch.sessions import price_age_sessions
        px_age = price_age_sessions(px_date, as_of)

        mkt_u = (held_shares * eff_px) if (is_open and eff_px is not None) else 0.0
        mkt_e = mkt_u / fx_now if fx_now else 0.0
        unreal_u = (mkt_u - cost_basis_usd) if is_open else 0.0
        unreal_e = (mkt_e - cost_basis_eur) if is_open else 0.0

        total_pl_u = unreal_u + realized_usd + div_u
        total_pl_e = unreal_e + realized_eur + div_e
        stock_eff_e = (unreal_u + realized_usd) / fx_now if fx_now else 0.0
        fx_eff_e = total_pl_e - stock_eff_e - div_e

        ret_usd = (total_pl_u / pos_buy_usd) if pos_buy_usd > 1e-6 else None
        ret_eur = (total_pl_e / pos_buy_eur) if pos_buy_eur > 1e-6 else None
        avg_cost_usd = (cost_basis_usd / held_shares) if held_shares > 1e-6 else None

        arow = cur_map.get((cik, sid))
        deep = deep_snapshot_for_pair(
            conn,
            cik,
            sid,
            eff_px,
            as_of,
            splits=splits,
            _analysis_row=arow,
            _analysis_preloaded=True,
            _needs_llm=has_pending_llm_trigger(llm_triggers_map, cik, sid),
            _tech_plan_map=tech_map,
            _bundle=bundles.get(int(arow["id"])) if arow is not None else None,
        )
        beta = compute_beta_vs_spy(
            market_data.get(tk), spy_df, as_of,
            weeks=int(rcfg["beta_weeks"]), min_obs=int(rcfg["beta_min_observations"]),
        ) if is_open else None
        fq = fq_map.get((cik, sid)) or {}
        quality_score = fq.get("quality") if fq.get("quality") is not None else deep.get("fast_quality_fallback")

        rec = {
            **pos,
            "strategy_label": strategy_label(sid, conn=conn),
            "shares": round(held_shares, 6),
            "avg_cost_usd": round(avg_cost_usd, 2) if avg_cost_usd is not None else None,
            "price_usd": eff_px,
            "price_date": px_date,
            "price_source": "market" if px is not None else ("last_trade" if eff_px is not None else None),
            "price_age_sessions": px_age,
            "price_stale": px is None or (px_age is not None and px_age > int(mcfg["max_price_age_sessions"])),
            "market_value_usd": round(mkt_u, 2),
            "market_value_eur": round(mkt_e, 2),
            "cost_basis_usd": round(cost_basis_usd, 2),
            "cost_basis_eur": round(cost_basis_eur, 2),
            "unrealized_usd": round(unreal_u, 2),
            "unrealized_eur": round(unreal_e, 2),
            "realized_usd": round(realized_usd, 2),
            "realized_eur": round(realized_eur, 2),
            "dividends_net_usd": round(div_u, 2),
            "dividends_net_eur": round(div_e, 2),
            "total_pl_usd": round(total_pl_u, 2),
            "total_pl_eur": round(total_pl_e, 2),
            "stock_effect_eur": round(stock_eff_e, 2),
            "fx_effect_eur": round(fx_eff_e, 2),
            "return_usd": round(ret_usd, 4) if ret_usd is not None else None,
            "return_eur": round(ret_eur, 4) if ret_eur is not None else None,
            "weight": 0.0,
            "has_deep": deep.get("has_deep", False),
            "entry_blocked": bool(deep.get("entry_blocked")),
            "entry_block_cause": " · ".join(((deep.get("permission") or {}).get("causes") or [])) or None,
            "analysis_id": deep.get("analysis_id"),
            "deep_cutoff": deep.get("deep_cutoff"),
            "expected_return": deep.get("expected_return"),
            "expected_return_color": deep.get("expected_return_color"),
            "discount_rate": deep.get("discount_rate"),
            "max_acceptable_price": deep.get("max_acceptable_price"),
            "distance_to_max_pct": deep.get("distance_to_max_pct"),
            "thesis_state": deep.get("thesis_state"),
            "alert_level": deep.get("alert_level"),
            "alert_label": deep.get("alert_label"),
            "risk_level": deep.get("risk_level"),
            "tech_status": deep.get("tech_status"),
            "tech_status_es": deep.get("tech_status_es"),
            "basic": deep.get("basic"),
            "fast_quality": quality_score,
            "beta": beta,
            "trades_count": len(p_trades),
        }

        total_realized_usd += realized_usd
        total_realized_eur += realized_eur
        total_div_net_usd += div_u
        total_div_net_eur += div_e
        total_buy_inflow_usd += pos_buy_usd
        total_buy_inflow_eur += pos_buy_eur

        if is_open:
            total_value_usd += mkt_u
            total_value_eur += mkt_e
            total_cost_open_usd += cost_basis_usd
            total_cost_open_eur += cost_basis_eur
            open_positions.append(rec)
        else:
            closed_positions.append(rec)

    if total_value_usd > 1e-6:
        xirr_flows_usd.append((as_of, total_value_usd))
        xirr_flows_eur.append((as_of, total_value_eur))

    # Assign weights & check single-name concentration + DEEP alerts + valuation ceiling
    deep_w_sum = 0.0
    deep_ret_num = 0.0
    deep_rate_num = 0.0
    beta_w_sum = 0.0
    beta_num = 0.0
    by_strategy: Dict[str, Dict[str, Any]] = {}
    by_sector_ff12: Dict[str, Dict[str, Any]] = {}
    by_sector_ff48: Dict[str, Dict[str, Any]] = {}

    w_amber = float(rcfg["position_weight_amber"])
    w_red = float(rcfg["position_weight_red"])
    sec_alert = float(rcfg["sector_weight_alert"])
    default_tw = float(c["new_money"]["default_target_position_weight"])
    cash_usd = cash_eur * fx_now if fx_now else 0.0
    capital_usd = total_value_usd + cash_usd

    for p in open_positions:
        w = (p["market_value_usd"] / capital_usd) if capital_usd > 1e-6 else 0.0
        w_stock = (p["market_value_usd"] / total_value_usd) if total_value_usd > 1e-6 else 0.0
        p["weight"] = w
        p["weight_in_shares"] = round(w_stock, 4)
        raw_tw = p.get("target_weight")
        eff_tw = float(raw_tw) if (raw_tw is not None and float(raw_tw) > 0) else default_tw
        p["effective_target_weight"] = round(eff_tw, 4)
        p["is_custom_target_weight"] = bool(raw_tw is not None and float(raw_tw) > 0)
        p["position_fill_pct"] = round(w / eff_tw, 4) if eff_tw > 0 else 0.0
        p["concentration_level"] = "red" if w >= w_red else "amber" if w >= w_amber else "none"

        if p["price_stale"]:
            alerts.append({
                "kind": "stale_price",
                "severity": "amber",
                "ticker": p["ticker"],
                "title": i18n.choose(
                    f"{p['ticker']}: precio sin actualizar",
                    f"{p['ticker']}: price not up to date",
                ),
                "detail": (i18n.choose(
                    f"Último cierre del {p['price_date']}, {p['price_age_sessions']} sesiones atrás "
                    f"(aviso a partir de {mcfg['max_price_age_sessions']}). Pesos y valor usan ese cierre.",
                    f"Last close on {p['price_date']}, {p['price_age_sessions']} sessions ago "
                    f"(warning beyond {mcfg['max_price_age_sessions']}). Weights and value use that close.",
                ) if p["price_source"] == "market" else i18n.choose(
                    "Sin cotización descargada: se valora al precio de tu última operación.",
                    "No downloaded quote: valued at the price of your last trade.",
                )),
                "url": "/portfolio",
            })
        if p["concentration_level"] in ("amber", "red"):
            alerts.append({
                "kind": "concentration_position",
                "severity": p["concentration_level"],
                "ticker": p["ticker"],
                "title": i18n.choose(
                    f"{p['ticker']} pesa el {F.pct(w)} de tu capital",
                    f"{p['ticker']} is {F.pct(w)} of your capital",
                ),
                "detail": i18n.choose(
                    f"Supera el umbral de vigilancia ({F.pct(w_red, 0)} rojo / {F.pct(w_amber, 0)} ámbar) sobre acciones + liquidez.",
                    f"Exceeds the monitoring threshold ({F.pct(w_red, 0)} red / {F.pct(w_amber, 0)} amber) on stocks + cash.",
                ),
                "url": f"/company/{p['ticker']}?strategy={p['strategy_id']}",
            })

        if p["has_deep"] and p["expected_return"] is not None:
            deep_w_sum += w_stock
            deep_ret_num += w_stock * p["expected_return"]
            deep_rate_num += w_stock * p["discount_rate"]
        if p["beta"] is not None:
            beta_w_sum += w_stock
            beta_num += w_stock * p["beta"]

        if p["has_deep"] and p["max_acceptable_price"] and p["price_usd"] and p["price_usd"] > p["max_acceptable_price"]:
            alerts.append({
                "kind": "above_ceiling",
                "severity": "amber",
                "ticker": p["ticker"],
                "title": i18n.choose(
                    f"{p['ticker']} cotiza por encima de su techo de valoración DEEP",
                    f"{p['ticker']} trades above its DEEP valuation ceiling",
                ),
                "detail": i18n.choose(
                    f"Precio actual {F.price(p['price_usd'])} frente a techo {F.price(p['max_acceptable_price'])} ({F.pct(p['distance_to_max_pct'], 1, True)}).",
                    f"Current price {F.price(p['price_usd'])} vs ceiling {F.price(p['max_acceptable_price'])} ({F.pct(p['distance_to_max_pct'], 1, True)}).",
                ),
                "url": f"/company/{p['ticker']}?strategy={p['strategy_id']}&tab=deep",
            })
        if p["alert_level"] is not None and p["alert_level"] >= 2:
            alerts.append({
                "kind": "deep_alert",
                "severity": "red" if p["alert_level"] >= 3 else "amber",
                "ticker": p["ticker"],
                "title": i18n.choose(
                    f"{p['ticker']} — Alerta de tesis nivel {p['alert_level']} ({p['alert_label']})",
                    f"{p['ticker']} — Thesis alert level {p['alert_level']} ({p['alert_label']})",
                ),
                "detail": i18n.choose(
                    f"Estado de tesis: {thesis_state_word(p['thesis_state'])}.",
                    f"Thesis state: {thesis_state_word(p['thesis_state'])}.",
                ),
                "url": f"/company/{p['ticker']}?strategy={p['strategy_id']}&tab=deep",
            })
        for notice in splits_reg.portfolio_notices(p["cik"], after=p["opened_at"], up_to=as_of):
            ev_kind = (
                i18n.choose("dividendo en acciones de otra clase", "stock dividend of another share class")
                if notice["event_type"] == "other_class_dividend"
                else i18n.choose("escisión", "spin-off")
            )
            alerts.append({
                "kind": "corporate_action_notice",
                "severity": "amber",
                "ticker": p["ticker"],
                "title": i18n.choose(
                    f"{p['ticker']} — Evento corporativo ({ev_kind}) el {notice['effective_date']}",
                    f"{p['ticker']} — Corporate action ({ev_kind}) on {notice['effective_date']}",
                ),
                "detail": i18n.choose(
                    f"No se multiplican las acciones de {p['ticker']} automáticamente; revisa si recibiste un ticker nuevo.",
                    f"Shares of {p['ticker']} are not multiplied automatically; check if you received a new ticker.",
                ),
                "url": "/portfolio",
            })

        sid = p["strategy_id"] or "EXTERNAL"
        st_b = by_strategy.setdefault(sid, {"strategy_id": sid, "label": strategy_label(sid, conn=conn), "value_eur": 0.0, "weight": 0.0, "count": 0})
        st_b["value_eur"] += p["market_value_eur"]
        st_b["weight"] += w_stock
        st_b["count"] += 1

        s12 = p.get("industry_ff12") or "Other"
        b12 = by_sector_ff12.setdefault(s12, {"sector": s12, "value_eur": 0.0, "weight": 0.0, "count": 0})
        b12["value_eur"] += p["market_value_eur"]
        b12["weight"] += w
        b12["count"] += 1

        s48 = p.get("industry_ff48") or "Other"
        b48 = by_sector_ff48.setdefault(s48, {"industry": s48, "value_eur": 0.0, "weight": 0.0, "count": 0})
        b48["value_eur"] += p["market_value_eur"]
        b48["weight"] += w
        b48["count"] += 1

    open_positions.sort(key=lambda x: (-x["weight"], x["ticker"]))

    # Strategy weights vs Macro orientation bands
    macro_bands = _latest_macro_bands(conn, as_of)
    band_dev = float(rcfg["strategy_macro_band_deviation"])
    strategy_rows: List[Dict[str, Any]] = []
    all_sids = list(dict.fromkeys(list(macro_bands.keys()) + list(by_strategy.keys())))
    for sid in all_sids:
        cur = by_strategy.get(sid, {"strategy_id": sid, "label": strategy_label(sid, conn=conn), "value_eur": 0.0, "weight": 0.0, "count": 0})
        target = macro_bands.get(sid)
        diff = round(cur["weight"] - target, 4) if target is not None else None
        flagged = bool(diff is not None and abs(diff) >= band_dev and total_value_usd > 0)
        strategy_rows.append({
            "strategy_id": sid,
            "label": cur["label"],
            "value_eur": round(cur["value_eur"], 2),
            "weight": round(cur["weight"], 4),
            "macro_target": round(target, 4) if target is not None else None,
            "diff": diff,
            "flagged": flagged,
            "count": cur["count"],
        })

    sector_ff12_rows = sorted(by_sector_ff12.values(), key=lambda x: -x["weight"])
    for r in sector_ff12_rows:
        r["value_eur"] = round(r["value_eur"], 2)
        r["weight"] = round(r["weight"], 4)
        r["alert"] = r["weight"] >= sec_alert
        if r["alert"]:
            alerts.append({
                "kind": "concentration_sector",
                "severity": "amber",
                "ticker": r["sector"],
                "title": i18n.choose(
                    f"El sector {sector_label(r['sector'])} pesa el {F.pct(r['weight'])} de tu capital",
                    f"Sector {sector_label(r['sector'])} is {F.pct(r['weight'])} of your capital",
                ),
                "detail": i18n.choose(
                    f"Supera el umbral sectorial del {F.pct(sec_alert, 0)} sobre acciones + liquidez ({r['count']} posiciones).",
                    f"Exceeds the {F.pct(sec_alert, 0)} sector threshold on stocks + cash ({r['count']} positions).",
                ),
                "url": "/portfolio",
            })

    sector_ff48_rows = sorted(by_sector_ff48.values(), key=lambda x: -x["weight"])
    for r in sector_ff48_rows:
        r["value_eur"] = round(r["value_eur"], 2)
        r["weight"] = round(r["weight"], 4)

    # Pairwise weekly correlations among open positions
    corr = compute_correlation_matrix(
        [p["ticker"] for p in open_positions],
        market_data,
        as_of,
        weeks=int(rcfg["beta_weeks"]),
        min_obs=int(rcfg["correlation_min_observations"]),
        amber_thr=float(rcfg["correlation_amber"]),
        red_thr=float(rcfg["correlation_red"]),
    )
    for ca in corr["alerts"]:
        alerts.append({
            "kind": "correlation",
            "severity": ca["level"],
            "ticker": f"{ca['ticker_a']}/{ca['ticker_b']}",
            "title": i18n.choose(
                f"{ca['label']}: {ca['ticker_a']} y {ca['ticker_b']} ({F.num(ca['correlation'], 2)})",
                f"{ca['label']}: {ca['ticker_a']} and {ca['ticker_b']} ({F.num(ca['correlation'], 2)})",
            ),
            "detail": i18n.choose(
                f"Correlación semanal de 2 años sobre {ca['observations']} semanas; riesgo de exposición duplicada.",
                f"2-year weekly correlation over {ca['observations']} weeks; risk of overlapping exposure.",
            ),
            "url": "/portfolio",
        })

    # Portfolio-level past performance (TWR vs SPY + MWR/XIRR + EUR/USD decomposition)
    twr = _compute_twr_series(positions, trades_by_pos, divs_by_pos, splits_by_cik, market_data, fx_df, spy_df, as_of)
    mwr_usd = xirr(xirr_flows_usd)
    mwr_eur = xirr(xirr_flows_eur)
    span_days = (date.fromisoformat(as_of) - date.fromisoformat(twr["start_date"])).days if twr.get("start_date") else 0

    total_unreal_usd = total_value_usd - total_cost_open_usd
    total_unreal_eur = total_value_eur - total_cost_open_eur
    total_pl_usd = total_unreal_usd + total_realized_usd + total_div_net_usd
    total_pl_eur = total_unreal_eur + total_realized_eur + total_div_net_eur
    stock_effect_eur = (total_unreal_usd + total_realized_usd) / fx_now if fx_now else 0.0
    fx_effect_eur = total_pl_eur - stock_effect_eur - total_div_net_eur

    bridge = _wealth_bridge(flow, total_value_usd, total_value_eur, total_div_net_eur, total_pl_eur, fx_now,
                            twr.get("excluded_dividends") or [])

    weighted_exp_ret = round(deep_ret_num / deep_w_sum, 6) if deep_w_sum > 1e-6 else None
    weighted_rate = deep_rate_num / deep_w_sum if deep_w_sum > 1e-6 else None
    weighted_beta = round(beta_num / beta_w_sum, 2) if beta_w_sum > 1e-6 else None

    proposed_dividends = [d for d in all_divs if d["status"] == "proposed"]
    confirmed_dividends = [d for d in all_divs if d["status"] == "confirmed"]

    return {
        "as_of": as_of,
        "fx_eurusd": round(fx_now, 4) if fx_now else None,
        "fx_source": fx_source,
        "fx_date": fx_date,
        "fx_age_days": fx_age_days,
        "fx_stale": fx_stale,
        "summary": {
            "open_count": len(open_positions),
            "closed_count": len(closed_positions),
            "total_value_usd": round(total_value_usd, 2),
            "total_value_eur": round(total_value_eur, 2),
            "cash_eur": round(cash_eur, 2),
            "capital_eur": round(total_value_eur + cash_eur, 2),
            "cash_weight": round(cash_usd / capital_usd, 4) if capital_usd > 1e-6 else None,
            "cost_basis_usd": round(total_cost_open_usd, 2),
            "cost_basis_eur": round(total_cost_open_eur, 2),
            "unrealized_usd": round(total_unreal_usd, 2),
            "unrealized_eur": round(total_unreal_eur, 2),
            "realized_usd": round(total_realized_usd, 2),
            "realized_eur": round(total_realized_eur, 2),
            "dividends_net_usd": round(total_div_net_usd, 2),
            "dividends_net_eur": round(total_div_net_eur, 2),
            "total_pl_usd": round(total_pl_usd, 2),
            "total_pl_eur": round(total_pl_eur, 2),
            "stock_effect_eur": round(stock_effect_eur, 2),
            "fx_effect_eur": round(fx_effect_eur, 2),
            "total_return_usd": round(total_pl_usd / total_buy_inflow_usd, 4) if total_buy_inflow_usd > 1e-6 else None,
            "total_return_eur": round(total_pl_eur / total_buy_inflow_eur, 4) if total_buy_inflow_eur > 1e-6 else None,
            "twr_usd": twr["twr_usd"],
            "twr_eur": twr["twr_eur"],
            "spy_twr_usd": twr["spy_twr_usd"],
            "spy_twr_eur": twr["spy_twr_eur"],
            "excess_vs_spy_eur": (
                round(twr["twr_eur"] - twr["spy_twr_eur"], 6)
                if (twr["twr_eur"] is not None and twr["spy_twr_eur"] is not None)
                else None
            ),
            "excess_vs_spy_usd": (
                round(twr["twr_usd"] - twr["spy_twr_usd"], 6)
                if (twr["twr_usd"] is not None and twr["spy_twr_usd"] is not None)
                else None
            ),
            "mwr_usd": mwr_usd,
            "mwr_eur": mwr_eur,
            "span_days": span_days,
            "mwr_short_period": 0 < span_days < 30,
            "weighted_expected_return": weighted_exp_ret,
            "weighted_expected_return_color": (deep_report.return_color(weighted_exp_ret, weighted_rate)
                                               if weighted_rate is not None else None),
            "deep_coverage_weight": round(deep_w_sum, 4),
            "without_deep_weight": round(max(0.0, 1.0 - deep_w_sum), 4) if total_value_usd > 0 else 0.0,
            "weighted_beta": weighted_beta,
            "beta_coverage_weight": round(beta_w_sum, 4),
            "proposed_dividends_count": len(proposed_dividends),
        },
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "trades": list(reversed(all_trades)),
        "voided_trades": [dict(r) for r in conn.execute(
            "SELECT * FROM portfolio_trade WHERE voided_at IS NOT NULL ORDER BY voided_at DESC, id DESC").fetchall()],
        "proposed_dividends": proposed_dividends,
        "confirmed_dividends": confirmed_dividends,
        "by_strategy": strategy_rows,
        "by_sector_ff12": sector_ff12_rows,
        "by_sector_ff48": sector_ff48_rows,
        "correlation": corr,
        "twr_series": twr["series"],
        "bridge": bridge,
        "alerts": alerts,
    }


def build_opportunity_cost_points(
    portfolio_view: Dict[str, Any],
    watchlist_view: Dict[str, Any],
) -> Dict[str, Any]:
    """Unified scatter plot payload (ECharts): X = FAST Quality (0-100), Y = Expected annual return today (%),
    color = DEEP trap risk, size = portfolio weight (Watchlist fixed marker)."""
    points: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    seen_portfolio_pairs = set()

    for p in portfolio_view.get("open_positions") or []:
        seen_portfolio_pairs.add((p["cik"], p["strategy_id"]))
        if p.get("expected_return") is None:
            excluded.append({"ticker": p["ticker"], "group": "Portfolio", "reason": i18n.choose("Sin tesis DEEP", "No DEEP thesis")})
            continue
        q = p.get("fast_quality")
        points.append({
            "ticker": p["ticker"],
            "name": p["name"],
            "strategy_id": p["strategy_id"],
            "strategy_label": p["strategy_label"],
            "group": "portfolio",
            "x_quality": round(float(q), 1) if q is not None else 50.0,
            "has_quality": q is not None,
            "y_expected_return_pct": round(float(p["expected_return"]) * 100.0, 2),
            "weight_pct": round(float(p["weight"]) * 100.0, 1),
            "risk_level": p.get("risk_level") or "bajo",
            "price_usd": p.get("price_usd"),
            "max_price": p.get("max_acceptable_price"),
            "analysis_id": p.get("analysis_id"),
        })

    for w in watchlist_view.get("active") or []:
        if (w["cik"], w["strategy_id"]) in seen_portfolio_pairs:
            continue
        if w.get("expected_return") is None:
            excluded.append({"ticker": w["ticker"], "group": "Watchlist", "reason": i18n.choose("Sin tesis DEEP", "No DEEP thesis")})
            continue
        q = w.get("fast_quality")
        points.append({
            "ticker": w["ticker"],
            "name": w["name"],
            "strategy_id": w["strategy_id"],
            "strategy_label": w["strategy_label"],
            "group": "watchlist",
            "x_quality": round(float(q), 1) if q is not None else 50.0,
            "has_quality": q is not None,
            "y_expected_return_pct": round(float(w["expected_return"]) * 100.0, 2),
            "weight_pct": 0.0,
            "risk_level": w.get("risk_level") or "bajo",
            "price_usd": w.get("price_usd"),
            "max_price": w.get("effective_ceiling"),
            "analysis_id": w.get("analysis_id"),
        })

    return {"points": points, "excluded": excluded}
