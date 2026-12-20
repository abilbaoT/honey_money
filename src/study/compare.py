"""Historical strategy comparison simulator (`federales study compare`).

Runs all three strategies (`value-investing`, `mid-large`, `small`) over weekly Friday closures:
- Prueba A1 (idle cash in BIL; SHY sensitivity) and Prueba A2 (idle cash in SPY).
- Prueba B ("same dollar, same date" PME per trade) + fixed 1, 3 and 5-year horizon controls.
- Three escalones: (1) Solo FAST, (2) FAST + DEEP entry, (3) FAST + DEEP entry & exit.
- Thresholds: `>= 90` and `>= 85`.
- Sensitivities: valuation key `< 25` vs `< 20`, trim > 15% back to 10%, Escalón 1/2 exit
  `combined < 75` vs `quality < min_quality / mandate lost`, and cash ETF `SHY` vs `BIL`.
- Combined 3-strategy portfolio: fixed 40/40/20 %, equal 33/33/33 % and `src/macro/` bands
  (full 2012–2026 with available series + explicit 2024–2026 full-Macro subperiod).
- Survivorship stress tests (`0 %`, `-50 %`, `-100 %`) for both Prueba A and Prueba B.
"""
import bisect
import json
import logging
import math
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.screening.config.settings import settings
from src.study import panel as P
from src.study import weekly as W

logger = logging.getLogger(__name__)

ESCALONES = (
    {"id": "e1_fast", "num": 1, "label": "1. Solo FAST", "deep_entry": False, "exit_mode": "fast_combined"},
    {"id": "e2_deep_entry", "num": 2, "label": "2. FAST + DEEP entrada", "deep_entry": True, "exit_mode": "fast_combined"},
    {"id": "e3_deep_full", "num": 3, "label": "3. FAST + DEEP completo", "deep_entry": True, "exit_mode": "deep"},
)


def _git_commit() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def _years_span(d0: str, d1: str) -> float:
    return max((date.fromisoformat(d1[:10]) - date.fromisoformat(d0[:10])).days / 365.25, 1.0 / 52.0)


def _add_years_iso(d: str, years: int) -> str:
    y, m, dd = (int(x) for x in d[:10].split("-"))
    return date(y + years, m, min(dd, 28) if m == 2 else dd).isoformat()


def _safe_float(x: Any) -> Optional[float]:
    if x is None:
        return None
    f = float(x)
    return f if math.isfinite(f) else None


# ---------------------------------------------------------------------------
# Metrics: equity curves, drawdowns, rolling windows, calendar years
# ---------------------------------------------------------------------------

def drawdown_stats(nav: np.ndarray, fridays: List[str]) -> Dict[str, Any]:
    """Max drawdown, peak/trough dates, recovery weeks (of worst drawdown) and longest underwater span."""
    if len(nav) < 2:
        return {"max_dd": 0.0, "peak_date": fridays[0] if fridays else None,
                "trough_date": fridays[0] if fridays else None,
                "recovery_date": None, "recovery_weeks": 0, "longest_underwater_weeks": 0,
                "series": [0.0] * len(nav)}
    run_max = np.maximum.accumulate(nav)
    dd = np.where(run_max > 0, nav / run_max - 1.0, 0.0)
    trough_i = int(np.argmin(dd))
    max_dd = float(dd[trough_i])
    peak_i = int(np.argmax(nav[: trough_i + 1]))
    peak_val = float(nav[peak_i])
    rec_i: Optional[int] = None
    for j in range(trough_i + 1, len(nav)):
        if nav[j] >= peak_val - 1e-12:
            rec_i = j
            break
    # Longest consecutive underwater span
    longest = cur = 0
    for val in dd:
        if val < -1e-12:
            cur += 1
            if cur > longest:
                longest = cur
        else:
            cur = 0
    return {
        "max_dd": max_dd,
        "peak_date": fridays[peak_i],
        "trough_date": fridays[trough_i],
        "recovery_date": fridays[rec_i] if rec_i is not None else None,
        "recovery_weeks": (rec_i - peak_i) if rec_i is not None else None,
        "trough_to_recovery_weeks": (rec_i - trough_i) if rec_i is not None else None,
        "longest_underwater_weeks": longest,
        "series": dd,
    }


def calendar_year_returns(nav: np.ndarray, fridays: List[str]) -> Dict[str, Optional[float]]:
    """Calendar-year returns from last Friday of previous year (or series start for first year) to last Friday of year."""
    if len(nav) < 2:
        return {}
    by_year: Dict[str, List[int]] = {}
    for i, d in enumerate(fridays):
        by_year.setdefault(d[:4], []).append(i)
    years = sorted(by_year)
    out: Dict[str, Optional[float]] = {}
    prev_end: Optional[int] = None
    for y in years:
        idxs = by_year[y]
        start_i = prev_end if prev_end is not None else idxs[0]
        end_i = idxs[-1]
        if end_i > start_i and nav[start_i] > 0 and math.isfinite(nav[end_i]):
            out[y] = float(nav[end_i] / nav[start_i] - 1.0)
        else:
            out[y] = None
        prev_end = end_i
    return out


def rolling_beat_stats(nav: np.ndarray, bench: np.ndarray, window_weeks: int) -> Dict[str, Any]:
    """Share of rolling `window_weeks` windows beating `bench` and median/min annualized excess.

    Filters invalid endpoints and interior anomalies before dividing (using `np.divide(..., where=valid)`
    without suppressing warnings):
    - Accredited total loss from a positive base (`s0 > 0, s1 == 0`) represents -100% (`s_ret = 0.0`,
      annualized return -100%) and is INCLUDED (never silently dropped).
    - Zero initial base (`s0 == 0`) has no calculable relative return and is excluded (`zero_initial_base`,
      or `recovery_from_zero` when `s1 > 0`).
    - Unverified recovery from zero inside a window (`nav[k] == 0 -> nav[k+1] > 0`) is excluded
      (`recovery_from_zero`).
    - Missing/non-finite/negative NAV or invalid benchmark (`<= 0` start or non-finite/negative) are
      excluded by cause.
    """
    nav_a = np.asarray(nav, dtype=float)
    bench_a = np.asarray(bench, dtype=float)
    n = len(nav_a)
    if window_weeks <= 0 or n <= window_weeks or len(bench_a) != n:
        return {
            "windows": 0,
            "considered": 0,
            "excluded": 0,
            "total_loss_windows": 0,
            "exclusion_causes": {"series_too_short": 1} if n <= window_weeks else {"length_mismatch": 1},
            "beat_rate": None,
            "median_excess_cagr": None,
            "min_excess_cagr": None,
        }

    w = int(window_weeks)
    considered = n - w
    s0, s1 = nav_a[:-w], nav_a[w:]
    b0, b1 = bench_a[:-w], bench_a[w:]

    # Endpoint validity masks
    bad_nav_ep = (~np.isfinite(s0)) | (~np.isfinite(s1)) | (s0 < 0.0) | (s1 < 0.0)
    bad_bench_ep = (~np.isfinite(b0)) | (~np.isfinite(b1)) | (b0 <= 0.0) | (b1 < 0.0)
    zero_base = (~bad_nav_ep) & (s0 == 0.0)
    rec_ep = zero_base & (s1 > 0.0)
    zero_stayed = zero_base & (s1 == 0.0)

    # Interior gap / invalid point detection in O(n) via prefix sums
    pt_bad_nav = ((~np.isfinite(nav_a)) | (nav_a < 0.0)).astype(np.int64)
    cs_bad_nav = np.concatenate(([0], np.cumsum(pt_bad_nav)))
    interior_bad_nav = (cs_bad_nav[w + 1:] - cs_bad_nav[:-w - 1]) > 0

    pt_bad_bench = ((~np.isfinite(bench_a)) | (bench_a < 0.0)).astype(np.int64)
    cs_bad_bench = np.concatenate(([0], np.cumsum(pt_bad_bench)))
    interior_bad_bench = (cs_bad_bench[w + 1:] - cs_bad_bench[:-w - 1]) > 0

    # Interior unverified recovery from zero (0 -> >0)
    step_rec = ((nav_a[:-1] == 0.0) & np.isfinite(nav_a[1:]) & (nav_a[1:] > 0.0)).astype(np.int64)
    cs_rec = np.concatenate(([0], np.cumsum(step_rec)))
    interior_rec = (cs_rec[w:] - cs_rec[:-w]) > 0

    # Priority classification for mutually exclusive exclusion counts
    exc_nav = bad_nav_ep | interior_bad_nav
    exc_bench = (~exc_nav) & (bad_bench_ep | interior_bad_bench)
    exc_rec = (~exc_nav) & (~exc_bench) & (rec_ep | interior_rec)
    exc_zero = (~exc_nav) & (~exc_bench) & (~exc_rec) & zero_stayed

    valid = (~exc_nav) & (~exc_bench) & (~exc_rec) & (~exc_zero)
    causes: Dict[str, int] = {}
    for key, mask in (
        ("nonfinite_or_negative_nav", exc_nav),
        ("invalid_benchmark", exc_bench),
        ("recovery_from_zero", exc_rec),
        ("zero_initial_base", exc_zero),
    ):
        cnt = int(mask.sum())
        if cnt:
            causes[key] = cnt

    valid_n = int(valid.sum())
    excluded_n = considered - valid_n
    if valid_n == 0:
        return {
            "windows": 0,
            "considered": considered,
            "excluded": excluded_n,
            "total_loss_windows": 0,
            "exclusion_causes": causes,
            "beat_rate": None,
            "median_excess_cagr": None,
            "min_excess_cagr": None,
        }

    s_ret = np.full(considered, np.nan, dtype=float)
    b_ret = np.full(considered, np.nan, dtype=float)
    np.divide(s1, s0, out=s_ret, where=valid)
    np.divide(b1, b0, out=b_ret, where=valid)

    s_ok = s_ret[valid]
    b_ok = b_ret[valid]
    yrs = w / 52.0
    # s_ok >= 0 and b_ok >= 0 (finite): 0.0 ** (1/yrs) == 0.0 corresponds to -100% annualized return.
    s_pow = np.zeros_like(s_ok)
    b_pow = np.zeros_like(b_ok)
    pos_s = s_ok > 0.0
    pos_b = b_ok > 0.0
    if pos_s.any():
        s_pow[pos_s] = np.power(s_ok[pos_s], 1.0 / yrs)
    if pos_b.any():
        b_pow[pos_b] = np.power(b_ok[pos_b], 1.0 / yrs)
    ex_cagr = s_pow - b_pow

    beat = float(np.mean(s_ok > b_ok))
    med = float(np.median(ex_cagr))
    mn = float(np.min(ex_cagr))
    return {
        "windows": valid_n,
        "considered": considered,
        "excluded": excluded_n,
        "total_loss_windows": int((valid & (s1 == 0.0)).sum()),
        "exclusion_causes": causes,
        "beat_rate": beat if math.isfinite(beat) else None,
        "median_excess_cagr": med if math.isfinite(med) else None,
        "min_excess_cagr": mn if math.isfinite(mn) else None,
    }


def equity_metrics(
    nav: np.ndarray,
    fridays: List[str],
    bench_adj: Dict[str, np.ndarray],
    rf_adj: np.ndarray,
    bench_keys: List[str],
    rolling_years: List[int],
    stress_years: List[int],
) -> Dict[str, Any]:
    """Complete risk/return/consistency metrics for a weekly equity curve."""
    nav_a = np.asarray(nav, dtype=float)
    rf_a = np.asarray(rf_adj, dtype=float)
    yrs = _years_span(fridays[0], fridays[-1])
    total_ret = float(nav_a[-1] / nav_a[0] - 1.0) if (math.isfinite(nav_a[0]) and nav_a[0] > 0 and math.isfinite(nav_a[-1])) else 0.0
    cagr = float((nav_a[-1] / nav_a[0]) ** (1.0 / yrs) - 1.0) if (math.isfinite(nav_a[0]) and nav_a[0] > 0 and math.isfinite(nav_a[-1]) and nav_a[-1] > 0) else -1.0

    rw_mask = np.isfinite(nav_a[:-1]) & (nav_a[:-1] > 0.0) & np.isfinite(nav_a[1:]) & (nav_a[1:] >= 0.0)
    rw = np.zeros(max(0, len(nav_a) - 1), dtype=float)
    if rw_mask.any():
        np.divide(nav_a[1:] - nav_a[:-1], nav_a[:-1], out=rw, where=rw_mask)

    rf_mask = np.isfinite(rf_a[:-1]) & (rf_a[:-1] > 0.0) & np.isfinite(rf_a[1:]) & (rf_a[1:] >= 0.0)
    rfw = np.zeros(max(0, len(rf_a) - 1), dtype=float)
    if rf_mask.any():
        np.divide(rf_a[1:] - rf_a[:-1], rf_a[:-1], out=rfw, where=rf_mask)
    ex = rw - rfw
    vol = float(np.std(rw, ddof=1) * math.sqrt(52.0)) if len(rw) > 1 else 0.0
    ex_std = float(np.std(ex, ddof=1)) if len(ex) > 1 else 0.0
    sharpe = float(np.mean(ex) / ex_std * math.sqrt(52.0)) if ex_std > 1e-12 else None
    down = np.minimum(ex, 0.0)
    dd_dev = float(math.sqrt(float(np.mean(down * down)))) if len(down) > 0 else 0.0
    sortino = float(np.mean(ex) / dd_dev * math.sqrt(52.0)) if dd_dev > 1e-12 else None

    dds = drawdown_stats(nav, fridays)
    cal = calendar_year_returns(nav, fridays)
    stress_ret = {str(y): cal.get(str(y)) for y in stress_years}

    alpha: Dict[str, Optional[float]] = {}
    bench_cagr: Dict[str, Optional[float]] = {}
    rolling: Dict[str, Dict[str, Any]] = {}
    for bk in bench_keys:
        ba = bench_adj.get(bk)
        if ba is None or len(ba) != len(nav) or not (ba[0] > 0 and ba[-1] > 0):
            alpha[bk] = None
            bench_cagr[bk] = None
            continue
        bc = float((ba[-1] / ba[0]) ** (1.0 / yrs) - 1.0)
        bench_cagr[bk] = bc
        alpha[bk] = cagr - bc
        rolling[bk] = {f"{ry}y": rolling_beat_stats(nav, ba, int(round(ry * 52))) for ry in rolling_years}

    return {
        "years": round(yrs, 2),
        "start_date": fridays[0],
        "end_date": fridays[-1],
        "total_return": total_ret,
        "cagr": cagr,
        "volatility": vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": dds["max_dd"],
        "mdd_peak_date": dds["peak_date"],
        "mdd_trough_date": dds["trough_date"],
        "mdd_recovery_date": dds["recovery_date"],
        "mdd_recovery_weeks": dds["recovery_weeks"],
        "longest_underwater_weeks": dds["longest_underwater_weeks"],
        "alpha": alpha,
        "bench_cagr": bench_cagr,
        "rolling": rolling,
        "calendar_years": cal,
        "stress_years": stress_ret,
    }


# ---------------------------------------------------------------------------
# Portfolio simulator (Prueba A1 / A2) + synthetic delisted stress injection
# ---------------------------------------------------------------------------

def _dedupe_delisted(
    obs: List[Dict[str, Any]],
    threshold: float,
    require_deep: bool,
) -> List[Dict[str, Any]]:
    """First qualifying 10-K entry per delisted CIK for a given threshold and escalón rule."""
    by_cik: Dict[str, Dict[str, Any]] = {}
    for r in sorted(obs, key=lambda x: (x["entry_week"], x["cik"])):
        if r["combined"] is None or r["combined"] < threshold:
            continue
        if require_deep and not r["deep_passed"]:
            continue
        if r["cik"] not in by_cik:
            by_cik[r["cik"]] = r
    return sorted(by_cik.values(), key=lambda x: (x["entry_week"], -(x["combined"] or 0.0), x["cik"]))


def _dedupe_delisted_quality(obs: List[Dict[str, Any]], threshold: float, require_deep: bool) -> List[Dict[str, Any]]:
    by_cik: Dict[str, Dict[str, Any]] = {}
    for r in sorted(obs, key=lambda x: (x["entry_week"], x["cik"])):
        if r["quality"] < threshold:
            continue
        if require_deep and not r["deep_passed"]:
            continue
        if r["cik"] not in by_cik:
            by_cik[r["cik"]] = r
    return sorted(by_cik.values(), key=lambda x: (x["entry_week"], -x["quality"], x["cik"]))


def simulate_portfolio(
    dataset: Dict[str, Any],
    skey: str,
    threshold: float,
    deep_entry: bool,
    exit_mode: str,                 # "fast_combined" | "fast_quality" | "deep" | "deep_persist_1|2|3"
    cash_adj: np.ndarray,
    val_expensive_below: float,
    cost_bps: float,
    trim_trigger: Optional[float] = None,
    trim_target: Optional[float] = None,
    delisted_inject: Optional[List[Dict[str, Any]]] = None,
    delisted_stress_return: Optional[float] = None,
    deep_fn: Optional[Callable[[int, int], Dict[str, Any]]] = None,
    sma_weeks: Optional[int] = None,
    val_basis: str = "all",
    entry_veto_any_red: Optional[List[str]] = None,
    deterioration_persist_filings: int = 1,
    quality_drop_from_entry: Optional[float] = None,
    extra_deterioration_fn: Optional[Callable[[int, int, Dict[str, Any]], Optional[str]]] = None,
    step1_sma_weeks: Optional[int] = None,
    overextension_exit_split: Optional[Tuple[float, float]] = None,
) -> Dict[str, Any]:
    """Run one weekly realistic portfolio simulation (10 % per slot, max 10 positions, top 3/week)."""
    from src.deep import signals as S
    from src.monitoring.holding import HoldingState, transition

    cfg = dataset["cfg"]
    fridays = dataset["study_fridays"]
    n_w = len(fridays)
    sma_off = dataset["sma_offset"]
    strat = dataset["strategies"][skey]
    qmin = float(strat["selection"]["min_quality"])
    sdata = dataset["scored"]["strategies"][skey]
    tickers = dataset["scored"]["tickers"]
    ciks = dataset["scored"]["ciks"]
    names = dataset["scored"]["names"]
    px_weekly = dataset["px_weekly"]

    q_mat = sdata["quality"]
    v_mat = sdata["valuation"]
    v_ov_mat = sdata["valuation_profitable"] if (val_basis == "profitable" and "valuation_profitable" in sdata) else v_mat
    c_mat = sdata["combined"]
    flags = sdata["flags"]
    filings = sdata.get("filings", {})
    mode = {"fast_quality": "quality_or_mandate", "fast_quality_only": "quality_only",
            "fast_mandate_only": "mandate_only"}.get(exit_mode)
    candidates = sdata["candidates"]
    eff_sma = int(sma_weeks) if sma_weeks is not None else int(cfg["exit"].get("sma_weeks", 40))
    persist_q = int(exit_mode.rsplit("_", 1)[1]) if exit_mode.startswith("deep_persist_") else 0

    pos_size = float(cfg["portfolio"]["position_size"])
    max_pos = int(cfg["portfolio"]["max_positions"])
    max_new = int(cfg["entry"]["max_new_per_week"])
    fast_exit_th = float(cfg["exit"]["fast_combined_below"])
    deep_exit_reds = int(cfg["exit"]["deep_critical_reds_from"])
    cooldown_w = int(cfg["exit"]["cooldown_weeks"])
    deep_rules = cfg["entry"]["deep_no_llm_rules"]
    cost = float(cost_bps) / 10000.0

    # Prepare delisted injection map {week_idx: [rec, ...]}
    delist_w: Dict[int, List[Dict[str, Any]]] = {}
    if delisted_inject and delisted_stress_return is not None:
        for drec in delisted_inject:
            delist_w.setdefault(int(drec["entry_week"]), []).append(drec)

    if deep_fn is None and (deep_entry or exit_mode.startswith("deep")):
        evaluate = W.deep_for_week(dataset)

        def deep_fn(comp_i: int, w: int) -> Dict[str, Any]:
            return evaluate(skey, comp_i, w)

    # Pre-fetch price arrays only as needed
    def _px(comp_i: int) -> Dict[str, np.ndarray]:
        return px_weekly[tickers[comp_i]]

    # Fill any rare missing cash ETF Friday forward
    cash_s = cash_adj.astype(float).copy()
    for w in range(n_w):
        if not (math.isfinite(cash_s[w]) and cash_s[w] > 0):
            cash_s[w] = cash_s[w - 1] if w > 0 else 1.0

    cash_units = float(cfg["portfolio"].get("initial_capital", 1.0)) / cash_s[0]
    # Active positions: key is ("L", comp_i) for listed, ("D", cik) for synthetic delisted
    positions: Dict[Tuple[str, Any], Dict[str, Any]] = {}
    cooldown_until: Dict[int, int] = {}
    delisted_entered_ciks: set = set()
    trades: List[Dict[str, Any]] = []

    nav_arr = np.empty(n_w, dtype=float)
    npos_arr = np.empty(n_w, dtype=float)
    cash_wt_arr = np.empty(n_w, dtype=float)
    buy_vol = 0.0
    sell_vol = 0.0
    n_buys = 0
    n_sells = 0
    n_trims = 0
    n_deep_entry_checked = 0
    n_deep_entry_rejected = 0
    n_deep_exit_checked = 0
    exit_reasons: Dict[str, int] = {}

    for w in range(n_w):
        fri = fridays[w]
        cp = cash_s[w]

        # 1. Update mark-to-market of existing positions
        to_exit: List[Tuple[Tuple[str, Any], str, Optional[int], Optional[float]]] = []
        for pkey, pos in positions.items():
            if pkey[0] == "D":
                if w >= pos["exit_week"]:
                    to_exit.append((pkey, "desaparecida_estres", None, None))
                continue
            ci = pkey[1]
            arr = _px(ci)
            adj_w = float(arr["adj"][sma_off + w])
            if math.isfinite(adj_w) and adj_w > 0:
                pos["last_adj"] = adj_w
                pos["missing_streak"] = 0
            else:
                pos["missing_streak"] += 1
                if pos["missing_streak"] > 8:
                    to_exit.append((pkey, "sin_precio", None, None))
                    continue

            if w <= pos["entry_week"]:
                continue

            # Rule 1: fundamental deterioration
            fl = int(flags[ci, w])
            passed = bool(fl & 2)
            new_filing = bool(fl & 8)
            qs = float(q_mat[ci, w])
            vs = float(v_mat[ci, w])
            vs_ov = float(v_ov_mat[ci, w])
            cs = float(c_mat[ci, w])
            reason: Optional[str] = None
            deep_reds_exit: Optional[int] = None

            if exit_mode == "deep" or persist_q > 0:
                if new_filing:
                    n_deep_exit_checked += 1
                    dr = deep_fn(ci, w)
                    deep_reds_exit = int(dr["critical_reds"])
                    if deep_reds_exit >= deep_exit_reds:
                        reason = "deterioro_deep"
                    elif persist_q > 0:
                        if deep_reds_exit >= 1:
                            pos["red_streak"] = pos.get("red_streak", 0) + 1
                            if pos["red_streak"] >= persist_q:
                                reason = f"deterioro_deep_1rx{persist_q}q"
                        else:
                            pos["red_streak"] = 0
            elif mode:
                unavailable = bool(fl & 32) or (not (fl & 3) and not math.isfinite(qs))
                row = dict(filings.get((ci, w), {}), data_cutoff=fri, passed_filter=passed,
                           failure_type="DATA_QUALITY" if unavailable else "", quality=qs)
                state = transition(pos.get("holding", HoldingState()), row, mode=mode, minimum=qmin,
                                   required=deterioration_persist_filings, entry_date=pos["entry_date"],
                                   entry_quality=pos.get("entry_quality"), drop=quality_drop_from_entry)
                pos["holding"] = state
                if state.sharp_drop:
                    reason = f"caida_calidad_{quality_drop_from_entry:g}"
                elif state.streak >= deterioration_persist_filings and not unavailable:
                    reason = ("deterioro_calidad" if deterioration_persist_filings == 1
                              else f"deterioro_calidad_{deterioration_persist_filings}t")
                if reason is None and new_filing and extra_deterioration_fn is not None:
                    reason = extra_deterioration_fn(ci, w, pos)
            else:  # "fast_combined"
                if not (fl & 32) and ((not passed and (fl & 1 or math.isfinite(qs)))
                                     or (math.isfinite(cs) and cs < fast_exit_th)):
                    reason = "deterioro_fast"

            # Rule 2: overextended price ("two keys": valuation < threshold AND close < SMA,
            # or valuation-only exit when eff_sma == 0; supports 2-step weekly exit)
            if reason is None and val_expensive_below > 0 and math.isfinite(vs_ov) and vs_ov < val_expensive_below:
                if eff_sma <= 0:
                    reason = "sobreextension_valoracion"
                else:
                    cl_w = float(arr["close"][sma_off + w])
                    smas_map = arr.get("smas")
                    sm_arr = smas_map[eff_sma] if (smas_map and eff_sma in smas_map) else arr["sma"]
                    sm_w = float(sm_arr[sma_off + w])
                    if math.isfinite(cl_w) and math.isfinite(sm_w) and cl_w < sm_w:
                        if step1_sma_weeks:
                            reason = f"dos_llaves_2esc_{int(step1_sma_weeks)}s_{eff_sma}s"
                        else:
                            reason = f"dos_llaves_precio_{eff_sma}s"
                    elif (
                        step1_sma_weeks
                        and overextension_exit_split
                        and not pos.get("ov_step1_done")
                        and smas_map
                        and int(step1_sma_weeks) in smas_map
                    ):
                        sm1_w = float(smas_map[int(step1_sma_weeks)][sma_off + w])
                        frac1 = float(overextension_exit_split[0])
                        if math.isfinite(cl_w) and math.isfinite(sm1_w) and cl_w < sm1_w and 0.0 < frac1 < 1.0:
                            sell_u = pos["units"] * frac1
                            gross_p = sell_u * pos["last_adj"]
                            proc_p = gross_p * (1.0 - cost)
                            pos["units"] -= sell_u
                            pos["partial_gross"] = pos.get("partial_gross", 0.0) + gross_p
                            pos["partial_proceeds"] = pos.get("partial_proceeds", 0.0) + proc_p
                            pos["ov_step1_done"] = True
                            cash_units += proc_p / cp
                            sell_vol += gross_p
                            n_trims += 1
                            k_s1 = f"sobreext_esc1_{int(step1_sma_weeks)}s"
                            exit_reasons[k_s1] = exit_reasons.get(k_s1, 0) + 1

            if reason is not None:
                v_rec = vs_ov if reason.startswith("dos_llaves") else vs
                to_exit.append((pkey, reason, deep_reds_exit, v_rec if math.isfinite(v_rec) else None))

        # 2. Execute exits
        for pkey, reason, dr_exit, vs_exit in to_exit:
            pos = positions.pop(pkey)
            if pkey[0] == "D":
                sr = float(delisted_stress_return)
                gross_val = pos["entry_alloc"] * max(0.0, 1.0 + sr)
                proceeds = gross_val * (1.0 - cost) if sr > -1.0 else 0.0
                cash_units += proceeds / cp
                sell_vol += gross_val
                n_sells += 1
                exit_reasons[reason] = exit_reasons.get(reason, 0) + 1
                trades.append({
                    "ticker": f"CIK{pos['cik']}",
                    "cik": pos["cik"],
                    "name": pos["name"],
                    "delisted": True,
                    "entry_week": pos["entry_week"],
                    "entry_date": pos["entry_date"],
                    "exit_week": w,
                    "exit_date": fri,
                    "hold_weeks": w - pos["entry_week"],
                    "gross_return": sr,
                    "net_return": (proceeds / pos["entry_alloc"] - 1.0) if pos["entry_alloc"] > 0 else sr,
                    "exit_reason": reason,
                    "open": False,
                    "entry_combined": pos["entry_combined"],
                    "entry_quality": pos["entry_quality"],
                    "entry_valuation": pos["entry_valuation"],
                    "exit_valuation": None,
                    "deep_reds_entry": pos["deep_reds_entry"],
                    "deep_strengths_entry": pos["deep_strengths_entry"],
                    "deep_reds_exit": None,
                })
                continue
            ci = pkey[1]
            exit_adj = pos["last_adj"]
            gross_val = pos["units"] * exit_adj
            proceeds = gross_val * (1.0 - cost)
            cash_units += proceeds / cp
            sell_vol += gross_val
            n_sells += 1
            cooldown_until[ci] = w + cooldown_w
            exit_reasons[reason] = exit_reasons.get(reason, 0) + 1
            if pos.get("partial_gross", 0.0) > 0.0 and pos.get("invested", 0.0) > 0.0 and pos.get("entry_alloc", 0.0) > 0.0:
                gross_ret = (pos["partial_gross"] + gross_val) / pos["invested"] - 1.0
                net_ret = (pos["partial_proceeds"] + proceeds) / pos["entry_alloc"] - 1.0
            else:
                gross_ret = exit_adj / pos["entry_adj"] - 1.0
                net_ret = (1.0 + gross_ret) * (1.0 - cost) * (1.0 - cost) - 1.0
            trades.append({
                "ticker": tickers[ci],
                "cik": ciks[ci],
                "name": names[ci],
                "delisted": False,
                "entry_week": pos["entry_week"],
                "entry_date": pos["entry_date"],
                "exit_week": w,
                "exit_date": fri,
                "hold_weeks": w - pos["entry_week"],
                "gross_return": float(gross_ret),
                "net_return": float(net_ret),
                "exit_reason": reason,
                "open": False,
                "entry_combined": pos["entry_combined"],
                "entry_quality": pos["entry_quality"],
                "entry_valuation": pos["entry_valuation"],
                "exit_valuation": vs_exit,
                "deep_reds_entry": pos["deep_reds_entry"],
                "deep_strengths_entry": pos["deep_strengths_entry"],
                "deep_reds_exit": dr_exit,
            })

        def _pos_val(pkey, pos) -> float:
            if pkey[0] == "D":
                return pos["entry_alloc"] * (1.0 - cost)
            return pos["units"] * pos["last_adj"]

        # 3. Optional winner-trim sensitivity (> 15 % -> 10 %)
        if trim_trigger is not None and trim_target is not None and positions:
            stock_val = sum(_pos_val(k, p) for k, p in positions.items())
            nav_now = cash_units * cp + stock_val
            if nav_now > 0:
                for pkey, pos in positions.items():
                    if pkey[0] == "D":
                        continue
                    pv = pos["units"] * pos["last_adj"]
                    if pv / nav_now > trim_trigger:
                        excess = pv - trim_target * nav_now
                        if excess > 0:
                            trim_u = excess / pos["last_adj"]
                            pos["units"] -= trim_u
                            cash_units += (excess * (1.0 - cost)) / cp
                            sell_vol += excess
                            n_trims += 1

        # 4. New entries (top `max_new` per week while slots & cash available)
        slots_free = max_pos - len(positions)
        if slots_free > 0 and w < n_w - 1:
            stock_val = sum(_pos_val(k, p) for k, p in positions.items())
            cash_val = cash_units * cp
            nav_now = cash_val + stock_val
            # Merge listed candidates and any synthetic delisted candidates arriving this week
            pool: List[Tuple[float, str, Any]] = [
                (cb, "L", ci) for cb, ci in candidates[w] if cb >= threshold
            ]
            for drec in delist_w.get(w, ()):
                if drec["cik"] not in delisted_entered_ciks and (drec["combined"] or 0.0) >= threshold:
                    pool.append((float(drec["combined"]), "D", drec))
            if pool:
                pool.sort(key=lambda x: (-x[0], tickers[x[2]] if x[1] == "L" else f"CIK{x[2]['cik']}"))
                entered = 0
                for cb, kind, ref in pool:
                    if entered >= max_new or len(positions) >= max_pos:
                        break
                    cash_val = cash_units * cp
                    if cash_val < 0.01 * nav_now:
                        break
                    if kind == "D":
                        drec = ref
                        if ("D", drec["cik"]) in positions:
                            continue
                        alloc = min(nav_now * pos_size, cash_val)
                        cash_units -= alloc / cp
                        buy_vol += alloc
                        n_buys += 1
                        entered += 1
                        delisted_entered_ciks.add(drec["cik"])
                        positions[("D", drec["cik"])] = {
                            "cik": drec["cik"],
                            "name": drec["name"],
                            "entry_week": w,
                            "entry_date": fri,
                            "exit_week": int(drec["exit_week"]),
                            "entry_alloc": alloc,
                            "entry_combined": float(drec["combined"]),
                            "entry_quality": float(drec["quality"]),
                            "entry_valuation": _safe_float(drec["valuation"]),
                            "deep_reds_entry": drec["deep_critical_reds"],
                            "deep_strengths_entry": drec["deep_strengths_met"],
                        }
                        continue
                    ci = ref
                    if ("L", ci) in positions or w < cooldown_until.get(ci, -1):
                        continue
                    arr = _px(ci)
                    adj_w = float(arr["adj"][sma_off + w])
                    if not (math.isfinite(adj_w) and adj_w > 0):
                        continue
                    dr_reds = dr_str = None
                    if deep_entry:
                        n_deep_entry_checked += 1
                        dr = deep_fn(ci, w)
                        dr_reds = int(dr["critical_reds"])
                        dr_str = int(dr["strengths_met"])
                        if "no_facts" in dr.get("missing_tests", ()) or not S.passes_no_llm(
                            dr, deep_rules, veto_any_red=entry_veto_any_red
                        ):
                            n_deep_entry_rejected += 1
                            continue
                    alloc = min(nav_now * pos_size, cash_val)
                    invested = alloc * (1.0 - cost)
                    cash_units -= alloc / cp
                    buy_vol += alloc
                    n_buys += 1
                    entered += 1
                    positions[("L", ci)] = {
                        "units": invested / adj_w,
                        "entry_alloc": alloc,
                        "invested": invested,
                        "partial_gross": 0.0,
                        "partial_proceeds": 0.0,
                        "ov_step1_done": False,
                        "entry_adj": adj_w,
                        "last_adj": adj_w,
                        "missing_streak": 0,
                        "entry_week": w,
                        "entry_date": fri,
                        "entry_combined": float(cb),
                        "entry_quality": _safe_float(q_mat[ci, w]),
                        "entry_valuation": _safe_float(v_mat[ci, w]),
                        "deep_reds_entry": dr_reds,
                        "deep_strengths_entry": dr_str,
                        "red_streak": 0,
                    }

        # 5. End-of-week valuation (on final week, realize any open synthetic delisted stress return)
        if w == n_w - 1 and delisted_stress_return is not None:
            sr = float(delisted_stress_return)
            for pkey, pos in list(positions.items()):
                if pkey[0] == "D":
                    positions.pop(pkey)
                    gross_val = pos["entry_alloc"] * max(0.0, 1.0 + sr)
                    proceeds = gross_val * (1.0 - cost) if sr > -1.0 else 0.0
                    cash_units += proceeds / cp
                    exit_reasons["desaparecida_estres"] = exit_reasons.get("desaparecida_estres", 0) + 1
                    trades.append({
                        "ticker": f"CIK{pos['cik']}", "cik": pos["cik"], "name": pos["name"],
                        "delisted": True, "entry_week": pos["entry_week"], "entry_date": pos["entry_date"],
                        "exit_week": w, "exit_date": fri, "hold_weeks": w - pos["entry_week"],
                        "gross_return": sr,
                        "net_return": (proceeds / pos["entry_alloc"] - 1.0) if pos["entry_alloc"] > 0 else sr,
                        "exit_reason": "desaparecida_estres", "open": False,
                        "entry_combined": pos["entry_combined"], "entry_quality": pos["entry_quality"],
                        "entry_valuation": pos["entry_valuation"], "exit_valuation": None,
                        "deep_reds_entry": pos["deep_reds_entry"], "deep_strengths_entry": pos["deep_strengths_entry"],
                        "deep_reds_exit": None,
                    })

        stock_val = sum(_pos_val(k, p) for k, p in positions.items())
        cash_val = cash_units * cp
        tot = cash_val + stock_val
        nav_arr[w] = tot
        npos_arr[w] = len(positions)
        cash_wt_arr[w] = (cash_val / tot) if tot > 0 else 1.0

    # Record still-open listed positions at final Friday (entry friction only; not sold)
    for pkey, pos in positions.items():
        if pkey[0] != "L":
            continue
        ci = pkey[1]
        exit_adj = pos["last_adj"]
        if pos.get("partial_gross", 0.0) > 0.0 and pos.get("invested", 0.0) > 0.0 and pos.get("entry_alloc", 0.0) > 0.0:
            rem_val = pos["units"] * exit_adj
            gross_ret = (pos["partial_gross"] + rem_val) / pos["invested"] - 1.0
            net_ret = (pos["partial_proceeds"] + rem_val) / pos["entry_alloc"] - 1.0
        else:
            gross_ret = exit_adj / pos["entry_adj"] - 1.0
            net_ret = (1.0 + gross_ret) * (1.0 - cost) - 1.0
        exit_reasons["abierta_al_cierre"] = exit_reasons.get("abierta_al_cierre", 0) + 1
        trades.append({
            "ticker": tickers[ci], "cik": ciks[ci], "name": names[ci],
            "delisted": False, "entry_week": pos["entry_week"], "entry_date": pos["entry_date"],
            "exit_week": n_w - 1, "exit_date": fridays[-1], "hold_weeks": (n_w - 1) - pos["entry_week"],
            "gross_return": float(gross_ret), "net_return": float(net_ret),
            "exit_reason": "abierta_al_cierre", "open": True,
            "entry_combined": pos["entry_combined"], "entry_quality": pos["entry_quality"],
            "entry_valuation": pos["entry_valuation"],
            "exit_valuation": _safe_float(v_mat[ci, n_w - 1]),
            "deep_reds_entry": pos["deep_reds_entry"], "deep_strengths_entry": pos["deep_strengths_entry"],
            "deep_reds_exit": None,
        })

    yrs = _years_span(fridays[0], fridays[-1])
    avg_nav = float(np.mean(nav_arr)) if len(nav_arr) else 1.0
    holds = [t["hold_weeks"] for t in trades]
    ops = {
        "avg_positions": float(np.mean(npos_arr)),
        "median_positions": float(np.median(npos_arr)),
        "max_positions_held": int(np.max(npos_arr)) if len(npos_arr) else 0,
        "avg_cash_pct": float(np.mean(cash_wt_arr)),
        "pct_weeks_empty": float(np.mean(npos_arr == 0)),
        "pct_weeks_full": float(np.mean(npos_arr >= max_pos)),
        "total_buys": n_buys,
        "total_sells": n_sells,
        "total_trims": n_trims,
        "open_at_end": sum(1 for t in trades if t["open"]),
        "buys_per_year": n_buys / yrs,
        "sells_per_year": n_sells / yrs,
        "annual_turnover": (0.5 * (buy_vol + sell_vol) / avg_nav / yrs) if avg_nav > 0 else 0.0,
        "avg_hold_weeks": float(np.mean(holds)) if holds else 0.0,
        "median_hold_weeks": float(np.median(holds)) if holds else 0.0,
        "exit_reasons": exit_reasons,
        "deep_entry_checked": n_deep_entry_checked,
        "deep_entry_rejected": n_deep_entry_rejected,
        "deep_exit_checked": n_deep_exit_checked,
        "delisted_entered": len(delisted_entered_ciks),
    }
    return {
        "nav": nav_arr,
        "npos": npos_arr,
        "cash_weight": cash_wt_arr,
        "trades": trades,
        "ops": ops,
    }


# ---------------------------------------------------------------------------
# Prueba B: "Same dollar, same date" PME + fixed 1/3/5-year controls
# ---------------------------------------------------------------------------

def _pme_block(
    trades: List[Dict[str, Any]],
    bench_adj: Dict[str, np.ndarray],
    bench_keys: List[str],
    top_k: int = 3,
) -> Dict[str, Any]:
    """Compute PME statistics, median vs mean excess, hit rate and Top-K CIK dependency."""
    if not trades:
        return {"n_trades": 0, "unique_companies": 0, "benchmarks": {}, "top_k_excluded": {}}
    rets = np.array([t["net_return"] for t in trades], dtype=float)
    holds = np.array([max(1, int(t["hold_weeks"])) for t in trades], dtype=float)
    mean_hw = float(np.mean(holds))
    b_out: Dict[str, Any] = {}
    for bk in bench_keys:
        ba = bench_adj.get(bk)
        if ba is None:
            continue
        b_rets = []
        t_rets = []
        for t in trades:
            a0, a1 = ba[t["entry_week"]], ba[t["exit_week"]]
            if math.isfinite(a0) and math.isfinite(a1) and a0 > 0:
                b_rets.append(float(a1 / a0 - 1.0))
                t_rets.append(float(t["net_return"]))
        if not t_rets:
            continue
        ta, bb = np.array(t_rets), np.array(b_rets)
        ex = ta - bb
        pme = float(np.sum(1.0 + ta) / np.sum(1.0 + bb)) if np.sum(1.0 + bb) > 0 else None
        ann_alpha = float(pme ** (52.0 / mean_hw) - 1.0) if (pme is not None and pme > 0 and mean_hw > 0) else None
        b_out[bk] = {
            "n": len(t_rets),
            "hit_rate": float(np.mean(ta > bb)),
            "mean_bench_return": float(np.mean(bb)),
            "median_bench_return": float(np.median(bb)),
            "mean_excess": float(np.mean(ex)),
            "median_excess": float(np.median(ex)),
            "pme": pme,
            "annualized_excess_pme": ann_alpha,
        }

    # Top-K dependency grouped by CIK (ranked by total excess vs SPY, or total net_return if SPY missing)
    spy_a = bench_adj.get("SPY")
    contrib: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        ck = t["cik"]
        cur = contrib.setdefault(ck, {"cik": ck, "ticker": t["ticker"], "name": t["name"],
                                      "trades": 0, "sum_ret": 0.0, "sum_excess_spy": 0.0})
        cur["trades"] += 1
        cur["sum_ret"] += float(t["net_return"])
        if spy_a is not None and spy_a[t["entry_week"]] > 0:
            sr = float(spy_a[t["exit_week"]] / spy_a[t["entry_week"]] - 1.0)
            cur["sum_excess_spy"] += float(t["net_return"]) - sr
    ranked_ciks = sorted(contrib.values(), key=lambda x: -x["sum_excess_spy"])
    top_items = ranked_ciks[:top_k]
    drop_set = {x["cik"] for x in top_items}
    rem = [t for t in trades if t["cik"] not in drop_set]
    rem_block: Dict[str, Any] = {"dropped": top_items, "remaining_trades": len(rem)}
    if rem:
        rem_rets = np.array([t["net_return"] for t in rem], dtype=float)
        rem_hw = float(np.mean([max(1, int(t["hold_weeks"])) for t in rem]))
        rem_block["mean_return"] = float(np.mean(rem_rets))
        rem_block["median_return"] = float(np.median(rem_rets))
        rem_block["benchmarks"] = {}
        for bk in bench_keys:
            ba = bench_adj.get(bk)
            if ba is None:
                continue
            pairs = [(float(t["net_return"]), float(ba[t["exit_week"]] / ba[t["entry_week"]] - 1.0))
                     for t in rem if ba[t["entry_week"]] > 0 and math.isfinite(ba[t["exit_week"]])]
            if not pairs:
                continue
            ta = np.array([p[0] for p in pairs])
            bb = np.array([p[1] for p in pairs])
            pme = float(np.sum(1.0 + ta) / np.sum(1.0 + bb)) if np.sum(1.0 + bb) > 0 else None
            rem_block["benchmarks"][bk] = {
                "hit_rate": float(np.mean(ta > bb)),
                "mean_excess": float(np.mean(ta - bb)),
                "median_excess": float(np.median(ta - bb)),
                "pme": pme,
                "annualized_excess_pme": float(pme ** (52.0 / rem_hw) - 1.0) if (pme and pme > 0 and rem_hw > 0) else None,
            }
    return {
        "n_trades": len(trades),
        "closed_trades": sum(1 for t in trades if not t["open"]),
        "open_trades": sum(1 for t in trades if t["open"]),
        "unique_companies": len(contrib),
        "mean_hold_weeks": mean_hw,
        "median_hold_weeks": float(np.median(holds)),
        "mean_return": float(np.mean(rets)),
        "median_return": float(np.median(rets)),
        "benchmarks": b_out,
        "top_k_excluded": rem_block,
    }


def fixed_horizon_control(
    trades: List[Dict[str, Any]],
    dataset: Dict[str, Any],
    bench_keys: List[str],
    horizons_years: List[int],
    cost_bps: float,
) -> Dict[str, Any]:
    """Evaluate the exact same trade entries held strictly for 1, 3 and 5 years (no active sell rule)."""
    fridays = dataset["study_fridays"]
    n_w = len(fridays)
    sma_off = dataset["sma_offset"]
    px_weekly = dataset["px_weekly"]
    bench_adj = dataset["bench_adj"]
    cost = float(cost_bps) / 10000.0
    out: Dict[str, Any] = {}
    for h in horizons_years:
        synth: List[Dict[str, Any]] = []
        for t in trades:
            if t.get("delisted"):
                continue
            target_d = _add_years_iso(t["entry_date"], h)
            if target_d > fridays[-1]:
                continue
            ew = min(bisect.bisect_left(fridays, target_d), n_w - 1)
            arr = px_weekly.get(t["ticker"])
            if arr is None:
                continue
            a0 = float(arr["adj"][sma_off + t["entry_week"]])
            a1 = float(arr["adj"][sma_off + ew])
            if not (math.isfinite(a0) and math.isfinite(a1) and a0 > 0):
                continue
            net_r = (a1 / a0) * (1.0 - cost) * (1.0 - cost) - 1.0
            synth.append({
                "ticker": t["ticker"], "cik": t["cik"], "name": t["name"],
                "entry_week": t["entry_week"], "entry_date": t["entry_date"],
                "exit_week": ew, "exit_date": fridays[ew],
                "hold_weeks": ew - t["entry_week"],
                "net_return": float(net_r), "open": False,
            })
        blk = _pme_block(synth, bench_adj, bench_keys, top_k=3)
        if blk["n_trades"] > 0:
            mr = blk["mean_return"]
            blk["cagr_of_mean"] = float((1.0 + mr) ** (1.0 / h) - 1.0) if mr > -1.0 else -1.0
            md = blk["median_return"]
            blk["cagr_of_median"] = float((1.0 + md) ** (1.0 / h) - 1.0) if md > -1.0 else -1.0
        out[f"{h}y"] = blk
    return out


# ---------------------------------------------------------------------------
# Historical Macro series loader & combined 3-strategy portfolio (Choice A4)
# ---------------------------------------------------------------------------

def _load_fred_csv(path: Path) -> List[Tuple[str, float]]:
    if not path.is_file():
        return []
    df = pd.read_csv(path)
    if df.shape[1] < 2:
        return []
    c0, c1 = df.columns[0], df.columns[1]
    pts: List[Tuple[str, float]] = []
    for d, v in zip(df[c0].astype(str), pd.to_numeric(df[c1], errors="coerce")):
        if math.isfinite(v):
            pts.append((d[:10], float(v)))
    pts.sort(key=lambda x: x[0])
    return pts


def _load_historical_macro_series(start: str, end: str, offline: bool = False) -> Tuple[Dict[str, List[Tuple[str, float]]], Dict[str, Any]]:
    """Load real historical FRED CSVs from `data/cache/macro/` and full-history Yahoo index/VIX series."""
    from src.macro.config import load as load_macro_cfg

    mcfg = load_macro_cfg()
    mdir = settings.CACHE_DIR / "macro"
    series: Dict[str, List[Tuple[str, float]]] = {}
    fred_map = {
        "us2y": "fred_DGS2.csv",
        "us10y": "fred_DGS10.csv",
        "us10y_real": "fred_DFII10.csv",
        "curve_10y_2y": "fred_T10Y2Y.csv",
        "hy_oas": "fred_BAMLH0A0HYM2.csv",
        "bbb_oas": "fred_BAMLC0A4CBBB.csv",
        "ccc_oas": "fred_BAMLH0A3HYC.csv",
        "nfci": "fred_NFCI.csv",
    }
    for k, fname in fred_map.items():
        series[k] = _load_fred_csv(mdir / fname)

    yahoo_cache = settings.CACHE_DIR / "study" / "macro_yahoo_history.json"
    y_map = {"spy": "SPY", "qqq": "QQQ", "iwm": "IWM", "vix": "^VIX", "vix3m": "^VIX3M"}
    y_data: Dict[str, List[Tuple[str, float]]] = {}
    if yahoo_cache.is_file():
        try:
            raw = json.loads(yahoo_cache.read_text(encoding="utf-8"))
            y_data = {k: [(str(d), float(v)) for d, v in pts] for k, pts in raw.items()}
        except (OSError, ValueError):
            y_data = {}
    need_dl = [
        k for k in y_map
        if not y_data.get(k) or y_data[k][0][0] > "2011-01-10" or y_data[k][-1][0] < end[:7]
    ]
    if need_dl and not offline:
        import yfinance as yf

        logger.info(f"Downloading full historical Yahoo Macro series since 2008 for {need_dl}...")
        for k in need_dl:
            sym = y_map[k]
            try:
                df = yf.download(sym, start="2008-01-01", auto_adjust=False, progress=False)
                if df is not None and not df.empty and "Close" in df:
                    cl = df["Close"]
                    if isinstance(cl, pd.DataFrame):
                        cl = cl.iloc[:, 0]
                    cl = cl.dropna()
                    cl.index = pd.to_datetime(cl.index).tz_localize(None)
                    y_data[k] = [(idx.date().isoformat(), float(val)) for idx, val in cl.items() if math.isfinite(val)]
            except Exception as e:
                logger.warning(f"Macro Yahoo download {sym}: {e}")
        yahoo_cache.parent.mkdir(parents=True, exist_ok=True)
        yahoo_cache.write_text(json.dumps(y_data), encoding="utf-8")

    # Fallback to data/cache/macro/yahoo_*.csv when offline and cache unavailable
    fb_map = {"spy": "yahoo_SPY.csv", "qqq": "yahoo_QQQ.csv", "iwm": "yahoo_IWM.csv",
              "vix": "yahoo_VIX.csv", "vix3m": "yahoo_VIX3M.csv"}
    for k, fname in fb_map.items():
        pts = y_data.get(k) or _load_fred_csv(mdir / fname)
        series[k] = pts

    coverage = {
        k: {"rows": len(pts), "start": pts[0][0] if pts else None, "end": pts[-1][0] if pts else None}
        for k, pts in series.items()
    }
    return series, {"macro_version": mcfg["version"], "coverage": coverage}


def compute_macro_weights_timeline(
    dataset: Dict[str, Any],
    offline: bool = False,
) -> Tuple[List[Dict[str, float]], Dict[str, Any]]:
    """Evaluate `src.macro.engine.evaluate()` strictly point-in-time on each month's first Friday."""
    from src.macro import engine as ME
    from src.macro.config import load as load_macro_cfg

    fridays = dataset["study_fridays"]
    mcfg = load_macro_cfg()
    series, meta = _load_historical_macro_series(fridays[0], fridays[-1], offline=offline)
    # Pre-extract date arrays for fast bisect slicing (zero look-ahead)
    s_dates = {k: [p[0] for p in pts] for k, pts in series.items()}
    sid_to_key = {s["strategy_id"]: s["key"] for s in dataset["cfg"]["strategies"]}
    base_w = {sid_to_key[sid]: float(w) for sid, w in mcfg["allocation"]["base_weights"].items() if sid in sid_to_key}

    weights_by_week: List[Dict[str, float]] = []
    monthly_log: List[Dict[str, Any]] = []
    cur_w = dict(base_w)
    prev_ym = ""
    for wi, fri in enumerate(fridays):
        ym = fri[:7]
        if ym != prev_ym:
            prev_ym = ym
            sliced = {k: pts[: bisect.bisect_right(s_dates[k], fri)] for k, pts in series.items()}
            internal = {}
            for s in dataset["cfg"]["strategies"]:
                sk = s["key"]
                internal[s["strategy_id"]] = dataset["scored"]["strategies"][sk]["macro_thermometer"][wi]
            snap = ME.evaluate(sliced, fri, internal=internal, cfg=mcfg)
            sug = snap["allocation"]["suggested_weights"]
            cur_w = {sid_to_key[sid]: float(w) for sid, w in sug.items() if sid in sid_to_key}
            tot = sum(cur_w.values()) or 1.0
            cur_w = {k: v / tot for k, v in cur_w.items()}
            monthly_log.append({
                "date": fri,
                "weights": {k: round(v, 4) for k, v in cur_w.items()},
                "has_oas": bool(snap["credit"]["hy_oas"]["value"] is not None),
                "macro_alert_level": int(snap["tactical"]["alert_level"]),
                "vix_state": snap["tactical"]["vix_state"],
                "credit_state": snap["credit"]["state"],
            })
        weights_by_week.append(cur_w)

    meta["months_evaluated"] = len(monthly_log)
    meta["months_with_oas"] = sum(1 for x in monthly_log if x["has_oas"])
    meta["avg_weights_all"] = {
        k: round(float(np.mean([x["weights"][k] for x in monthly_log])), 4) for k in base_w
    } if monthly_log else base_w
    full_start = dataset["cfg"]["combined"]["macro_full_subperiod_start"]
    sub_log = [x for x in monthly_log if x["date"] >= full_start]
    meta["avg_weights_full_subperiod"] = {
        k: round(float(np.mean([x["weights"][k] for x in sub_log])), 4) for k in base_w
    } if sub_log else {}
    meta["monthly_log"] = monthly_log
    return weights_by_week, meta


def combine_sleeves(
    sleeve_navs: Dict[str, np.ndarray],
    fridays: List[str],
    target_weights_by_week: List[Dict[str, float]],
    rebalance_cost_bps: float = 15.0,
) -> np.ndarray:
    """Combine three strategy equity curves with monthly target-weight rebalancing and turnover friction."""
    keys = sorted(sleeve_navs)
    n_w = len(fridays)
    cost = float(rebalance_cost_bps) / 10000.0
    out = np.empty(n_w, dtype=float)
    w0 = target_weights_by_week[0]
    sleeve_val = {k: float(w0[k]) for k in keys}
    out[0] = sum(sleeve_val.values())
    prev_ym = fridays[0][:7]
    for i in range(1, n_w):
        for k in keys:
            a0, a1 = sleeve_navs[k][i - 1], sleeve_navs[k][i]
            if a0 > 0 and math.isfinite(a1):
                sleeve_val[k] *= a1 / a0
        tot = sum(sleeve_val.values())
        ym = fridays[i][:7]
        if ym != prev_ym and tot > 0:
            prev_ym = ym
            tw = target_weights_by_week[i]
            delta = sum(abs(tot * float(tw[k]) - sleeve_val[k]) for k in keys)
            # One-way turnover is half the sum of absolute buy/sell deltas; apply cost to total traded dollars
            fee = delta * cost
            tot_after = max(0.0, tot - fee)
            sleeve_val = {k: tot_after * float(tw[k]) for k in keys}
            tot = tot_after
        out[i] = tot
    return out


# ---------------------------------------------------------------------------
# Full study runner
# ---------------------------------------------------------------------------

def _post_exit_audit(
    trades: List[Dict[str, Any]],
    dataset: Dict[str, Any],
    spy_adj: np.ndarray,
    horizon_weeks: int,
    reason_prefix: Optional[str] = None,
) -> Dict[str, Any]:
    """Measure stock minus SPY return over `horizon_weeks` after closed exits."""
    n_w = len(dataset["study_fridays"])
    sma_off = dataset["sma_offset"]
    px_weekly = dataset["px_weekly"]
    excess: List[float] = []
    for t in trades:
        if t.get("open") or t.get("delisted"):
            continue
        if reason_prefix and not str(t.get("exit_reason") or "").startswith(reason_prefix):
            continue
        w0 = int(t["exit_week"])
        w1 = w0 + horizon_weeks
        if w1 >= n_w:
            continue
        arr = px_weekly.get(t["ticker"])
        if arr is None:
            continue
        a0, a1 = float(arr["adj"][sma_off + w0]), float(arr["adj"][sma_off + w1])
        b0, b1 = float(spy_adj[w0]), float(spy_adj[w1])
        if math.isfinite(a0) and math.isfinite(a1) and a0 > 0 and math.isfinite(b0) and math.isfinite(b1) and b0 > 0:
            excess.append((a1 / a0 - 1.0) - (b1 / b0 - 1.0))
    if not excess:
        return {"n": 0, "good_pct": None, "median_excess_spy": None, "missed_gt50": 0}
    ea = np.array(excess, dtype=float)
    return {
        "n": len(excess),
        "good_pct": float(np.mean(ea < 0.0)),
        "median_excess_spy": float(np.median(ea)),
        "missed_gt50": int(np.sum(ea > 0.50)),
    }


def _subperiod_alpha(nav: np.ndarray, fridays: List[str], bench: np.ndarray, d_start: str, d_end: str) -> Optional[float]:
    i0 = bisect.bisect_left(fridays, d_start)
    i1 = bisect.bisect_right(fridays, d_end) - 1
    if i1 <= i0 + 4 or i1 >= len(nav):
        return None
    if not (nav[i0] > 0 and nav[i1] > 0 and bench[i0] > 0 and bench[i1] > 0):
        return None
    yrs = _years_span(fridays[i0], fridays[i1])
    return float((nav[i1] / nav[i0]) ** (1.0 / yrs) - (bench[i1] / bench[i0]) ** (1.0 / yrs))


def _downsample_series(values: np.ndarray, ndigits: int = 4) -> List[float]:
    return [round(float(x), ndigits) for x in values]


def _parse_split(raw: Any) -> Optional[Tuple[float, float]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        a, b = float(raw[0]), float(raw[1])
        if 0.0 < a < 1.0 and 0.0 < b < 1.0:
            return (a, b)
    return None


def _make_agile_deterioration_fn(
    ds: Dict[str, Any],
    timelines: Dict[int, Tuple[List[str], List[Dict[str, Any]]]],
    skey: str,
) -> Callable[[int, int, Dict[str, Any]], Optional[str]]:
    """Small-cap 1Q agile deterioration guard (reads thresholds from strategy config `exit_monitoring`)."""
    from src.study import exit_study as ES

    strat = ds["strategies"][skey]
    ag = (strat.get("exit_monitoring") or {}).get("agile_deterioration") or {}
    dem_cfg = ag.get("demand_break") or {}
    mar_cfg = ag.get("margin_cash_break") or {}
    srv_cfg = ag.get("survival_guard") or {}

    pace_max = float(dem_cfg.get("pace_2q_yoy_below", 0.06))
    peer_gap = float(dem_cfg.get("vs_peer_g1_below", -0.07))
    decel_max = float(dem_cfg.get("decel_vs_g3_below", -0.14))
    def_spread = float(dem_cfg.get("deferred_rev_spread_below", -0.08))

    gm_drop = float(mar_cfg.get("gross_margin_drop_from_entry", -0.025))
    gm_3y = float(mar_cfg.get("gross_margin_vs_3y_below", -0.025))
    pre_rnd_drop = float(mar_cfg.get("pre_rnd_om_drop_from_entry", -0.05))
    maint_drop = float(mar_cfg.get("maint_fcf_drop_from_entry", -0.05))
    roic_drop = float(mar_cfg.get("roic_drop_from_entry", -0.06))
    wc_bloat = float(mar_cfg.get("wc_bloat_above", 0.12))

    runway_min = float(srv_cfg.get("cash_runway_months_below", 18.0))
    dil_max = float(srv_cfg.get("dilution_yoy_above", 0.08))
    nd_ebit_max = float(srv_cfg.get("net_debt_to_ebit_above", 5.0))

    fridays = ds["study_fridays"]
    sdata = ds["scored"]["strategies"][skey]
    q_mat = sdata["quality"]
    c_mat = sdata["combined"]
    flags = sdata["flags"]
    qmin = float(strat["selection"]["min_quality"])

    def _check(ci: int, w: int, pos: Dict[str, Any]) -> Optional[str]:
        if "entry_rec" not in pos:
            pos["entry_rec"] = ES._lookup_rec(timelines, ci, pos["entry_date"])
        cur_rec = ES._lookup_rec(timelines, ci, fridays[w])
        if cur_rec is None:
            return None
        fl = int(flags[ci, w])
        passed = bool(fl & 2)
        qs = _safe_float(q_mat[ci, w])
        cs = _safe_float(c_mat[ci, w])
        st = ES.compute_filing_state(
            pos["entry_rec"], cur_rec, pos.get("entry_quality"), qs, passed, cs, qmin, "iv_11"
        )
        # 1. Survival guard (runway / dilution / leverage)
        runway = st.get("cash_runway_months")
        dil = st.get("dilution_yoy")
        nd_e = st.get("net_debt_to_ebit")
        if (
            (runway is not None and runway < runway_min)
            or (dil is not None and dil >= dil_max)
            or (nd_e is not None and nd_e >= nd_ebit_max)
        ):
            return "sc_fatal_survival"
        # 2. Cross-confirmed demand break + margin/cash/working-capital break
        p2q = st.get("recent_2q_yoy")
        vpeer = st.get("rev_vs_peer_g1")
        decel = st.get("decel_vs_g3")
        drev = st.get("deferred_rev_spread")
        dem = (
            (p2q is not None and p2q <= pace_max)
            or (vpeer is not None and vpeer <= peer_gap)
            or (decel is not None and decel <= decel_max)
            or (drev is not None and drev <= def_spread)
        )
        if not dem:
            return None
        d_gm = st.get("delta_gm_entry")
        gm3 = st.get("gm_vs_3y")
        d_pre = st.get("delta_pre_rnd_om_entry")
        d_mf = st.get("delta_maint_fcf_entry")
        d_ro = st.get("delta_roic_entry")
        wcb = st.get("wc_bloat")
        mar = (
            (d_gm is not None and d_gm <= gm_drop)
            or (gm3 is not None and gm3 <= gm_3y)
            or (d_pre is not None and d_pre <= pre_rnd_drop)
            or (d_mf is not None and d_mf <= maint_drop)
            or (d_ro is not None and d_ro <= roic_drop)
            or (wcb is not None and wcb >= wc_bloat)
        )
        return "sc_xconf_early" if mar else None

    return _check


def run(
    cfg: Dict[str, Any],
    start: Optional[str] = None,
    end: Optional[str] = None,
    rebuild: bool = False,
    offline: bool = False,
    workers: int = 6,
) -> Dict[str, Any]:
    """Execute the full historical comparison and return the JSON-serializable results dictionary."""
    from src.deep.config import load as load_deep_cfg

    ds = W.prepare_dataset(cfg, start=start, end=end, rebuild=rebuild, offline=offline, workers=workers)
    fridays = ds["study_fridays"]
    bench_adj = ds["bench_adj"]
    cash_sym = cfg["benchmarks"]["cash_etf"]
    alt_cash_sym = cfg["benchmarks"].get("cash_etf_alt")
    rf_adj = bench_adj[cash_sym]
    spy_adj = bench_adj["SPY"]
    alt_cash_adj = bench_adj.get(alt_cash_sym) if alt_cash_sym else None

    thresholds = [int(t) for t in cfg["entry"]["thresholds"]]
    val_main = float(cfg["exit"]["valuation_expensive_below"])
    val_sens = float(cfg["exit"]["valuation_expensive_sensitivity"])
    val_basis_def = str(cfg["exit"].get("valuation_basis", "all"))
    sma_def = int(cfg["exit"]["sma_weeks"])
    trim_trig = float(cfg["portfolio"]["trim_trigger"])
    trim_tgt = float(cfg["portfolio"]["trim_target"])
    roll_yrs = [int(y) for y in cfg["portfolio"]["rolling_windows_years"]]
    stress_yrs = [int(y) for y in cfg["portfolio"]["stress_years"]]
    horizons = [int(h) for h in cfg["portfolio"]["pme_fixed_horizons_years"]]
    top_k = int(cfg["portfolio"].get("top_dependency_k", 3))
    stress_rets = [float(r) for r in cfg["survivorship"]["stress_returns"]]

    results_strats: Dict[str, Any] = {}
    nav_store: Dict[Tuple[str, int, str, str], np.ndarray] = {}  # (skey, th, esc_id, mode) -> nav
    rec_nav_store: Dict[Tuple[str, int, str], np.ndarray] = {}   # (skey, th, mode) -> exit_policy nav

    # Load point-in-time filing timelines only when at least one strategy uses agile deterioration
    needs_agile = any(
        bool((sm.get("exit_policy") or {}).get("agile_deterioration"))
        or any(bool(m.get("agile_deterioration")) for m in (sm.get("exit_matrix") or []))
        for sm in cfg["strategies"]
    )
    agile_timelines: Optional[Dict[int, Tuple[List[str], List[Dict[str, Any]]]]] = None
    if needs_agile:
        from src.study import exit_study as ES, growth_study
        growth_study.build_panel(rebuild=rebuild, workers=workers, online=not offline)
        agile_timelines = ES.load_or_build_timelines(ds, rebuild=rebuild, workers=workers)

    try:
        for sm in cfg["strategies"]:
            skey = sm["key"]
            strat = ds["strategies"][skey]
            prof = ds["profiles"][skey]
            cost_bps = float(sm["cost_bps"])
            ep = sm.get("exit_policy") or {}
            s_val_main = float(ep.get("val_expensive_below", val_main))
            s_val_basis = str(ep.get("val_basis", val_basis_def))
            s_sma_w = int(ep.get("sma_weeks", sma_def))
            s_veto = list(ep.get("entry_veto_any_red") or []) or None
            b_keys = list(dict.fromkeys(
                list(cfg["benchmarks"]["common"])
                + ([sm["primary_benchmark"]] if sm.get("primary_benchmark") else [])
                + list(sm.get("extra_benchmarks") or [])
            ))
            sdata = ds["scored"]["strategies"][skey]
            logger.info(f"Simulating {skey} ({strat['strategy_id']} {strat['strategy_version']}, DEEP {prof.get('version')})...")

            # Per-strategy summary & matrix by threshold and escalón
            th_blocks: Dict[str, Any] = {}
            policy_by_threshold = {}
            approved_policy_blk: Optional[Dict[str, Any]] = None
            for th in thresholds:
                esc_blocks: Dict[str, Any] = {}
                for esc in ESCALONES:
                    eid = esc["id"]
                    d_ent = esc["deep_entry"]
                    emode = esc["exit_mode"]

                    # Prueba A1 (idle cash in BIL)
                    sim_a1 = simulate_portfolio(
                        ds, skey, th, d_ent, emode, rf_adj, s_val_main, cost_bps,
                        sma_weeks=s_sma_w, val_basis=s_val_basis, entry_veto_any_red=s_veto if d_ent else None,
                    )
                    m_a1 = equity_metrics(sim_a1["nav"], fridays, bench_adj, rf_adj, b_keys, roll_yrs, stress_yrs)
                    dd_a1 = drawdown_stats(sim_a1["nav"], fridays)["series"]
                    nav_store[(skey, th, eid, "a1")] = sim_a1["nav"]

                    # Prueba A2 (idle cash in SPY)
                    sim_a2 = simulate_portfolio(
                        ds, skey, th, d_ent, emode, spy_adj, s_val_main, cost_bps,
                        sma_weeks=s_sma_w, val_basis=s_val_basis, entry_veto_any_red=s_veto if d_ent else None,
                    )
                    m_a2 = equity_metrics(sim_a2["nav"], fridays, bench_adj, rf_adj, b_keys, roll_yrs, stress_yrs)
                    dd_a2 = drawdown_stats(sim_a2["nav"], fridays)["series"]
                    nav_store[(skey, th, eid, "a2")] = sim_a2["nav"]

                    # Prueba B (same dollar, same date PME) + fixed 1/3/5y horizon control
                    pme_b = _pme_block(sim_a1["trades"], bench_adj, b_keys, top_k=top_k)
                    fixed_b = fixed_horizon_control(sim_a1["trades"], ds, b_keys, horizons, cost_bps)

                    # Sensitivities (compact summary on A1 + A2 CAGR/MDD/Alpha)
                    sens: Dict[str, Any] = {}
                    s_val25 = simulate_portfolio(
                        ds, skey, th, d_ent, emode, rf_adj, val_sens, cost_bps,
                        sma_weeks=s_sma_w, val_basis=s_val_basis,
                    )
                    sens[f"val_lt_{int(val_sens)}"] = {
                        "label": f"Llave valoración < {int(val_sens)} (A1)",
                        "cagr": equity_metrics(s_val25["nav"], fridays, bench_adj, rf_adj, b_keys, [], [])["cagr"],
                        "alpha_spy": equity_metrics(s_val25["nav"], fridays, bench_adj, rf_adj, ["SPY"], [], [])["alpha"]["SPY"],
                        "max_drawdown": drawdown_stats(s_val25["nav"], fridays)["max_dd"],
                        "avg_cash_pct": s_val25["ops"]["avg_cash_pct"],
                        "total_sells": s_val25["ops"]["total_sells"],
                        "exit_reasons": s_val25["ops"]["exit_reasons"],
                    }
                    s_trim = simulate_portfolio(
                        ds, skey, th, d_ent, emode, rf_adj, s_val_main, cost_bps,
                        trim_trigger=trim_trig, trim_target=trim_tgt,
                        sma_weeks=s_sma_w, val_basis=s_val_basis,
                    )
                    mt = equity_metrics(s_trim["nav"], fridays, bench_adj, rf_adj, ["SPY"], [], [])
                    sens["trim_15_to_10"] = {
                        "label": f"Recorte > {int(trim_trig * 100)} % a {int(trim_tgt * 100)} % (A1)",
                        "cagr": mt["cagr"],
                        "alpha_spy": mt["alpha"]["SPY"],
                        "max_drawdown": mt["max_drawdown"],
                        "avg_cash_pct": s_trim["ops"]["avg_cash_pct"],
                        "total_trims": s_trim["ops"]["total_trims"],
                    }
                    if alt_cash_adj is not None:
                        s_shy = simulate_portfolio(
                            ds, skey, th, d_ent, emode, alt_cash_adj, s_val_main, cost_bps,
                            sma_weeks=s_sma_w, val_basis=s_val_basis,
                        )
                        mshy = equity_metrics(s_shy["nav"], fridays, bench_adj, rf_adj, ["SPY"], [], [])
                        sens[f"cash_{alt_cash_sym.lower()}"] = {
                            "label": f"Efectivo en {alt_cash_sym} (vs {cash_sym})",
                            "cagr": mshy["cagr"],
                            "alpha_spy": mshy["alpha"]["SPY"],
                            "max_drawdown": mshy["max_drawdown"],
                        }
                    if emode == "fast_combined":
                        s_qm = simulate_portfolio(
                            ds, skey, th, d_ent, "fast_quality", rf_adj, s_val_main, cost_bps,
                            sma_weeks=s_sma_w, val_basis=s_val_basis,
                        )
                        mqm = equity_metrics(s_qm["nav"], fridays, bench_adj, rf_adj, b_keys, [], [])
                        s_qm_a2 = simulate_portfolio(
                            ds, skey, th, d_ent, "fast_quality", spy_adj, s_val_main, cost_bps,
                            sma_weeks=s_sma_w, val_basis=s_val_basis,
                        )
                        mqm2 = equity_metrics(s_qm_a2["nav"], fridays, bench_adj, rf_adj, ["SPY"], [], [])
                        sens["exit_quality_mandate"] = {
                            "label": "Salida deterioro: calidad/mandato (vs combined < 75)",
                            "cagr": mqm["cagr"],
                            "cagr_a2": mqm2["cagr"],
                            "alpha_spy": mqm["alpha"]["SPY"],
                            "alpha_spy_a2": mqm2["alpha"]["SPY"],
                            "max_drawdown": mqm["max_drawdown"],
                            "avg_cash_pct": s_qm["ops"]["avg_cash_pct"],
                            "avg_positions": s_qm["ops"]["avg_positions"],
                            "total_sells": s_qm["ops"]["total_sells"],
                            "exit_reasons": s_qm["ops"]["exit_reasons"],
                        }

                    # Survivorship stress tests (Choice A3)
                    del_prim = _dedupe_delisted(sdata["delisted_primary"], th, require_deep=d_ent)
                    del_qonly = _dedupe_delisted_quality(sdata["delisted_quality_only"], th, require_deep=d_ent)
                    stress_out: Dict[str, Any] = {}
                    cost_r = cost_bps / 10000.0
                    for sr in stress_rets:
                        sk_lbl = f"{int(round(sr * 100))}%"
                        st_a1 = simulate_portfolio(
                            ds, skey, th, d_ent, emode, rf_adj, s_val_main, cost_bps,
                            delisted_inject=del_prim, delisted_stress_return=sr,
                            sma_weeks=s_sma_w, val_basis=s_val_basis,
                            entry_veto_any_red=s_veto if d_ent else None,
                        )
                        st_a2 = simulate_portfolio(
                            ds, skey, th, d_ent, emode, spy_adj, s_val_main, cost_bps,
                            delisted_inject=del_prim, delisted_stress_return=sr,
                            sma_weeks=s_sma_w, val_basis=s_val_basis,
                            entry_veto_any_red=s_veto if d_ent else None,
                        )
                        ma1_s = equity_metrics(st_a1["nav"], fridays, bench_adj, rf_adj, b_keys, [], [])
                        ma2_s = equity_metrics(st_a2["nav"], fridays, bench_adj, rf_adj, b_keys, [], [])
                        # Prueba B stress: add EVERY unique delisted candidate (even if portfolio slots were full -> strict!)
                        del_trades_b = [
                            {
                                "ticker": f"CIK{d['cik']}", "cik": d["cik"], "name": d["name"], "delisted": True,
                                "entry_week": int(d["entry_week"]), "entry_date": d["entry_date"],
                                "exit_week": int(d["exit_week"]), "exit_date": d["exit_date"],
                                "hold_weeks": max(1, int(d["exit_week"]) - int(d["entry_week"])),
                                "net_return": (1.0 + sr) * (1.0 - cost_r) ** 2 - 1.0 if sr > -1.0 else -1.0,
                                "open": False,
                            }
                            for d in del_prim
                        ]
                        pme_s = _pme_block(sim_a1["trades"] + del_trades_b, bench_adj, b_keys, top_k=top_k)
                        stress_out[sk_lbl] = {
                            "stress_return": sr,
                            "a1_cagr": ma1_s["cagr"],
                            "a1_alpha": ma1_s["alpha"],
                            "a1_max_drawdown": ma1_s["max_drawdown"],
                            "a1_delisted_entered": st_a1["ops"]["delisted_entered"],
                            "a2_cagr": ma2_s["cagr"],
                            "a2_alpha": ma2_s["alpha"],
                            "b_n_trades": pme_s["n_trades"],
                            "b_mean_return": pme_s.get("mean_return"),
                            "b_median_return": pme_s.get("median_return"),
                            "b_spy": (pme_s.get("benchmarks") or {}).get("SPY"),
                            "b_primary": (pme_s.get("benchmarks") or {}).get(sm["primary_benchmark"]),
                        }

                    n_healthy = sum(1 for d in del_prim if d.get("last_healthy") is True)
                    n_unhealthy = sum(1 for d in del_prim if d.get("last_healthy") is False)
                    esc_blocks[eid] = {
                        "id": eid,
                        "num": esc["num"],
                        "label": esc["label"],
                        "a1": m_a1,
                        "a2": m_a2,
                        "ops": sim_a1["ops"],
                        "pme": pme_b,
                        "fixed_horizons": fixed_b,
                        "sensitivities": sens,
                        "survivorship": {
                            "primary_count": len(del_prim),
                            "primary_healthy_proxy": n_healthy,
                            "primary_distressed_proxy": n_unhealthy,
                            "primary_unknown_proxy": len(del_prim) - n_healthy - n_unhealthy,
                            "quality_only_count": len(del_qonly),
                            "primary_list": del_prim,
                            "quality_only_list": del_qonly,
                            "stress": stress_out,
                        },
                        "series": {
                            "a1_nav": _downsample_series(sim_a1["nav"]),
                            "a2_nav": _downsample_series(sim_a2["nav"]),
                            "a1_dd": _downsample_series(dd_a1),
                            "a2_dd": _downsample_series(dd_a2),
                            "cash_weight": _downsample_series(sim_a1["cash_weight"], 3),
                            "npos": [int(x) for x in sim_a1["npos"]],
                        },
                        "trades_sample_top": sorted(sim_a1["trades"], key=lambda t: -t["net_return"])[:10],
                        "trades_sample_worst": sorted(sim_a1["trades"], key=lambda t: t["net_return"])[:10],
                    }
                th_blocks[str(th)] = esc_blocks

                # Store configured per-strategy operating policy equity curve
                if ep:
                    ep_mode = str(ep.get("exit_mode", "fast_combined"))
                    ep_de = bool(ep.get("deep_entry", True))
                    ep_persist = int(ep.get("deterioration_persist_filings", 1))
                    ep_qdrop = float(ep["quality_drop_from_entry"]) if ep.get("quality_drop_from_entry") is not None else None
                    ep_step1 = int(ep["step1_sma_weeks"]) if ep.get("step1_sma_weeks") else None
                    ep_split = _parse_split(ep.get("overextension_exit_split"))
                    ep_agile_fn = (
                        _make_agile_deterioration_fn(ds, agile_timelines, skey)
                        if (ep.get("agile_deterioration") and agile_timelines is not None)
                        else None
                    )
                    sa1_ep = simulate_portfolio(
                        ds, skey, th, ep_de, ep_mode, rf_adj, s_val_main, cost_bps,
                        sma_weeks=s_sma_w, val_basis=s_val_basis, entry_veto_any_red=s_veto if ep_de else None,
                        deterioration_persist_filings=ep_persist, quality_drop_from_entry=ep_qdrop,
                        extra_deterioration_fn=ep_agile_fn,
                        step1_sma_weeks=ep_step1, overextension_exit_split=ep_split,
                    )
                    sa2_ep = simulate_portfolio(
                        ds, skey, th, ep_de, ep_mode, spy_adj, s_val_main, cost_bps,
                        sma_weeks=s_sma_w, val_basis=s_val_basis, entry_veto_any_red=s_veto if ep_de else None,
                        deterioration_persist_filings=ep_persist, quality_drop_from_entry=ep_qdrop,
                        extra_deterioration_fn=ep_agile_fn,
                        step1_sma_weeks=ep_step1, overextension_exit_split=ep_split,
                    )
                    rec_nav_store[(skey, th, "a1")] = sa1_ep["nav"]
                    rec_nav_store[(skey, th, "a2")] = sa2_ep["nav"]
                    auto = strat["selection"]["auto_threshold"]
                    policy_by_threshold[str(th)] = {
                        "threshold": th, "automatic_threshold": auto,
                        "a1": equity_metrics(sa1_ep["nav"], fridays, bench_adj, rf_adj, b_keys, roll_yrs, stress_yrs),
                        "a2": equity_metrics(sa2_ep["nav"], fridays, bench_adj, rf_adj, b_keys, roll_yrs, stress_yrs),
                        "ops": sa1_ep["ops"], "mean_positions": float(np.mean(sa1_ep["npos"])),
                        "mean_exposure": float(1 - np.mean(sa1_ep["cash_weight"])),
                        "cash_only_weeks": int(np.count_nonzero(sa1_ep["npos"] == 0)),
                        "manual_entries": [t for t in sa1_ep["trades"] if t["entry_combined"] < auto],
                        "trades": sa1_ep["trades"],
                        "a1_nav": sa1_ep["nav"].tolist(), "a2_nav": sa2_ep["nav"].tolist(),
                    }
                    if ep_mode == "fast_combined" and s_val_main > 0:
                        differences = []
                        for name, cash, reference in (("a1", rf_adj, sa1_ep), ("a2", spy_adj, sa2_ep)):
                            plain = simulate_portfolio(ds, skey, th, ep_de, ep_mode, cash, 0, cost_bps,
                                                       entry_veto_any_red=s_veto if ep_de else None)
                            if (plain["trades"] != reference["trades"] or plain["ops"] != reference["ops"]
                                    or not np.array_equal(plain["nav"], reference["nav"])):
                                differences.append(name)
                        policy_by_threshold[str(th)]["two_key_differences"] = differences

                    if th == int(ep.get("threshold", thresholds[0])):
                        m_ep_a1 = policy_by_threshold[str(th)]["a1"]
                        m_ep_a2 = policy_by_threshold[str(th)]["a2"]
                        dd_ep_a1 = drawdown_stats(sa1_ep["nav"], fridays)["series"]
                        dd_ep_a2 = drawdown_stats(sa2_ep["nav"], fridays)["series"]
                        pme_ep = _pme_block(sa1_ep["trades"], bench_adj, b_keys, top_k=top_k)
                        fixed_ep = fixed_horizon_control(sa1_ep["trades"], ds, b_keys, horizons, cost_bps)
                        del_prim_ep = _dedupe_delisted(sdata["delisted_primary"], th, require_deep=ep_de)
                        del_qonly_ep = _dedupe_delisted_quality(sdata["delisted_quality_only"], th, require_deep=ep_de)
                        stress_ep: Dict[str, Any] = {}
                        cost_r = cost_bps / 10000.0
                        for sr in stress_rets:
                            sk_lbl = f"{int(round(sr * 100))}%"
                            st_ep_a1 = simulate_portfolio(
                                ds, skey, th, ep_de, ep_mode, rf_adj, s_val_main, cost_bps,
                                delisted_inject=del_prim_ep, delisted_stress_return=sr,
                                sma_weeks=s_sma_w, val_basis=s_val_basis,
                                entry_veto_any_red=s_veto if ep_de else None,
                                deterioration_persist_filings=ep_persist, quality_drop_from_entry=ep_qdrop,
                                extra_deterioration_fn=ep_agile_fn,
                                step1_sma_weeks=ep_step1, overextension_exit_split=ep_split,
                            )
                            st_ep_a2 = simulate_portfolio(
                                ds, skey, th, ep_de, ep_mode, spy_adj, s_val_main, cost_bps,
                                delisted_inject=del_prim_ep, delisted_stress_return=sr,
                                sma_weeks=s_sma_w, val_basis=s_val_basis,
                                entry_veto_any_red=s_veto if ep_de else None,
                                deterioration_persist_filings=ep_persist, quality_drop_from_entry=ep_qdrop,
                                extra_deterioration_fn=ep_agile_fn,
                                step1_sma_weeks=ep_step1, overextension_exit_split=ep_split,
                            )
                            ma1_se = equity_metrics(st_ep_a1["nav"], fridays, bench_adj, rf_adj, b_keys, [], [])
                            ma2_se = equity_metrics(st_ep_a2["nav"], fridays, bench_adj, rf_adj, b_keys, [], [])
                            del_tr_ep = [
                                {
                                    "ticker": f"CIK{d['cik']}", "cik": d["cik"], "name": d["name"], "delisted": True,
                                    "entry_week": int(d["entry_week"]), "entry_date": d["entry_date"],
                                    "exit_week": int(d["exit_week"]), "exit_date": d["exit_date"],
                                    "hold_weeks": max(1, int(d["exit_week"]) - int(d["entry_week"])),
                                    "net_return": (1.0 + sr) * (1.0 - cost_r) ** 2 - 1.0 if sr > -1.0 else -1.0,
                                    "open": False,
                                }
                                for d in del_prim_ep
                            ]
                            pme_se = _pme_block(sa1_ep["trades"] + del_tr_ep, bench_adj, b_keys, top_k=top_k)
                            stress_ep[sk_lbl] = {
                                "stress_return": sr,
                                "a1_cagr": ma1_se["cagr"],
                                "a1_alpha": ma1_se["alpha"],
                                "a1_max_drawdown": ma1_se["max_drawdown"],
                                "a1_delisted_entered": st_ep_a1["ops"]["delisted_entered"],
                                "a2_cagr": ma2_se["cagr"],
                                "a2_alpha": ma2_se["alpha"],
                                "b_n_trades": pme_se["n_trades"],
                                "b_mean_return": pme_se.get("mean_return"),
                                "b_median_return": pme_se.get("median_return"),
                                "b_spy": (pme_se.get("benchmarks") or {}).get("SPY"),
                                "b_primary": (pme_se.get("benchmarks") or {}).get(sm["primary_benchmark"]),
                            }
                        n_h_ep = sum(1 for d in del_prim_ep if d.get("last_healthy") is True)
                        n_u_ep = sum(1 for d in del_prim_ep if d.get("last_healthy") is False)
                        approved_policy_blk = {
                            "id": "approved_policy",
                            "label": f"Política aprobada (≥ {th})",
                            "threshold": th,
                            "a1": m_ep_a1,
                            "a2": m_ep_a2,
                            "alpha_12_18": _subperiod_alpha(sa1_ep["nav"], fridays, spy_adj, "2012-01-01", "2018-12-31"),
                            "alpha_19_26": _subperiod_alpha(sa1_ep["nav"], fridays, spy_adj, "2019-01-01", fridays[-1]),
                            "ops": sa1_ep["ops"],
                            "pme": pme_ep,
                            "fixed_horizons": fixed_ep,
                            "survivorship": {
                                "primary_count": len(del_prim_ep),
                                "primary_healthy_proxy": n_h_ep,
                                "primary_distressed_proxy": n_u_ep,
                                "primary_unknown_proxy": len(del_prim_ep) - n_h_ep - n_u_ep,
                                "quality_only_count": len(del_qonly_ep),
                                "stress": stress_ep,
                            },
                            "series": {
                                "a1_nav": _downsample_series(sa1_ep["nav"]),
                                "a2_nav": _downsample_series(sa2_ep["nav"]),
                                "a1_dd": _downsample_series(dd_ep_a1),
                                "a2_dd": _downsample_series(dd_ep_a2),
                                "cash_weight": _downsample_series(sa1_ep["cash_weight"], 3),
                                "npos": [int(x) for x in sa1_ep["npos"]],
                            },
                            "trades_sample_top": sorted(sa1_ep["trades"], key=lambda t: -t["net_return"])[:10],
                            "trades_sample_worst": sorted(sa1_ep["trades"], key=lambda t: t["net_return"])[:10],
                        }

            # Detailed exit-rule comparison matrix (vProf + SMA 40/50/100s + persistence variants)
            exit_matrix_out: Dict[str, List[Dict[str, Any]]] = {}
            em_cfg = sm.get("exit_matrix") or []
            if em_cfg:
                pb = sm["primary_benchmark"]
                for th in thresholds:
                    if skey in ("mid-large", "small") and th == 90:
                        continue
                    rows_em: List[Dict[str, Any]] = []
                    for spec_m in em_cfg:
                        de_m = bool(spec_m.get("deep_entry", True))
                        xm_m = str(spec_m.get("exit_mode", "fast_combined"))
                        vb_m = float(spec_m.get("val_below", s_val_main))
                        sw_m = int(spec_m.get("sma_weeks", s_sma_w))
                        basis_m = str(spec_m.get("val_basis", s_val_basis))
                        veto_m = list(spec_m.get("entry_veto_any_red") or []) or None
                        persist_m = int(spec_m.get("deterioration_persist_filings", 1))
                        qdrop_m = float(spec_m["quality_drop_from_entry"]) if spec_m.get("quality_drop_from_entry") is not None else None
                        step1_m = int(spec_m["step1_sma_weeks"]) if spec_m.get("step1_sma_weeks") else None
                        split_m = _parse_split(spec_m.get("overextension_exit_split"))
                        agile_m_fn = (
                            _make_agile_deterioration_fn(ds, agile_timelines, skey)
                            if (spec_m.get("agile_deterioration") and agile_timelines is not None)
                            else None
                        )
                        r1 = simulate_portfolio(
                            ds, skey, th, de_m, xm_m, rf_adj, vb_m, cost_bps,
                            sma_weeks=sw_m, val_basis=basis_m, entry_veto_any_red=veto_m if de_m else None,
                            deterioration_persist_filings=persist_m, quality_drop_from_entry=qdrop_m,
                            extra_deterioration_fn=agile_m_fn,
                            step1_sma_weeks=step1_m, overextension_exit_split=split_m,
                        )
                        r2 = simulate_portfolio(
                            ds, skey, th, de_m, xm_m, spy_adj, vb_m, cost_bps,
                            sma_weeks=sw_m, val_basis=basis_m, entry_veto_any_red=veto_m if de_m else None,
                            deterioration_persist_filings=persist_m, quality_drop_from_entry=qdrop_m,
                            extra_deterioration_fn=agile_m_fn,
                            step1_sma_weeks=step1_m, overextension_exit_split=split_m,
                        )
                        m1 = equity_metrics(r1["nav"], fridays, bench_adj, rf_adj, b_keys, [], stress_yrs)
                        m2 = equity_metrics(r2["nav"], fridays, bench_adj, rf_adj, ["SPY"], [], [])
                        pm = _pme_block(r1["trades"], bench_adj, b_keys, top_k=top_k)
                        pme_spy = ((pm.get("benchmarks") or {}).get("SPY") or {}).get("pme")
                        pme_pb = ((pm.get("benchmarks") or {}).get(pb) or {}).get("pme")
                        pme_no3 = (((pm.get("top_k_excluded") or {}).get("benchmarks") or {}).get("SPY") or {}).get("pme")
                        ov_trades = [
                            {
                                "ticker": t["ticker"], "exit_date": t["exit_date"],
                                "net_return": round(t["net_return"], 4), "exit_valuation": t["exit_valuation"],
                            }
                            for t in r1["trades"] if str(t.get("exit_reason") or "").startswith("dos_llaves")
                        ]
                        rows_em.append({
                            "id": spec_m["id"],
                            "label": spec_m["label"],
                            "deep_entry": de_m,
                            "exit_mode": xm_m,
                            "val_below": vb_m,
                            "sma_weeks": sw_m,
                            "val_basis": basis_m,
                            "a1_cagr": m1["cagr"],
                            "a1_alpha_spy": m1["alpha"].get("SPY"),
                            "a1_alpha_primary": m1["alpha"].get(pb),
                            "a1_alpha_12_18": _subperiod_alpha(r1["nav"], fridays, spy_adj, "2012-01-01", "2018-12-31"),
                            "a1_alpha_19_26": _subperiod_alpha(r1["nav"], fridays, spy_adj, "2019-01-01", fridays[-1]),
                            "a1_max_dd": m1["max_drawdown"],
                            "a1_sharpe": m1["sharpe"],
                            "a2_cagr": m2["cagr"],
                            "a2_alpha_spy": m2["alpha"].get("SPY"),
                            "avg_cash_pct": r1["ops"]["avg_cash_pct"],
                            "avg_positions": r1["ops"]["avg_positions"],
                            "n_trades": pm["n_trades"],
                            "unique_companies": pm["unique_companies"],
                            "pme_spy": pme_spy,
                            "pme_primary": pme_pb,
                            "pme_spy_no_top3": pme_no3,
                            "exit_reasons": r1["ops"]["exit_reasons"],
                            "post_exit_12m_all": _post_exit_audit(r1["trades"], ds, spy_adj, 52),
                            "post_exit_36m_all": _post_exit_audit(r1["trades"], ds, spy_adj, 156),
                            "post_exit_12m_overext": _post_exit_audit(r1["trades"], ds, spy_adj, 52, "dos_llaves"),
                            "post_exit_36m_overext": _post_exit_audit(r1["trades"], ds, spy_adj, 156, "dos_llaves"),
                            "overext_trades": ov_trades,
                        })
                    exit_matrix_out[str(th)] = rows_em

            results_strats[skey] = {
                "meta": sm,
                "strategy_id": strat["strategy_id"],
                "strategy_version": strat["strategy_version"],
                "deep_version": prof.get("version"),
                "min_quality": strat["selection"]["min_quality"],
                "quality_exponent": strat["selection"]["quality_exponent"],
                "benchmarks": b_keys,
                "exit_policy": ep,
                "approved_policy": approved_policy_blk,
                "policy_by_threshold": policy_by_threshold,
                "exit_matrix": exit_matrix_out,
                "thresholds": th_blocks,
            }

        ds["deep_eval"].save()

        # Combined 3-strategy portfolio (Choice A4)
        logger.info("Computing historical Macro weights and combined 3-strategy portfolios...")
        macro_w_tl, macro_meta = compute_macro_weights_timeline(ds, offline=offline)
        fixed_w = {k: float(v) for k, v in cfg["combined"]["fixed_weights"].items()}
        eq_w = {k: float(v) for k, v in cfg["combined"]["equal_weights"].items()}
        fixed_tl = [fixed_w] * len(fridays)
        eq_tl = [eq_w] * len(fridays)
        reb_bps = float(cfg["combined"].get("rebalance_cost_bps", 15.0))
        sub_start = cfg["combined"]["macro_full_subperiod_start"]
        sub_idx = bisect.bisect_left(fridays, sub_start)
        sub_fridays = fridays[sub_idx:] if sub_idx < len(fridays) - 4 else []
        sub_bench = {k: v[sub_idx:] for k, v in bench_adj.items()} if sub_fridays else {}
        sub_rf = rf_adj[sub_idx:] if sub_fridays else np.array([])
        comb_bkeys = list(cfg["benchmarks"]["common"])

        combined_out: Dict[str, Any] = {}
        for th in thresholds:
            combined_out[str(th)] = {}
            for esc in ESCALONES:
                eid = esc["id"]
                mode_out: Dict[str, Any] = {}
                for mode in ("a1", "a2"):
                    sleeves = {sm["key"]: nav_store[(sm["key"], th, eid, mode)] for sm in cfg["strategies"]}
                    variants = {}
                    for vname, vlabel, tl in (
                        ("fixed_40_40_20", "Pesos fijos 40/40/20 %", fixed_tl),
                        ("equal_33_33_33", "Pesos iguales 33/33/33 %", eq_tl),
                        ("macro_bands", "Bandas dinámicas src/macro/", macro_w_tl),
                    ):
                        cnav = combine_sleeves(sleeves, fridays, tl, rebalance_cost_bps=reb_bps)
                        cm = equity_metrics(cnav, fridays, bench_adj, rf_adj, comb_bkeys, roll_yrs, stress_yrs)
                        cdd = drawdown_stats(cnav, fridays)["series"]
                        sub_m = None
                        if sub_fridays:
                            s_sleeves = {k: v[sub_idx:] / v[sub_idx] for k, v in sleeves.items()}
                            s_cnav = combine_sleeves(s_sleeves, sub_fridays, tl[sub_idx:], rebalance_cost_bps=reb_bps)
                            sub_m = equity_metrics(s_cnav, sub_fridays, sub_bench, sub_rf, comb_bkeys, [], [])
                        variants[vname] = {
                            "label": vlabel,
                            "metrics": cm,
                            "subperiod_2024_plus": sub_m,
                            "nav": _downsample_series(cnav),
                            "dd": _downsample_series(cdd),
                        }
                    mode_out[mode] = variants
                combined_out[str(th)][eid] = mode_out

        # Recommended operating-policy combined portfolios (per-strategy configured threshold + exit_policy)
        rec_combined: Dict[str, Any] = {}
        if all((sm["key"], int((sm.get("exit_policy") or {}).get("threshold", thresholds[0])), "a1") in rec_nav_store for sm in cfg["strategies"]):
            approved = {sm["key"]: int(sm["exit_policy"]["threshold"]) for sm in cfg["strategies"]}
            automatic = {k: int(s["selection"]["auto_threshold"]) for k, s in ds["strategies"].items()}
            for label_k, th_map in (("policy_small85", {**approved, "small": automatic["small"]}),
                                    ("policy_small80", approved), ("automatic", automatic)):
                if not all((k, v, "a1") in rec_nav_store for k, v in th_map.items()):
                    continue
                rec_combined[label_k] = {"thresholds": th_map, "modes": {}}
                for mode in ("a1", "a2"):
                    sl = {k: rec_nav_store[(k, v, mode)] for k, v in th_map.items()}
                    vs_out = {}
                    for vname, vlabel, tl in (
                        ("fixed_40_40_20", "Pesos fijos 40/40/20 %", fixed_tl),
                        ("equal_33_33_33", "Pesos iguales 33/33/33 %", eq_tl),
                        ("macro_bands", "Bandas dinámicas src/macro/", macro_w_tl),
                    ):
                        cnav = combine_sleeves(sl, fridays, tl, rebalance_cost_bps=reb_bps)
                        cm = equity_metrics(cnav, fridays, bench_adj, rf_adj, comb_bkeys, roll_yrs, stress_yrs)
                        cdd = drawdown_stats(cnav, fridays)["series"]
                        vs_out[vname] = {
                            "label": vlabel,
                            "metrics": cm,
                            "alpha_12_18": _subperiod_alpha(cnav, fridays, spy_adj, "2012-01-01", "2018-12-31"),
                            "alpha_19_26": _subperiod_alpha(cnav, fridays, spy_adj, "2019-01-01", fridays[-1]),
                            "series": {
                                "nav": _downsample_series(cnav),
                                "dd": _downsample_series(cdd),
                            },
                        }
                    rec_combined[label_k]["modes"][mode] = vs_out

        # Benchmark summary metrics & normalized series (base 1.0 at start)
        bench_summary: Dict[str, Any] = {}
        bench_series: Dict[str, List[float]] = {}
        all_bks = sorted(bench_adj)
        for bk in all_bks:
            ba = bench_adj[bk]
            if len(ba) == len(fridays) and ba[0] > 0:
                norm = ba / ba[0]
                bench_series[bk] = _downsample_series(norm)
                bench_summary[bk] = {
                    "label": cfg["benchmarks"]["labels"].get(bk, bk),
                    "metrics": equity_metrics(norm, fridays, {"SPY": spy_adj}, rf_adj, ["SPY"], [], stress_yrs),
                }
                if sub_fridays and sub_bench[bk][0] > 0:
                    sn = sub_bench[bk] / sub_bench[bk][0]
                    bench_summary[bk]["subperiod_2024_plus"] = equity_metrics(
                        sn, sub_fridays, {"SPY": sub_bench["SPY"]}, sub_rf, ["SPY"], [], []
                    )

        return {
            "meta": {
                "study_id": cfg["study_id"],
                "study_version": cfg["version"],
                "deep_config_version": load_deep_cfg().get("version"),
                "macro_config_version": macro_meta["macro_version"],
                "code_commit": _git_commit(),
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "start_date": fridays[0],
                "end_date": fridays[-1],
                "weeks": len(fridays),
                "years": round(_years_span(fridays[0], fridays[-1]), 2),
                "reference_date": cfg["period"]["reference_date"],
                "calibration_note": cfg["period"]["calibration_note"],
                "counts": ds["counts"],
                "cache_tag": ds["tag"],
                "timeline_key": ds.get("timeline_key"),
                "evidence": {
                    "universe": "reconstructed", "documentary_10k_check": False,
                    "delisting_returns": "stress assumptions, not observed returns",
                    "filing_time": "SEC filing date where acceptance time is absent",
                    "prices": "available histories; residual survivorship bias",
                },
                "parameters": {
                    "thresholds": thresholds,
                    "primary_threshold": cfg["entry"]["primary_threshold"],
                    "max_new_per_week": cfg["entry"]["max_new_per_week"],
                    "deep_no_llm_rules": cfg["entry"]["deep_no_llm_rules"],
                    "fast_combined_below": cfg["exit"]["fast_combined_below"],
                    "deep_critical_reds_from": cfg["exit"]["deep_critical_reds_from"],
                    "valuation_expensive_below": val_main,
                    "valuation_expensive_sensitivity": val_sens,
                    "valuation_basis": val_basis_def,
                    "sma_weeks": cfg["exit"]["sma_weeks"],
                    "sma_weeks_available": ds.get("sma_weeks_available") or [cfg["exit"]["sma_weeks"]],
                    "cooldown_weeks": cfg["exit"]["cooldown_weeks"],
                    "position_size": cfg["portfolio"]["position_size"],
                    "max_positions": cfg["portfolio"]["max_positions"],
                    "trim_trigger": trim_trig,
                    "trim_target": trim_tgt,
                    "cash_etf": cash_sym,
                    "cash_etf_alt": alt_cash_sym,
                    "rebalance_cost_bps": reb_bps,
                    "macro_full_subperiod_start": sub_start,
                    "stress_returns": stress_rets,
                },
                "excluded_signals": cfg.get("deep_no_llm_excluded_notes") or [],
            },
            "fridays": fridays,
            "benchmarks": bench_summary,
            "benchmark_series": bench_series,
            "strategies": results_strats,
            "combined": combined_out,
            "recommended_combined": rec_combined,
            "macro": {
                "version": macro_meta["macro_version"],
                "coverage": macro_meta["coverage"],
                "months_evaluated": macro_meta["months_evaluated"],
                "months_with_oas": macro_meta["months_with_oas"],
                "avg_weights_all": macro_meta["avg_weights_all"],
                "avg_weights_full_subperiod": macro_meta["avg_weights_full_subperiod"],
                "monthly_log": macro_meta["monthly_log"],
            },
        }
    finally:
        ds["deep_eval"].close()


def main(
    config_ref: str = "strategy_comparison",
    start: Optional[str] = None,
    end: Optional[str] = None,
    rebuild: bool = False,
    offline: bool = False,
    workers: int = 6,
) -> Tuple[Path, Path, Path]:
    from src.study import compare_report

    cfg = P.load_config(config_ref)
    res = run(cfg, start=start, end=end, rebuild=rebuild, offline=offline, workers=workers)
    out = P.out_dir(cfg)
    json_path = out / "results.json"
    md_path = out / "report.md"
    html_path = out / "report.html"
    json_path.write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
    for lang in ("es", "en"):
        (out / f"guide.{lang}.md").write_text(compare_report.guide_table(res, lang), encoding="utf-8")
    compare_report.write_markdown(res, md_path)
    compare_report.write_html(res, html_path)
    return md_path, html_path, json_path
