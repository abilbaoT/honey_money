"""Empirical historical study of revenue growth persistence, drivers and decay (2009-2026).

CLI entry point: `honey_money study growth-model [--rebuild] [--workers 6] [--offline]`

June snapshots with filing-date filters and explicit GDP vintage limitations:
1. Builds (and caches in `data/cache/study/growth_model_panel.parquet`) a full 2011-2025
   non-financial SEC operating-company panel using the exact 4 blocks of `src/deep/growth_model.py`
   plus FRED US Nominal GDP (`fred_GDP.csv`).
2. Evaluates current baselines strictly out-of-sample (naive `g1`, current `base_rates`,
   current 6-var `kNN`, current mechanical `S-curve`, and uncalibrated `growth_model` prior)
   against calibrated interpretable models (Huber/Quantile IRLS global, size/archetype shrunk
   models, calibrated structural decay model, and ensemble) across Y1, CAGR 2y, CAGR 3y and CAGR 5y.
3. Measures feature predictive power, real survivorship rates, realized A1..A5 decay curves by
   archetype/size, and previews calibrated predictions on the live DEEP companies in SQLite.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import csv
from datetime import date, timedelta
import json
import logging
import math
from pathlib import Path
import sqlite3
import statistics
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import zipfile

import numpy as np
import pandas as pd

from src.deep import growth_model as gm
from src.financials.config import load_config as load_fin_cfg
from src.financials.facts import Fact, _fiscal_year_label
from src.macro.config import load as load_macro_cfg
from src.macro.fetch import cache_dir, fetch_fred, nominal_gdp_context
from src.screening.config.settings import settings
from src.portfolio.config import load as load_portfolio_cfg
from src.study.panel import cache_key, save_parquet

logger = logging.getLogger(__name__)

FINANCIAL_FF48 = frozenset({"Banks", "Insur", "Fin", "RlEst"})

# All candidate numeric predictors extracted from the 4 blocks of `growth_model.py`
NUMERIC_FEATURES: Tuple[str, ...] = (
    # Block 1: Economic peers & relative performance
    "peer_median_g1", "peer_median_g3", "peer_median_g5", "peer_rev_vol",
    "company_vs_peer_g1", "company_vs_peer_g3",
    # Block 2: Clean momentum, stability, M&A & balance-sheet leads
    "g1", "g2", "g3", "g5", "accel_1v3", "rev_vol_5y",
    "positive_years_share_5y", "rev_to_5y_peak",
    "acq_1y_to_rev", "acq_3y_to_rev", "goodwill_jump_3y_to_rev",
    "ma_intensity_1y", "ma_intensity_3y", "estimated_organic_g1",
    "deferred_rev_spread", "receivables_spread", "inventory_spread",
    "g1_vs_gdp", "g3_vs_gdp", "momentum_growth",
    # Block 3: Fundamental reinvestment, profitability & cycle
    "gross_margin", "operating_margin", "fcf_margin",
    "roic", "econ_roic", "roa", "asset_turnover",
    "capex_to_rev", "capex_to_da", "net_capex_to_rev",
    "rnd_to_rev", "rnd_yoy", "organic_op_assets_g1",
    "reinvestment_rate", "fundamental_growth",
    "net_debt_to_ebitda", "dividend_payout_fcf",
    "op_margin_vol_5y", "op_margin_vs_5y_med", "gross_margin_vs_5y_med", "cycle_peak",
    # Block 4: Scale ceiling & maturity
    "log_rev_to_gdp", "rev_to_peer_median", "rev_to_peer_p90",
    "years_history", "scale_drag", "long_run_anchor",
)

# Curated non-collinear core features + interpretable non-linear interactions for calibrated models
MODEL_FEATURES: Tuple[str, ...] = (
    # Clean organic growth & trend (excess over nominal GDP — zero g3/g3_vs_gdp collinearity!)
    "organic_g1_vs_gdp", "g3_vs_gdp", "accel_1v3", "rev_vol_5y",
    "positive_years_share_5y", "rev_to_5y_peak",
    "hi_growth_hinge",
    # Non-linear archetype & scale interactions
    "ix_sw_x_org_g1", "ix_ph_x_org_g1", "ix_scale_x_org_g1",
    # M&A & balance-sheet leading indicators
    "ma_intensity_1y", "ma_intensity_3y",
    "deferred_rev_spread", "receivables_spread", "inventory_spread",
    # Fundamental reinvestment, profitability & cycle
    "gross_margin", "operating_margin", "econ_roic",
    "capex_to_rev", "net_capex_to_rev", "rnd_to_rev",
    "organic_op_assets_g1", "reinvestment_rate", "fundamental_growth",
    "net_debt_to_ebitda", "dividend_payout_fcf",
    "op_margin_vol_5y", "op_margin_vs_5y_med", "cycle_peak",
    # Scale ceiling & dynamic economic peers
    "log_rev_to_gdp", "scale_drag", "years_history",
    "peer_median_g3", "peer_median_g5", "company_vs_peer_g3",
)

# Curated fundamental predictors for Year-5 (FCF - SBC) margin & growth-reinvestment link
MARGIN_FEATURES: Tuple[str, ...] = (
    # Starting & normalized cash/operating margins
    "fcf_sbc_margin", "maintenance_fcf_sbc_margin", "fcf_sbc_margin_5y_med",
    "fcf_sbc_margin_vs_5y_med", "fcf_sbc_margin_vol_5y",
    "gross_margin", "operating_margin", "sbc_to_rev",
    "op_margin_vs_5y_med", "op_margin_vol_5y", "op_leverage_3y", "cycle_peak",
    # Economic peer margin anchors
    "peer_median_fcf_sbc_margin", "peer_median_op_margin", "margin_vs_peer_fcf",
    # Growth <-> reinvestment link (operating leverage vs expansion CapEx absorption)
    "organic_g1_vs_gdp", "ix_gm_x_org_g1", "expansion_capex_gap",
    "capex_to_da", "net_capex_to_rev", "rnd_to_rev",
    "econ_roic", "reinvestment_rate", "ma_intensity_3y",
    "log_rev_to_gdp", "scale_drag", "steady_state_margin_gap",
)

_ZIP_POOL: Dict[str, zipfile.ZipFile] = {}
LAST_OUTCOME_YEAR = 2025
STUDY_VERSION = "3.0.0"


def _cutoff(cohort: int) -> str:
    return f"{cohort + 1}-06-30"


def _matches_horizon(base: str, end: str, years: int, tolerance: int) -> bool:
    """Use the registry's reporting-date tolerance, not the potentially repeated fiscal label."""
    start = date.fromisoformat(base)
    try:
        target = start.replace(year=start.year + years)
    except ValueError:  # 29 February in a non-leap destination year
        target = start.replace(year=start.year + years, day=28)
    return abs((date.fromisoformat(end) - target).days) <= tolerance


def _read_gdp_vintages(source: Path) -> list[tuple[str, str, float, bool]]:
    """Read FRED cache or dated observations; undated revisions are not true vintages."""
    lag = timedelta(days=load_macro_cfg()["fred"]["series"]["us_nominal_gdp"]["release_lag_days"])
    records = []
    with source.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            try:
                start = date.fromisoformat(row["date"])
                value = float(row["value"])
                release = row.get("realtime_start") or row.get("published") or row.get("released")
                available = date.fromisoformat(release) if release else start + lag
            except (KeyError, ValueError, TypeError):
                continue
            if available >= start and math.isfinite(value) and value > 0:
                records.append((available.isoformat(), start.isoformat(), value * 1e9, bool(release)))
    return sorted(records)


def _gdp_as_of(vintages, cutoff: str) -> dict[int, float]:
    quarters = {}
    for available, start, value, _ in vintages:
        if available > cutoff:
            break
        quarters[start] = value
    years = {}
    for start, value in quarters.items():
        years.setdefault(int(start[:4]), []).append(value)
    return {year: statistics.mean(values) for year, values in years.items()}


def _annual_snapshots(facts, concept_tags, first, last):
    """Use the same annual extractor as DEEP, but at *each* June, including for peers.

    Group by the June observation window, not the issuer's FY label. A January or
    February close belongs to the following June, not to June of the next year.
    """
    periods = {}
    first_filed = {}
    for ns in ("us-gaap", "ifrs-full"):
        for tag in concept_tags["revenue"]:
            for row in facts.get(ns, {}).get(tag, {}).get("units", {}).get("USD", []):
                if row.get("form") not in ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"):
                    continue
                try:
                    start, end = date.fromisoformat(row["start"]), date.fromisoformat(row["end"])
                    filed = date.fromisoformat(row["filed"])
                    value = float(row["val"])
                except (KeyError, ValueError, TypeError):
                    continue
                if not 335 <= (end - start).days <= 395 or filed < end:
                    continue
                cohort = filed.year - int(filed.month <= 6)
                first_filed[end] = min(first_filed.get(end, cohort), cohort)
                if first <= cohort <= last and end.year >= cohort:
                    periods.setdefault(cohort, {})[(gm.fiscal_year_of(row["end"]), row["filed"], value)] = (
                        row["start"], row["end"])
    snapshots = {}
    for cohort, candidates in periods.items():
        hist = gm.extract_annual_history_from_usgaap(facts, _cutoff(cohort), concept_tags)
        if not hist:
            continue
        current = hist[max(hist)]
        period = candidates.get((current.fy, current.filed, current.revenue))
        if period and first_filed[date.fromisoformat(period[1])] == cohort:
            snapshots[cohort] = hist, period
    return snapshots


def _worker_extract_company(args):
    zip_path, cik, sic4, ff48, concept_tags, first = args
    z = _ZIP_POOL.get(zip_path)
    if z is None:
        z = zipfile.ZipFile(zip_path)
        _ZIP_POOL[zip_path] = z
    try:
        raw = json.loads(z.read(f"CIK{cik}.json"))
    except (KeyError, ValueError):
        return None
    snapshots = _annual_snapshots(raw.get("facts") or {}, concept_tags, first, LAST_OUTCOME_YEAR)
    if snapshots:
        return cik, sic4, ff48, snapshots


def _cache_panel_path() -> Path:
    d = settings.CACHE_DIR / "study"
    d.mkdir(parents=True, exist_ok=True)
    return d / "growth_model_panel_v2.parquet"


def _out_dir() -> Path:
    d = settings.DATA_DIR / "studies" / "growth_model"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# 1. Fast Vectorized Economic Peer Lookup (exact match to growth_model.py)
# ---------------------------------------------------------------------------

def _build_year_peer_index(peers: List[gm.PeerPoint], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Pre-pack a fiscal year's peer pool into numpy arrays for fast exact distance lookup."""
    pcfg = cfg["economic_classification"]["peers"]
    scales = np.array([
        float(pcfg["feature_scales"][a])
        for a in ("gross_margin", "capex_to_rev", "rnd_to_rev", "asset_turnover", "rev_vol_5y")
    ], dtype=np.float64)
    weights = np.array([
        float(pcfg["feature_weights"][a])
        for a in ("gross_margin", "capex_to_rev", "rnd_to_rev", "asset_turnover", "rev_vol_5y")
    ], dtype=np.float64)

    n = len(peers)
    feat = np.full((n, 5), np.nan, dtype=np.float64)
    revs = np.zeros(n, dtype=np.float64)
    g1s = np.full(n, np.nan, dtype=np.float64)
    g3s = np.full(n, np.nan, dtype=np.float64)
    g5s = np.full(n, np.nan, dtype=np.float64)
    gms = np.full(n, np.nan, dtype=np.float64)
    oms = np.full(n, np.nan, dtype=np.float64)
    fsms = np.full(n, np.nan, dtype=np.float64)
    rvols = np.full(n, np.nan, dtype=np.float64)
    ciks: List[str] = []
    sic4s: List[str] = []
    ff48s: List[str] = []
    archs: List[str] = []

    by_sic: Dict[str, List[int]] = {}
    by_ff: Dict[str, List[int]] = {}
    by_arch: Dict[str, List[int]] = {}
    by_ff_arch: Dict[Tuple[str, str], List[int]] = {}

    for i, p in enumerate(peers):
        ciks.append(p.cik)
        sic4s.append(p.sic4)
        ff48s.append(p.ff48)
        archs.append(p.archetype)
        revs[i] = p.revenue
        if p.gross_margin is not None:
            feat[i, 0] = p.gross_margin
            gms[i] = p.gross_margin
        if p.capex_to_rev is not None:
            feat[i, 1] = p.capex_to_rev
        if p.rnd_to_rev is not None:
            feat[i, 2] = p.rnd_to_rev
        if p.asset_turnover is not None:
            feat[i, 3] = p.asset_turnover
        if p.rev_vol_5y is not None:
            feat[i, 4] = p.rev_vol_5y
            rvols[i] = p.rev_vol_5y
        if p.g1 is not None:
            g1s[i] = p.g1
        if p.g3 is not None:
            g3s[i] = p.g3
        if p.g5 is not None:
            g5s[i] = p.g5
        if p.operating_margin is not None:
            oms[i] = p.operating_margin
        if p.fcf_sbc_margin is not None:
            fsms[i] = p.fcf_sbc_margin
        if p.sic4:
            by_sic.setdefault(p.sic4, []).append(i)
        by_ff.setdefault(p.ff48, []).append(i)
        by_arch.setdefault(p.archetype, []).append(i)
        by_ff_arch.setdefault((p.ff48, p.archetype), []).append(i)

    return {
        "n": n, "peers": peers, "feat": feat, "revs": revs,
        "g1s": g1s, "g3s": g3s, "g5s": g5s, "gms": gms, "oms": oms, "fsms": fsms, "rvols": rvols,
        "ciks": ciks, "sic4s": sic4s, "ff48s": ff48s, "archs": archs,
        "by_sic": {k: np.array(v, dtype=np.int32) for k, v in by_sic.items()},
        "by_ff": {k: np.array(v, dtype=np.int32) for k, v in by_ff.items()},
        "by_arch": {k: np.array(v, dtype=np.int32) for k, v in by_arch.items()},
        "by_ff_arch": {k: np.array(v, dtype=np.int32) for k, v in by_ff_arch.items()},
        "scales": scales, "weights": weights,
    }


def _fast_economic_peers(idx_i: int, pindex: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Vectorized equivalent of `gm.build_economic_peers` for bulk historical panel building."""
    ecfg = cfg["economic_classification"]
    pcfg = ecfg["peers"]
    rcfg = ecfg["sec_sector_reliability"]
    k = int(pcfg["k"])
    lo_g, hi_g = float(pcfg["peer_cagr_bounds"][0]), float(pcfg["peer_cagr_bounds"][1])

    target: gm.PeerPoint = pindex["peers"][idx_i]
    # SIC reliability
    sic_all = pindex["by_sic"].get(target.sic4, np.empty(0, dtype=np.int32))
    sic_others = sic_all[sic_all != idx_i]
    sic_count = int(len(sic_others))
    reasons: List[str] = []
    if not target.sic4 or sic_count < int(rcfg["min_sic4_peers"]):
        reasons.append("few_sic_peers")
    if target.sic4 in set(rcfg["catch_all_sic4"]):
        reasons.append("catch_all_sic4")
    sic_gms = pindex["gms"][sic_others]
    sic_gms = sic_gms[np.isfinite(sic_gms)]
    sic_med_gm = float(np.median(sic_gms)) if len(sic_gms) else None
    if target.gross_margin is not None and sic_med_gm is not None and abs(target.gross_margin - sic_med_gm) > float(rcfg["max_gross_margin_gap"]):
        reasons.append("gm_mismatch")
    reliable = len(reasons) == 0

    sec_revs_sum = float(np.sum(pindex["revs"][sic_all])) if len(sic_all) else target.revenue
    # Also compute legacy baseline S-curve proxy (SIC4 if >=8 else FF48) so we can benchmark B3 directly!
    ff_all = pindex["by_ff"].get(target.ff48, np.empty(0, dtype=np.int32))
    if sic_count >= 8:
        legacy_pool = sic_all
    else:
        legacy_pool = ff_all
    legacy_sec_rev = float(np.sum(pindex["revs"][legacy_pool])) if len(legacy_pool) else target.revenue
    legacy_leader = float(np.max(pindex["revs"][legacy_pool])) if len(legacy_pool) else target.revenue
    lg5 = pindex["g5s"][legacy_pool]
    lg5 = lg5[np.isfinite(lg5)]
    lg3 = pindex["g3s"][legacy_pool]
    lg3 = lg3[np.isfinite(lg3)]
    legacy_sec_g = float(np.clip(np.median(lg5), -0.08, 0.18)) if len(lg5) >= 5 else (
        float(np.clip(np.median(lg3), -0.08, 0.18)) if len(lg3) >= 5 else 0.04
    )

    # Dynamic economic peer pool selection
    fa = pindex["by_ff_arch"].get((target.ff48, target.archetype), np.empty(0, dtype=np.int32))
    fa = fa[fa != idx_i]
    if len(fa) >= int(pcfg["min_archetype_peers"]):
        pool = fa
        mode = f"FF48 {target.ff48} + {target.archetype}"
    else:
        ar = pindex["by_arch"].get(target.archetype, np.empty(0, dtype=np.int32))
        ar = ar[ar != idx_i]
        if len(ar) >= int(pcfg["min_archetype_peers"]):
            pool = ar
            mode = f"archetype {target.archetype}"
        else:
            ff = ff_all[ff_all != idx_i]
            if len(ff) >= int(pcfg["min_ff48_peers"]):
                pool = ff
                mode = f"FF48 {target.ff48}"
            else:
                pool = np.delete(np.arange(pindex["n"], dtype=np.int32), idx_i)
                mode = "universe"

    tvec = pindex["feat"][idx_i]
    pmat = pindex["feat"][pool]
    diff = (pmat - tvec) / pindex["scales"]
    valid = np.isfinite(diff)
    w_mat = np.where(valid, pindex["weights"], 0.0)
    d_num = np.sum(np.where(valid, w_mat * (diff ** 2), 0.0), axis=1)
    w_den = np.sum(w_mat, axis=1)
    dists = np.where(w_den > 0, d_num / np.maximum(w_den, 1e-12), 1.0)
    # Preference for same FF48 when pool spans broader archetype
    ff_arr = [pindex["ff48s"][j] for j in pool]
    same_ff_pen = np.array([0.0 if f == target.ff48 else 0.35 for f in ff_arr], dtype=np.float64)
    dists = dists + same_ff_pen

    top_n = min(k, len(pool))
    if top_n < len(pool):
        part = np.argpartition(dists, top_n - 1)[:top_n]
        sel = pool[part]
    else:
        sel = pool

    def _med_arr(arr: np.ndarray, clamp: bool = False) -> Optional[float]:
        v = arr[sel]
        v = v[np.isfinite(v)]
        if len(v) == 0:
            return None
        m = float(np.median(v))
        return max(lo_g, min(hi_g, m)) if clamp else m

    sel_revs = pindex["revs"][sel]
    med_g1 = _med_arr(pindex["g1s"], clamp=True)
    med_g3 = _med_arr(pindex["g3s"], clamp=True)
    med_g5 = _med_arr(pindex["g5s"], clamp=True)

    return {
        "mode": mode,
        "peer_count": int(len(sel)),
        "peer_median_rev": float(np.median(sel_revs)) if len(sel_revs) else None,
        "peer_p90_rev": float(np.percentile(sel_revs, 90)) if len(sel_revs) else None,
        "peer_leader_rev": float(np.max(sel_revs)) if len(sel_revs) else None,
        "peer_median_gm": _med_arr(pindex["gms"]),
        "peer_median_op_margin": _med_arr(pindex["oms"]),
        "peer_median_fcf_sbc_margin": _med_arr(pindex["fsms"]),
        "peer_median_g1": med_g1,
        "peer_median_g3": med_g3,
        "peer_median_g5": med_g5,
        "peer_rev_vol": _med_arr(pindex["rvols"]),
        "company_vs_peer_g1": (target.g1 - med_g1) if (target.g1 is not None and med_g1 is not None) else None,
        "company_vs_peer_g3": (target.g3 - med_g3) if (target.g3 is not None and med_g3 is not None) else None,
        "sec_sector_reliability": {"reliable": reliable, "reasons": reasons},
        "sec_sector_revenue": sec_revs_sum if reliable else None,
        "sec_sector_share": (target.revenue / sec_revs_sum) if (reliable and sec_revs_sum > 0) else None,
        # Legacy V2 baseline S-curve inputs for apples-to-apples benchmark B3
        "_legacy_sec_rev": legacy_sec_rev,
        "_legacy_leader_rev": legacy_leader,
        "_legacy_sec_g": legacy_sec_g,
    }


def _legacy_s_curve_cagr5(rev0: float, g0: float, sec_rev: float, leader_rev: float, sec_g: float) -> float:
    """Exact mechanical baseline S-curve from legacy `src/deep/growth.py` (for Benchmark B3)."""
    if rev0 <= 0 or sec_rev <= 0:
        return sec_g
    share0 = rev0 / sec_rev
    leader_share = leader_rev / sec_rev
    s_ceil = min(0.55, max(share0 * 1.45, min(0.45, leader_share * 1.15), 0.12))
    excess = max(-0.15, min(0.35, g0 - sec_g))
    s_sim, rev_sim, sec_sim = share0, rev0, sec_rev
    for _ in range(5):
        sat = max(0.0, 1.0 - s_sim / s_ceil)
        g_t = sec_g + (excess * sat if excess >= 0 else excess)
        excess *= 0.72
        rev_sim *= (1.0 + g_t)
        sec_sim *= (1.0 + sec_g)
        s_sim = max(1e-5, min(s_ceil, rev_sim / sec_sim))
    return float((rev_sim / rev0) ** 0.2 - 1.0)


def build_panel(
    *,
    rebuild: bool = False,
    workers: int = 6,
    online: bool = True,
    min_fy: int = 2011,
    max_fy: int = 2024,
    min_revenue_usd: float = 50e6,
) -> pd.DataFrame:
    """Build or load the point-in-time 2011-2024 operating-company panel with realized forward outcomes."""
    cache_p = _cache_panel_path()
    t0 = time.perf_counter()
    sic_path = settings.SEC_DIR / "sic_codes.json"
    if not (settings.FACTS_ZIP_PATH.is_file() and sic_path.is_file()):
        raise FileNotFoundError("Missing companyfacts.zip or sic_codes.json in data/sec_edgar/")

    series = load_macro_cfg()["fred"]["series"]["us_nominal_gdp"]
    source = cache_dir() / f"fred_{series['id']}.csv"
    if online and (not source.exists() or source.read_text(encoding="utf-8").startswith("date,value\n")):
        fetch_fred(series["id"], _cutoff(LAST_OUTCOME_YEAR), online=True)
    vintages = _read_gdp_vintages(source) if source.exists() else []
    if not vintages:
        raise RuntimeError("US Nominal GDP series (FRED GDP) is unavailable; run online once to cache fred_GDP.csv.")

    fin_cfg = load_fin_cfg().concepts
    concept_tags = {
        k: list(spec.tags.get("us-gaap") or ()) + list(spec.tags.get("ifrs-full") or ())
        for k, spec in fin_cfg.items()
    }
    cfg = gm.load_config()
    tolerance = int(load_portfolio_cfg()["track_record"]["match_tolerance_days"])
    key = cache_key({"version": STUDY_VERSION, "range": [min_fy, max_fy, LAST_OUTCOME_YEAR],
                     "minimum": min_revenue_usd, "online": online, "model": cfg,
                     "tags": concept_tags, "gdp": series, "match_tolerance_days": tolerance},
                    settings.FACTS_ZIP_PATH, sic_path, source, Path(gm.__file__), Path(__file__),
                    Path(__file__).parents[1] / "financials" / "facts.py",
                    Path(__file__).parents[1] / "macro" / "fetch.py")
    if cache_p.is_file() and not rebuild:
        cached = pd.read_parquet(cache_p)
        if cached.attrs.get("cache_key") == key:
            logger.info("Loading cached growth study panel from %s", cache_p)
            return cached
    sic_map = json.loads(sic_path.read_text(encoding="utf-8"))
    zip_path = str(settings.FACTS_ZIP_PATH)
    with zipfile.ZipFile(zip_path) as z:
        avail = set(z.namelist())

    tasks = []
    skipped_fin = 0
    for cik, info in sic_map.items():
        if f"CIK{cik}.json" not in avail:
            continue
        sic4 = str(info.get("sic") or "")
        ff48 = gm.ff48_of(sic4)
        if ff48 in FINANCIAL_FF48:
            skipped_fin += 1
            continue
        tasks.append((zip_path, cik, sic4, ff48, concept_tags, min_fy))

    logger.info("Extracting annual SEC histories for %d non-financial companies (excluded %d financials)...", len(tasks), skipped_fin)
    companies = {}
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_worker_extract_company, tasks, chunksize=150):
            if res is not None:
                cik, sic4, ff48, hist = res
                companies[cik] = (sic4, ff48, hist)

    logger.info("Extracted %d operating companies in %.1fs; assembling point-in-time panel %d..%d...",
                len(companies), time.perf_counter() - t0, min_fy, max_fy)

    rows: List[Dict[str, Any]] = []
    gdp = {year: _gdp_as_of(vintages, _cutoff(year)) for year in range(min_fy, LAST_OUTCOME_YEAR + 1)}

    for cohort in range(min_fy, max_fy + 1):
        pit_cutoff = _cutoff(cohort)
        gdp_ctx = nominal_gdp_context(cohort, pit_cutoff, gdp_by_year=gdp[cohort])

        # Build point-in-time peer universe for this exact year `fy`
        yr_peers: List[gm.PeerPoint] = []
        yr_entries = []
        for cik, (sic4, ff48, snapshots) in companies.items():
            if cohort not in snapshots:
                continue
            pit_hist, period = snapshots[cohort]
            fy = max(pit_hist)
            rec = pit_hist[fy]
            prev = pit_hist.get(fy - 1)
            if rec is None or prev is None or rec.revenue < min_revenue_usd or prev.revenue <= 0:
                continue
            g1_raw = rec.revenue / prev.revenue - 1.0
            if not (-0.60 <= g1_raw <= 3.0):
                continue
            pt = gm.make_peer_point(cik, sic4, pit_hist, fy, cfg=cfg)
            if pt is None:
                continue
            yr_peers.append(pt)
            yr_entries.append((cik, sic4, ff48, fy, period, pit_hist, snapshots))

        if len(yr_peers) < 50:
            continue
        pindex = _build_year_peer_index(yr_peers, cfg)

        for idx_i, (cik, sic4, ff48, fy, period, pit_hist, snapshots) in enumerate(yr_entries):
            rec = pit_hist[fy]
            fp = gm._economic_footprint(pit_hist, fy)
            eco = gm.classify_economic_archetype(fp, ff48=ff48, sic4=sic4, cfg=cfg)
            peers = _fast_economic_peers(idx_i, pindex, cfg)
            mom = gm.compute_momentum_features(pit_hist, fy, gdp_ctx=gdp_ctx, quarterly=None, cfg=cfg)
            rei = gm.compute_reinvestment_features(pit_hist, fy, archetype=eco["archetype"], cfg=cfg)
            sc = gm.compute_scale_features(rec.revenue, gdp_ctx=gdp_ctx, peers=peers, years_history=len(pit_hist), cfg=cfg)
            tr = gm.project_growth_trajectory(eco["archetype"], mom, rei, sc, peers=peers, horizon=5, cfg=cfg)

            ev = {
                "cik": cik, "fy": fy, "sic4": sic4, "ff48": ff48,
                "economic_model": eco, "peers": peers, "momentum": mom,
                "reinvestment": rei, "scale": sc, "trajectory": tr,
            }
            vec = gm.extract_feature_vector(ev)
            days = (date.fromisoformat(period[1]) - date.fromisoformat(period[0])).days + 1
            fiscal_year = _fiscal_year_label(Fact(end=period[1], val=rec.revenue))
            vec.update(fy=cohort, fiscal_year=fiscal_year, cutoff=pit_cutoff, period_start=period[0],
                       period_end=period[1], filed=rec.filed, period_days=days,
                       gdp_g1_pit=gdp_ctx["gdp_g1"], gdp_g5_pit=gdp_ctx["gdp_g5"])
            vec["revenue_usd"] = rec.revenue
            vec["legacy_scurve_cagr5"] = _legacy_s_curve_cagr5(
                rec.revenue, mom["g1"] or 0.0,
                peers["_legacy_sec_rev"], peers["_legacy_leader_rev"], peers["_legacy_sec_g"],
            )

            # Realized forward outcomes & survivorship flags
            full_hist = {fy: rec}
            for h in range(1, 6):
                target = cohort + h
                if target in snapshots:
                    hist, (_, end) = snapshots[target]
                    future = hist[max(hist)]
                    if _matches_horizon(period[1], end, h, tolerance):
                        full_hist[fy + h] = future
                        vec[f"outcome_end_{h}"] = end
                        vec[f"outcome_filed_{h}"] = future.filed
                if h != 4:
                    vec[f"gdp_fwd_cagr_{h}"] = nominal_gdp_return(gdp.get(target, {}), cohort, h)
                    vec[f"stopped_{h}y"] = int(max(snapshots) < target) if target <= LAST_OUTCOME_YEAR else np.nan
            r0 = rec.revenue
            for step in (1, 2, 3, 4, 5):
                r_fut = full_hist.get(fy + step)
                r_prev = full_hist.get(fy + step - 1)
                if r_fut and r_prev and r_fut.revenue > 0 and r_prev.revenue > 0:
                    vec[f"actual_step_{step}"] = max(-0.65, min(2.0, r_fut.revenue / r_prev.revenue - 1.0))
                else:
                    vec[f"actual_step_{step}"] = np.nan

            r1, r2, r3, r4, r5 = (
                full_hist.get(fy + 1), full_hist.get(fy + 2), full_hist.get(fy + 3),
                full_hist.get(fy + 4), full_hist.get(fy + 5),
            )
            vec["actual_y1"] = max(-0.50, min(1.50, r1.revenue / r0 - 1.0)) if (r1 and r1.revenue > 0) else np.nan
            vec["actual_cagr2"] = max(-0.45, min(1.20, (r2.revenue / r0) ** 0.5 - 1.0)) if (r2 and r2.revenue > 0) else np.nan
            vec["actual_cagr3"] = max(-0.45, min(1.00, (r3.revenue / r0) ** (1.0 / 3.0) - 1.0)) if (r3 and r3.revenue > 0) else np.nan
            vec["actual_cagr5"] = max(-0.40, min(0.80, (r5.revenue / r0) ** 0.2 - 1.0)) if (r5 and r5.revenue > 0) else np.nan

            def _clip_m(rec_f: Optional[gm.AnnualRecord]) -> float:
                if rec_f is None or rec_f.fcf_sbc_margin is None:
                    return float("nan")
                return max(-0.50, min(0.65, float(rec_f.fcf_sbc_margin)))

            vec["actual_m1"] = _clip_m(r1)
            vec["actual_m3"] = _clip_m(r3)
            vec["actual_m5"] = _clip_m(r5)
            m345 = [m for m in (_clip_m(r3), _clip_m(r4), _clip_m(r5)) if math.isfinite(m)]
            vec["actual_m_avg35"] = (sum(m345) / len(m345)) if len(m345) >= 2 and cohort + 5 <= LAST_OUTCOME_YEAR else np.nan
            rows.append(vec)

    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError("No eligible growth cohorts; previous panel preserved.")
    df.attrs.update(cache_key=key, study_version=STUDY_VERSION, model_version=cfg.get("version"),
                    match_tolerance_days=tolerance,
                    gdp_vintage="dated" if all(v[3] for v in vintages) else "latest_revision_reconstruction",
                    gdp_release_lag_days=series["release_lag_days"], outcome_cutoff=_cutoff(LAST_OUTCOME_YEAR))
    save_parquet(df, cache_p)
    logger.info("Built and cached growth study panel: %d observations across %d companies in %.1fs",
                len(df), df["cik"].nunique(), time.perf_counter() - t0)
    return df


# ---------------------------------------------------------------------------
# 2. Pure-Numpy Interpretable Models (Huber/Quantile IRLS + Baselines)
# ---------------------------------------------------------------------------

def _metrics(y_true: np.ndarray, y_pred: np.ndarray, p25: Optional[np.ndarray] = None, p75: Optional[np.ndarray] = None) -> Dict[str, Any]:
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    yt, yp = y_true[mask], y_pred[mask]
    if len(yt) == 0:
        return {"n": 0, "mae": None, "medae": None, "rmse": None, "bias": None, "r2": None, "cov_iqr": None}
    err = yp - yt
    ae = np.abs(err)
    ss_res = float(np.sum(err ** 2))
    ss_tot = float(np.sum((yt - np.mean(yt)) ** 2))
    r2 = (1.0 - ss_res / ss_tot) if ss_tot > 1e-12 else 0.0
    cov = None
    if p25 is not None and p75 is not None:
        m2 = mask & np.isfinite(p25) & np.isfinite(p75)
        if np.any(m2):
            cov = float(np.mean((y_true[m2] >= p25[m2]) & (y_true[m2] <= p75[m2])))
    return {
        "n": int(len(yt)),
        "mae": round(float(np.mean(ae)), 5),
        "medae": round(float(np.median(ae)), 5),
        "rmse": round(float(np.sqrt(np.mean(err ** 2))), 5),
        "bias": round(float(np.mean(err)), 5),
        "r2": round(float(r2), 4),
        "cov_iqr": round(cov, 4) if cov is not None else None,
    }


def _prep_design_matrix(
    train_df: pd.DataFrame,
    test_df: pd.DataFrame,
    features: Sequence[str],
    include_archetype_dummies: bool = True,
) -> Tuple[np.ndarray, np.ndarray, List[str], Dict[str, Any]]:
    """Standardize numeric features strictly using train medians/IQRs (winsorized ±4σ, zero leak)."""
    cols = list(features)
    n_tr, n_te = len(train_df), len(test_df)
    X_tr = np.zeros((n_tr, len(cols)), dtype=np.float64)
    X_te = np.zeros((n_te, len(cols)), dtype=np.float64)
    stats_out: Dict[str, Tuple[float, float]] = {}

    for j, col in enumerate(cols):
        v_tr = pd.to_numeric(train_df[col], errors="coerce").to_numpy(dtype=np.float64)
        v_te = pd.to_numeric(test_df[col], errors="coerce").to_numpy(dtype=np.float64)
        fin = v_tr[np.isfinite(v_tr)]
        med = float(np.median(fin)) if len(fin) else 0.0
        std = float(np.std(fin)) if len(fin) > 1 else 1.0
        if std < 1e-6:
            std = 1.0
        stats_out[col] = (med, std)
        z_tr = np.clip((np.where(np.isfinite(v_tr), v_tr, med) - med) / std, -4.0, 4.0)
        z_te = np.clip((np.where(np.isfinite(v_te), v_te, med) - med) / std, -4.0, 4.0)
        X_tr[:, j] = z_tr
        X_te[:, j] = z_te

    names = list(cols)
    if include_archetype_dummies:
        archs = sorted(a for a in train_df["archetype"].dropna().unique() if a != "GENERAL_MIXED")
        d_tr = np.zeros((n_tr, len(archs)), dtype=np.float64)
        d_te = np.zeros((n_te, len(archs)), dtype=np.float64)
        for j, a in enumerate(archs):
            d_tr[:, j] = (train_df["archetype"].to_numpy() == a).astype(np.float64)
            d_te[:, j] = (test_df["archetype"].to_numpy() == a).astype(np.float64)
            names.append(f"arch:{a}")
        X_tr = np.hstack([X_tr, d_tr])
        X_te = np.hstack([X_te, d_te])

    return X_tr, X_te, names, {"num_stats": stats_out, "names": names}


def fit_quantile_irls(
    X: np.ndarray,
    y: np.ndarray,
    tau: float = 0.50,
    l2: float = 50.0,
    n_iter: int = 25,
    eps: float = 0.005,
    prior_coef: Optional[np.ndarray] = None,
    prior_l2: float = 0.0,
) -> Tuple[float, np.ndarray]:
    """Pure-numpy L2-regularized Quantile Regression via Iteratively Reweighted Least Squares.

    When `tau=0.50`, minimizes smoothed MAE (L1 loss + ridge), robust to hyper-growth right tails.
    Optional `prior_coef` + `prior_l2` enables Empirical-Bayes shrinkage toward a global model
    for size/archetype sub-models.
    """
    n, p = X.shape
    Xa = np.hstack([np.ones((n, 1), dtype=np.float64), X])
    reg = np.zeros((p + 1, p + 1), dtype=np.float64)
    reg[1:, 1:] = np.eye(p, dtype=np.float64) * (l2 + prior_l2)
    rhs_prior = np.zeros(p + 1, dtype=np.float64)
    if prior_coef is not None and prior_l2 > 0:
        rhs_prior[1:] = prior_l2 * prior_coef

    # Initialize with ridge OLS
    beta = np.linalg.solve(Xa.T @ Xa + reg, Xa.T @ y + rhs_prior)
    for _ in range(n_iter):
        r = y - Xa @ beta
        # Asymmetric pinball IRLS weights
        abs_r = np.maximum(np.abs(r), eps)
        w = np.where(r >= 0.0, tau, 1.0 - tau) / abs_r
        Xw = Xa * w[:, None]
        A = Xw.T @ Xa + reg
        b = Xw.T @ y + rhs_prior
        new_beta = np.linalg.solve(A, b)
        if float(np.max(np.abs(new_beta - beta))) < 1e-5:
            beta = new_beta
            break
        beta = new_beta
    return float(beta[0]), beta[1:]


def _predict_linear(X: np.ndarray, intercept: float, coef: np.ndarray) -> np.ndarray:
    return intercept + X @ coef


def _benchmark_base_rates(train_df: pd.DataFrame, test_df: pd.DataFrame, target_col: str) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Benchmark B1: current `src/deep/base_rates.py` (growth x revenue size buckets)."""
    g_edges = [-1e9, -0.10, 0.0, 0.05, 0.12, 0.25, 0.50, 1.00, 1e9]
    s_edges = [0.0, 1e9, 10e9, 100e9, 1e15]
    tr_g = np.digitize(train_df["g1"].to_numpy(), g_edges) - 1
    tr_s = np.digitize(train_df["revenue_usd"].to_numpy(), s_edges) - 1
    te_g = np.digitize(test_df["g1"].to_numpy(), g_edges) - 1
    te_s = np.digitize(test_df["revenue_usd"].to_numpy(), s_edges) - 1
    y_tr = train_df[target_col].to_numpy()

    by_gs: Dict[Tuple[int, int], Tuple[float, float, float]] = {}
    by_g: Dict[int, Tuple[float, float, float]] = {}
    glob = (float(np.percentile(y_tr, 25)), float(np.median(y_tr)), float(np.percentile(y_tr, 75)))
    for gb in np.unique(tr_g):
        ys = y_tr[tr_g == gb]
        if len(ys) >= 15:
            by_g[int(gb)] = (float(np.percentile(ys, 25)), float(np.median(ys)), float(np.percentile(ys, 75)))
        for sb in np.unique(tr_s):
            ys2 = y_tr[(tr_g == gb) & (tr_s == sb)]
            if len(ys2) >= 30:
                by_gs[(int(gb), int(sb))] = (float(np.percentile(ys2, 25)), float(np.median(ys2)), float(np.percentile(ys2, 75)))

    p25 = np.empty(len(test_df), dtype=np.float64)
    p50 = np.empty(len(test_df), dtype=np.float64)
    p75 = np.empty(len(test_df), dtype=np.float64)
    for i in range(len(test_df)):
        q25, q50, q75 = by_gs.get((int(te_g[i]), int(te_s[i])), by_g.get(int(te_g[i]), glob))
        p25[i], p50[i], p75[i] = q25, q50, q75
    return p25, p50, p75


def _benchmark_legacy_knn(train_df: pd.DataFrame, test_df: pd.DataFrame, target_col: str, k: int = 60) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Benchmark B2: exact 6-variable distance kNN from current `src/deep/growth.py`."""
    def _mat(df: pd.DataFrame) -> np.ndarray:
        g1 = df["g1"].fillna(0.0).to_numpy(dtype=np.float64)
        g3 = df["g3"].fillna(df["g1"]).fillna(0.0).to_numpy(dtype=np.float64)
        acc = g1 - g3
        om = df["operating_margin"].fillna(0.10).to_numpy(dtype=np.float64)
        lr = df["log10_revenue"].fillna(9.0).to_numpy(dtype=np.float64)
        return np.column_stack([lr, g1, g3, acc, om])

    tr_m = _mat(train_df)
    te_m = _mat(test_df)
    tr_ff = train_df["ff48"].to_numpy()
    te_ff = test_df["ff48"].to_numpy()
    y_tr = train_df[target_col].to_numpy(dtype=np.float64)
    scales = np.array([0.85, 0.12, 0.10, 0.10, 0.12], dtype=np.float64)
    weights = np.array([1.4, 1.5, 1.6, 0.8, 0.7], dtype=np.float64)

    # Pre-index by FF48 for speed
    ff_idx: Dict[str, np.ndarray] = {}
    for ff in np.unique(tr_ff):
        ff_idx[str(ff)] = np.where(tr_ff == ff)[0]

    p25 = np.empty(len(test_df), dtype=np.float64)
    p50 = np.empty(len(test_df), dtype=np.float64)
    p75 = np.empty(len(test_df), dtype=np.float64)

    for i in range(len(test_df)):
        ff = str(te_ff[i])
        idx = ff_idx.get(ff)
        if idx is not None and len(idx) >= 25:
            sub_m = tr_m[idx]
            sub_y = y_tr[idx]
            sec_pen = 0.0
        else:
            sub_m = tr_m
            sub_y = y_tr
            sec_pen = np.where(tr_ff != ff, 2.0, 0.0)
        d = np.sum((((sub_m - te_m[i]) / scales) ** 2) * weights, axis=1) + sec_pen
        tk = min(k, len(sub_y))
        top_i = np.argpartition(d, tk - 1)[:tk]
        vals = sub_y[top_i]
        p25[i] = float(np.percentile(vals, 25))
        p50[i] = float(np.median(vals))
        p75[i] = float(np.percentile(vals, 75))
    return p25, p50, p75


def _size_bucket(df: pd.DataFrame) -> pd.Series:
    """Inflation-invariant size buckets relative to US Nominal GDP (~<1.5B, 1.5-15B, >15B in 2025 USD)."""
    if "rev_to_gdp" in df.columns:
        rtg = df["rev_to_gdp"]
    else:
        rtg = np.power(10.0, pd.to_numeric(df["log_rev_to_gdp"], errors="coerce"))
    return pd.cut(
        pd.Series(rtg, index=df.index).fillna(0.0001),
        bins=[-1.0, 0.00005, 0.0005, 10.0],
        labels=["Small", "Mid", "Large"],
    ).astype(str)


def _calibrate_structural_decay(
    train_df: pd.DataFrame,
    test_df: pd.DataFrame,
    target_col: str,
    horizon: int,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, Dict[str, Any]]:
    """Model M3: Empirically calibrate the structural decay model (momentum + reinvestment + peer + half-life).

    Fits interpretable structural parameters on train via coordinate grid / closed-form L1 search:
    - Size-specific weights `(w_mom, w_rei, w_peer, intercept_adj)` for Small / Mid / Large
    - Archetype-specific persistence multiplier `decay_k` in `y_hat = anchor + decay_k * (g_init - anchor)`
      converted back into effective `half_life_years`!
    - Calibrated uncertainty band width by volatility & size.
    """
    tr_sz = _size_bucket(train_df).to_numpy()
    te_sz = _size_bucket(test_df).to_numpy()
    y_tr = train_df[target_col].to_numpy(dtype=np.float64)

    def _comp_cols(df: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        anc_s = df["long_run_anchor"].fillna(0.045)
        mom_s = df["estimated_organic_g1"].fillna(df["g1"]).fillna(anc_s)
        g3_s = df["g3"].fillna(mom_s)
        mom_clean = (0.55 * mom_s + 0.45 * g3_s).to_numpy(dtype=np.float64)
        rei = df["fundamental_growth"].fillna(anc_s).to_numpy(dtype=np.float64)
        peer = df["peer_median_g3"].fillna(anc_s).to_numpy(dtype=np.float64)
        return anc_s.to_numpy(dtype=np.float64), mom_clean, rei, peer

    anc_tr, mom_tr, rei_tr, peer_tr = _comp_cols(train_df)
    anc_te, mom_te, rei_te, peer_te = _comp_cols(test_df)

    # Fit excess-over-anchor linear blend per size bucket + cycle/MA/scale drag terms (all interpretable!)
    def _struct_X(df: pd.DataFrame, anc, mom, rei, peer) -> np.ndarray:
        return np.column_stack([
            mom - anc,
            rei - anc,
            peer - anc,
            df["ma_intensity_3y"].fillna(0.0).to_numpy(dtype=np.float64),
            df["cycle_peak"].fillna(0.0).to_numpy(dtype=np.float64),
            df["scale_drag"].fillna(0.5).to_numpy(dtype=np.float64),
            df["op_margin_vs_5y_med"].fillna(0.0).to_numpy(dtype=np.float64),
        ])

    Xs_tr = _struct_X(train_df, anc_tr, mom_tr, rei_tr, peer_tr)
    Xs_te = _struct_X(test_df, anc_te, mom_te, rei_te, peer_te)
    ye_tr = y_tr - anc_tr

    # Global structural fit first (prior for shrinkage)
    b0_g, coef_g = fit_quantile_irls(Xs_tr, ye_tr, tau=0.50, l2=15.0)
    b0_25, coef_25 = fit_quantile_irls(Xs_tr, ye_tr, tau=0.25, l2=15.0)
    b0_75, coef_75 = fit_quantile_irls(Xs_tr, ye_tr, tau=0.75, l2=15.0)

    params_by_size: Dict[str, Any] = {}
    pred50 = np.empty(len(test_df), dtype=np.float64)
    pred25 = np.empty(len(test_df), dtype=np.float64)
    pred75 = np.empty(len(test_df), dtype=np.float64)

    for sz in ("Small", "Mid", "Large"):
        m_tr = tr_sz == sz
        m_te = te_sz == sz
        if int(np.sum(m_tr)) >= 120:
            b50, c50 = fit_quantile_irls(Xs_tr[m_tr], ye_tr[m_tr], tau=0.50, l2=5.0, prior_coef=coef_g, prior_l2=25.0)
            b25, c25 = fit_quantile_irls(Xs_tr[m_tr], ye_tr[m_tr], tau=0.25, l2=5.0, prior_coef=coef_25, prior_l2=25.0)
            b75, c75 = fit_quantile_irls(Xs_tr[m_tr], ye_tr[m_tr], tau=0.75, l2=5.0, prior_coef=coef_75, prior_l2=25.0)
        else:
            b50, c50, b25, c25, b75, c75 = b0_g, coef_g, b0_25, coef_25, b0_75, coef_75

        params_by_size[sz] = {
            "n_train": int(np.sum(m_tr)),
            "intercept_over_anchor": round(b50, 4),
            "w_momentum_excess": round(float(c50[0]), 4),
            "w_reinvestment_excess": round(float(c50[1]), 4),
            "w_peer_excess": round(float(c50[2]), 4),
            "c_ma_3y": round(float(c50[3]), 4),
            "c_cycle_peak": round(float(c50[4]), 4),
            "c_scale_drag": round(float(c50[5]), 4),
            "c_op_margin_vs_5y": round(float(c50[6]), 4),
        }
        if np.any(m_te):
            pred50[m_te] = anc_te[m_te] + _predict_linear(Xs_te[m_te], b50, c50)
            pred25[m_te] = anc_te[m_te] + _predict_linear(Xs_te[m_te], b25, c25)
            pred75[m_te] = anc_te[m_te] + _predict_linear(Xs_te[m_te], b75, c75)

    # Ensure monotonic quantiles
    pred25 = np.minimum(pred25, pred50)
    pred75 = np.maximum(pred75, pred50)
    return pred25, pred50, pred75, {"horizon": horizon, "by_size": params_by_size}


def nominal_gdp_return(years: dict[int, float], year: int, horizon: int) -> float:
    base, final = years.get(year), years.get(year + horizon)
    return (final / base) ** (1.0 / horizon) - 1.0 if base and final else np.nan


def _enrich_features_and_gdp(df: pd.DataFrame, gdp_map: Optional[Dict[int, float]] = None) -> pd.DataFrame:
    """Add non-collinear GDP-excess features, interpretable interactions, and PIT / forward GDP anchors."""
    out = df.copy()
    gmap = gdp_map or {}

    fys = out["fy"].astype(int).to_numpy()
    def trailing(h):
        key = f"gdp_g{h}_pit"
        if key in out:
            return out[key].fillna(0.045).to_numpy(dtype=float)
        return np.nan_to_num([nominal_gdp_return(gmap, y - h, h) for y in fys], nan=0.045)

    gdp_g1_pit, gdp_g5_pit = trailing(1), trailing(5)
    # Point-in-time expected nominal GDP anchor (strictly backward-looking, damped toward 4.5% long-run US nominal GDP)
    out["gdp_anchor_pit"] = np.clip(0.45 * gdp_g5_pit + 0.55 * 0.045, 0.035, 0.055)
    for h in (1, 2, 3, 5):
        if f"gdp_fwd_cagr_{h}" not in out:
            out[f"gdp_fwd_cagr_{h}"] = [nominal_gdp_return(gmap, y, h) for y in fys]

    org_g1 = pd.to_numeric(out["estimated_organic_g1"], errors="coerce").fillna(
        pd.to_numeric(out["g1"], errors="coerce")
    ).to_numpy(dtype=np.float64)
    org_vs_gdp = org_g1 - gdp_g1_pit
    out["organic_g1_vs_gdp"] = org_vs_gdp
    out["hi_growth_hinge"] = np.where(np.isfinite(org_g1), np.maximum(0.0, org_g1 - 0.25), 0.0)

    arch = out["archetype"].astype(str).to_numpy()
    sc_drag = pd.to_numeric(out["scale_drag"], errors="coerce").fillna(0.5).to_numpy(dtype=np.float64)
    out["ix_sw_x_org_g1"] = np.where(arch == "SOFTWARE_DIGITAL", np.where(np.isfinite(org_vs_gdp), org_vs_gdp, 0.0), 0.0)
    out["ix_ph_x_org_g1"] = np.where(arch == "IP_PHARMA_RND", np.where(np.isfinite(org_vs_gdp), org_vs_gdp, 0.0), 0.0)
    out["ix_scale_x_org_g1"] = np.where(np.isfinite(org_vs_gdp), org_vs_gdp, 0.0) * sc_drag

    # Margin & growth-reinvestment interaction features
    gm_v = pd.to_numeric(out["gross_margin"], errors="coerce").to_numpy(dtype=np.float64) if "gross_margin" in out.columns else np.full(len(out), np.nan)
    fs_v = pd.to_numeric(out["fcf_sbc_margin"], errors="coerce").to_numpy(dtype=np.float64) if "fcf_sbc_margin" in out.columns else np.full(len(out), np.nan)
    maint_v = pd.to_numeric(out["maintenance_fcf_sbc_margin"], errors="coerce").to_numpy(dtype=np.float64) if "maintenance_fcf_sbc_margin" in out.columns else np.full(len(out), np.nan)
    peer_fs = pd.to_numeric(out["peer_median_fcf_sbc_margin"], errors="coerce").to_numpy(dtype=np.float64) if "peer_median_fcf_sbc_margin" in out.columns else np.full(len(out), np.nan)
    nopat_m = pd.to_numeric(out["nopat_margin"], errors="coerce").to_numpy(dtype=np.float64) if "nopat_margin" in out.columns else np.full(len(out), np.nan)
    roic_v = pd.to_numeric(out["econ_roic"], errors="coerce").to_numpy(dtype=np.float64) if "econ_roic" in out.columns else np.full(len(out), np.nan)
    sbc_v = pd.to_numeric(out["sbc_to_rev"], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64) if "sbc_to_rev" in out.columns else np.zeros(len(out))

    out["ix_gm_x_org_g1"] = np.where(np.isfinite(gm_v) & np.isfinite(org_vs_gdp), gm_v * org_vs_gdp, 0.0)
    out["expansion_capex_gap"] = np.where(np.isfinite(maint_v) & np.isfinite(fs_v), np.clip(maint_v - fs_v, -0.30, 0.40), 0.0)
    out["margin_vs_peer_fcf"] = np.where(np.isfinite(fs_v) & np.isfinite(peer_fs), np.clip(fs_v - peer_fs, -0.60, 0.60), np.nan)
    # Theoretical steady-state terminal (FCF - SBC) margin when growth slows to 3.5%:
    # GAAP operating_income (and NOPAT) ALREADY deducts SBC, so never subtract SBC twice!
    eff_roic = np.clip(np.where(np.isfinite(roic_v), roic_v, 0.15), 0.08, 0.60)
    steady_m = np.where(np.isfinite(nopat_m), nopat_m * (1.0 - 0.035 / eff_roic), np.nan)
    out["steady_state_margin"] = np.clip(steady_m, -0.35, 0.55)
    out["steady_state_margin_gap"] = np.where(np.isfinite(steady_m) & np.isfinite(fs_v), np.clip(steady_m - fs_v, -0.50, 0.50), np.nan)
    return out


solve_coherent_path = gm.solve_coherent_path


def _temporal_split(df: pd.DataFrame, train_max_fy: int, horizon: int):
    """Purge labels not yet public at the first test June, including all margin years."""
    train = df[(df["fy"] <= train_max_fy) & (df["fy"] + horizon <= train_max_fy + 1)]
    test = df[df["fy"] > train_max_fy]
    return train.reset_index(drop=True), test.reset_index(drop=True)


def _validation_groups(test, actual, predictions):
    """One breakdown per dimension; errors are forecast minus realization."""
    dimensions = {"sector": test["ff48"], "size": _size_bucket(test), "archetype": test["archetype"]}
    if "period_end" in test:
        dimensions["close"] = np.where(test["period_end"].str[5:7].isin(["01", "02"]), "Jan-Feb", "Mar-Dec")
        dimensions["period"] = test["period_days"].map({364: "52w", 371: "53w"}).fillna("other")
    result = {}
    for name, labels in dimensions.items():
        groups = {}
        for label, indices in test.groupby(labels, dropna=False).indices.items():
            groups[str(label)] = {model: _metrics(actual[indices], pred[indices])
                                  for model, pred in predictions.items()}
        result[name] = groups
    return result


def _evaluate_horizon(df: pd.DataFrame, target_col: str, horizon: int, train_max_fy: int) -> Dict[str, Any]:
    """Run strict temporal OOS evaluation for one horizon (`y1`, `cagr2`, `cagr3`, `cagr5`).

    Trains models on realized EXCESS growth over realized nominal GDP (`y - gdp_fwd_cagr`),
    then adds back strictly point-in-time `gdp_anchor_pit` at test time (zero look-ahead) so
    inflation waves like 2021-2022 do not distort structural coefficients.
    """
    sub = df.dropna(subset=[target_col, f"gdp_fwd_cagr_{horizon}"])
    train_df, test_df = _temporal_split(sub, train_max_fy, horizon)
    y_tr = train_df[target_col].to_numpy(dtype=np.float64)
    y_te = test_df[target_col].to_numpy(dtype=np.float64)

    gdp_fwd_col = f"gdp_fwd_cagr_{horizon}"
    gdp_tr_fwd = train_df[gdp_fwd_col].to_numpy(dtype=np.float64) if gdp_fwd_col in train_df.columns else np.full(len(train_df), 0.045)
    gdp_te_fwd = test_df[gdp_fwd_col].to_numpy(dtype=np.float64) if gdp_fwd_col in test_df.columns else np.full(len(test_df), 0.045)
    gdp_te_pit = test_df["gdp_anchor_pit"].to_numpy(dtype=np.float64) if "gdp_anchor_pit" in test_df.columns else np.full(len(test_df), 0.045)

    # Excess-over-GDP target on train (strictly closed historical years!)
    y_tr_ex = y_tr - gdp_tr_fwd
    y_te_ex = y_te - gdp_te_fwd

    # --- Baselines ---
    b0_pred = test_df["g1"].fillna(0.045).to_numpy(dtype=np.float64)
    b1_25, b1_50, b1_75 = _benchmark_base_rates(train_df, test_df, target_col)
    b2_25, b2_50, b2_75 = _benchmark_legacy_knn(train_df, test_df, target_col)

    prior_col = {"actual_y1": "prior_y1", "actual_cagr2": "prior_y2", "actual_cagr3": "prior_cagr_3y", "actual_cagr5": "prior_cagr_5y"}[target_col]
    b4_pred = test_df[prior_col].fillna(0.045).to_numpy(dtype=np.float64)

    scores: Dict[str, Any] = {
        "B0_naive_g1": _metrics(y_te, b0_pred),
        "B1_current_base_rates": _metrics(y_te, b1_50, b1_25, b1_75),
        "B2_current_knn_6var": _metrics(y_te, b2_50, b2_25, b2_75),
        "B4_growth_model_precal": _metrics(y_te, b4_pred),
    }
    if target_col == "actual_cagr5":
        b3_pred = test_df["legacy_scurve_cagr5"].fillna(0.045).to_numpy(dtype=np.float64)
        scores["B3_current_scurve_mech"] = _metrics(y_te, b3_pred)

    # --- Model M1: Global Quantile IRLS in Excess-over-GDP (non-collinear + interactions) ---
    X_tr, X_te, feat_names, scaler = _prep_design_matrix(train_df, test_df, MODEL_FEATURES, include_archetype_dummies=True)
    b50_m1, c50_m1 = fit_quantile_irls(X_tr, y_tr_ex, tau=0.50, l2=80.0)
    b25_m1, c25_m1 = fit_quantile_irls(X_tr, y_tr_ex, tau=0.25, l2=80.0)
    b75_m1, c75_m1 = fit_quantile_irls(X_tr, y_tr_ex, tau=0.75, l2=80.0)
    m1_ex_50 = _predict_linear(X_te, b50_m1, c50_m1)
    m1_50 = m1_ex_50 + gdp_te_pit
    m1_25 = np.minimum(_predict_linear(X_te, b25_m1, c25_m1) + gdp_te_pit, m1_50)
    m1_75 = np.maximum(_predict_linear(X_te, b75_m1, c75_m1) + gdp_te_pit, m1_50)
    scores["M1_quantile_global"] = _metrics(y_te, m1_50, m1_25, m1_75)
    scores["M1_excess_vs_real_gdp"] = _metrics(y_te_ex, m1_ex_50)

    # --- Model M2: Size-Shrunk Quantile IRLS in Excess-over-GDP ---
    tr_sz = _size_bucket(train_df).to_numpy()
    te_sz = _size_bucket(test_df).to_numpy()
    m2_ex_50 = np.empty_like(m1_ex_50)
    m2_50 = np.empty_like(m1_50)
    m2_25 = np.empty_like(m1_25)
    m2_75 = np.empty_like(m1_75)
    for sz in ("Small", "Mid", "Large"):
        mt = tr_sz == sz
        me = te_sz == sz
        if int(np.sum(mt)) >= 200:
            b50_s, c50_s = fit_quantile_irls(X_tr[mt], y_tr_ex[mt], tau=0.50, l2=20.0, prior_coef=c50_m1, prior_l2=120.0)
            b25_s, c25_s = fit_quantile_irls(X_tr[mt], y_tr_ex[mt], tau=0.25, l2=20.0, prior_coef=c25_m1, prior_l2=120.0)
            b75_s, c75_s = fit_quantile_irls(X_tr[mt], y_tr_ex[mt], tau=0.75, l2=20.0, prior_coef=c75_m1, prior_l2=120.0)
        else:
            b50_s, c50_s, b25_s, c25_s, b75_s, c75_s = b50_m1, c50_m1, b25_m1, c25_m1, b75_m1, c75_m1
        if np.any(me):
            ex50 = _predict_linear(X_te[me], b50_s, c50_s)
            m2_ex_50[me] = ex50
            p50 = ex50 + gdp_te_pit[me]
            m2_50[me] = p50
            m2_25[me] = np.minimum(_predict_linear(X_te[me], b25_s, c25_s) + gdp_te_pit[me], p50)
            m2_75[me] = np.maximum(_predict_linear(X_te[me], b75_s, c75_s) + gdp_te_pit[me], p50)
    scores["M2_quantile_by_size"] = _metrics(y_te, m2_50, m2_25, m2_75)
    scores["M2_excess_vs_real_gdp"] = _metrics(y_te_ex, m2_ex_50)

    # --- Model M3: Calibrated Structural Engine (7 interpretable drivers per size bucket) ---
    m3_25, m3_50, m3_75, m3_params = _calibrate_structural_decay(train_df, test_df, target_col, horizon)
    scores["M3_structural_calibrated"] = _metrics(y_te, m3_50, m3_25, m3_75)

    # --- Model M4: 70/30 Ensemble (M2 + M3) ---
    ens_50 = 0.70 * m2_50 + 0.30 * m3_50
    ens_25 = 0.70 * m2_25 + 0.30 * m3_25
    ens_75 = 0.70 * m2_75 + 0.30 * m3_75
    scores["M4_ensemble_M2_M3"] = _metrics(y_te, ens_50, ens_25, ens_75)

    # Feature importance (standardized M1 coefficients + Spearman rank correlations vs excess target on train)
    feat_imp = []
    y_tr_ex_s = pd.Series(y_tr_ex, index=train_df.index)
    for j, fname in enumerate(feat_names):
        spearman = None
        if fname in train_df.columns:
            s_v = pd.to_numeric(train_df[fname], errors="coerce")
            valid = s_v.notna()
            if int(valid.sum()) >= 50 and s_v[valid].nunique() >= 2:
                sp_val = s_v[valid].rank().corr(y_tr_ex_s[valid].rank())
                if pd.notna(sp_val):
                    spearman = round(float(sp_val), 4)
        feat_imp.append({
            "feature": fname,
            "coef_std": round(float(c50_m1[j]), 5),
            "abs_coef": round(abs(float(c50_m1[j])), 5),
            "spearman_train": spearman,
        })
    feat_imp.sort(key=lambda x: -x["abs_coef"])

    # Breakdown by Size and by Archetype (comparing B2 current kNN vs M1/M2/M3/M4)
    by_size: Dict[str, Any] = {}
    for sz in ("Small", "Mid", "Large"):
        m = te_sz == sz
        by_size[sz] = {
            "n": int(np.sum(m)),
            "B1_base_rates_mae": _metrics(y_te[m], b1_50[m])["mae"],
            "B2_knn_mae": _metrics(y_te[m], b2_50[m])["mae"],
            "M1_global_mae": _metrics(y_te[m], m1_50[m])["mae"],
            "M2_size_mae": _metrics(y_te[m], m2_50[m])["mae"],
            "M3_struct_mae": _metrics(y_te[m], m3_50[m])["mae"],
            "M4_ens_mae": _metrics(y_te[m], ens_50[m])["mae"],
        }

    by_arch: Dict[str, Any] = {}
    te_arch = test_df["archetype"].to_numpy()
    for a in sorted(test_df["archetype"].unique()):
        m = te_arch == a
        by_arch[a] = {
            "n": int(np.sum(m)),
            "B1_base_rates_mae": _metrics(y_te[m], b1_50[m])["mae"],
            "B2_knn_mae": _metrics(y_te[m], b2_50[m])["mae"],
            "M1_global_mae": _metrics(y_te[m], m1_50[m])["mae"],
            "M2_size_mae": _metrics(y_te[m], m2_50[m])["mae"],
            "M3_struct_mae": _metrics(y_te[m], m3_50[m])["mae"],
            "M4_ens_mae": _metrics(y_te[m], ens_50[m])["mae"],
        }

    return {
        "target": target_col,
        "horizon": horizon,
        "validation": _validation_groups(test_df, y_te, {
            "naive": b0_pred, "base_rates": b1_50, "knn": b2_50, "prior": b4_pred, "M2": m2_50,
        }),
        "train_years": f"{int(train_df['fy'].min())}..{int(train_df['fy'].max())}",
        "test_years": f"{int(test_df['fy'].min())}..{int(test_df['fy'].max())}",
        "n_train": int(len(train_df)),
        "n_test": int(len(test_df)),
        "scores": scores,
        "top_features": feat_imp[:18],
        "by_size": by_size,
        "by_archetype": by_arch,
        "structural_params": m3_params,
        "_m1_fit": {"intercept": b50_m1, "coef": c50_m1, "b25": b25_m1, "c25": c25_m1, "b75": b75_m1, "c75": c75_m1, "scaler": scaler},
    }


def _empirical_decay_curves(df: pd.DataFrame) -> Dict[str, Any]:
    """Measure realized A1..A5 growth fade & implied empirical half-life by archetype and starting growth."""
    sub = df[df["actual_cagr5"].notna()].copy()
    steps = [f"actual_step_{i}" for i in (1, 2, 3, 4, 5)]
    sub_full = sub.dropna(subset=steps)

    def _summarize(g: pd.DataFrame) -> Dict[str, Any]:
        meds = [round(float(g[c].median()), 4) for c in steps]
        g1_med = float(g["g1"].median())
        anc = float(g["long_run_anchor"].median()) if "long_run_anchor" in g else 0.05
        # Implied half-life from Year-0 excess -> Year-3/Year-5 median excess
        hl = None
        ex0 = g1_med - anc
        ex3 = meds[2] - anc
        if ex0 > 0.03 and ex3 > 0.005 and ex3 < ex0:
            hl = round(3.0 * math.log(0.5) / math.log(ex3 / ex0), 2)
        return {
            "n": int(len(g)),
            "start_g1_med": round(g1_med, 4),
            "path_a1_a5": meds,
            "cagr5_med": round(float(g["actual_cagr5"].median()), 4),
            "cagr5_iqr": round(float(g["actual_cagr5"].quantile(0.75) - g["actual_cagr5"].quantile(0.25)), 4),
            "implied_half_life_y": hl,
        }

    by_arch = {a: _summarize(g) for a, g in sub_full.groupby("archetype") if len(g) >= 30}
    sub_full["g_bucket"] = pd.cut(
        sub_full["g1"], bins=[-1.0, 0.0, 0.08, 0.18, 0.35, 10.0],
        labels=["<0%", "0-8%", "8-18%", "18-35%", ">35%"],
    ).astype(str)
    by_growth = {b: _summarize(g) for b, g in sub_full.groupby("g_bucket") if len(g) >= 30}
    return {"by_archetype": by_arch, "by_starting_growth": by_growth}


def _survivorship_summary(df: pd.DataFrame) -> Dict[str, Any]:
    """Quantify 5-year attrition (`stopped_5y`) across archetypes and size buckets."""
    elig = df[df["fy"] <= LAST_OUTCOME_YEAR - 5].copy()
    elig["size"] = _size_bucket(elig)
    coverage = {}
    for h, target in ((1, "actual_y1"), (2, "actual_cagr2"), (3, "actual_cagr3"), (5, "actual_cagr5")):
        cohort = df[df["fy"] + h <= LAST_OUTCOME_YEAR].copy()
        cohort["size"] = _size_bucket(cohort)
        def counts(group):
            observed = int(group[target].notna().sum())
            stopped = int(group[f"stopped_{h}y"].sum())
            return {"eligible": len(group), "observed": observed, "stopped": stopped,
                    "gap": len(group) - observed - stopped}
        coverage[h] = {"overall": counts(cohort), "pending": len(df) - len(cohort)}
        for dim in ("size", "ff48", "archetype"):
            coverage[h][dim] = {k: counts(g) for k, g in cohort.groupby(dim, dropna=False)}
    return {
        "coverage": coverage,
        "eligible_n": int(len(elig)),
        "overall_stopped_5y_pct": round(float(elig["stopped_5y"].mean()), 4) if len(elig) else None,
        "by_size": {
            sz: {"n": int(len(g)), "stopped_5y_pct": round(float(g["stopped_5y"].mean()), 4)}
            for sz, g in elig.groupby("size")
        },
        "by_archetype": {
            a: {"n": int(len(g)), "stopped_5y_pct": round(float(g["stopped_5y"].mean()), 4)}
            for a, g in elig.groupby("archetype")
        },
    }


def _fit_final_calibrated_models(df: pd.DataFrame) -> Dict[str, Any]:
    """Fit final excess-over-GDP quantile models (Global + Size-Shrunk) on ALL closed historical data."""
    out: Dict[str, Any] = {}
    for hk, col, hor in (("y1", "actual_y1", 1), ("cagr5", "actual_cagr5", 5)):
        sub = df.dropna(subset=[col, f"gdp_fwd_cagr_{hor}"]).reset_index(drop=True)
        y_ex = sub[col].to_numpy(dtype=np.float64) - sub[f"gdp_fwd_cagr_{hor}"].to_numpy(dtype=np.float64)
        X, _, feat_names, scaler = _prep_design_matrix(sub, sub.iloc[:1], MODEL_FEATURES, include_archetype_dummies=True)
        b50_g, c50_g = fit_quantile_irls(X, y_ex, tau=0.50, l2=80.0)
        b25_g, c25_g = fit_quantile_irls(X, y_ex, tau=0.25, l2=80.0)
        b75_g, c75_g = fit_quantile_irls(X, y_ex, tau=0.75, l2=80.0)

        sz_arr = _size_bucket(sub).to_numpy()
        by_size: Dict[str, Any] = {}
        for sz in ("Small", "Mid", "Large"):
            m = sz_arr == sz
            if int(np.sum(m)) >= 200:
                b50, c50 = fit_quantile_irls(X[m], y_ex[m], tau=0.50, l2=20.0, prior_coef=c50_g, prior_l2=120.0)
                b25, c25 = fit_quantile_irls(X[m], y_ex[m], tau=0.25, l2=20.0, prior_coef=c25_g, prior_l2=120.0)
                b75, c75 = fit_quantile_irls(X[m], y_ex[m], tau=0.75, l2=20.0, prior_coef=c75_g, prior_l2=120.0)
            else:
                b50, c50, b25, c25, b75, c75 = b50_g, c50_g, b25_g, c25_g, b75_g, c75_g
            by_size[sz] = {
                "n_train": int(np.sum(m)),
                "p25": {"intercept": round(b25, 6), "coef": [round(float(x), 6) for x in c25]},
                "p50": {"intercept": round(b50, 6), "coef": [round(float(x), 6) for x in c50]},
                "p75": {"intercept": round(b75, 6), "coef": [round(float(x), 6) for x in c75]},
            }

        out[hk] = {
            "n_train": int(len(sub)),
            "train_years": f"{int(sub['fy'].min())}..{int(sub['fy'].max())}",
            "feature_names": feat_names,
            "num_stats": {k: [round(v[0], 6), round(v[1], 6)] for k, v in scaler["num_stats"].items()},
            "global": {
                "p25": {"intercept": round(b25_g, 6), "coef": [round(float(x), 6) for x in c25_g]},
                "p50": {"intercept": round(b50_g, 6), "coef": [round(float(x), 6) for x in c50_g]},
                "p75": {"intercept": round(b75_g, 6), "coef": [round(float(x), 6) for x in c75_g]},
            },
            "by_size": by_size,
        }
    return out


def _score_exported_model(row_df: pd.DataFrame, model_spec: Dict[str, Any]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Evaluate an exported size-shrunk quantile excess-over-GDP model on a feature DataFrame."""
    feat_names = model_spec["feature_names"]
    num_stats = model_spec["num_stats"]
    n = len(row_df)
    X = np.zeros((n, len(feat_names)), dtype=np.float64)
    for j, fname in enumerate(feat_names):
        if fname.startswith("arch:"):
            arch_name = fname.split(":", 1)[1]
            X[:, j] = (row_df["archetype"].astype(str).to_numpy() == arch_name).astype(np.float64)
        else:
            med, std = num_stats[fname]
            v = pd.to_numeric(row_df[fname], errors="coerce").to_numpy(dtype=np.float64) if fname in row_df.columns else np.full(n, np.nan)
            X[:, j] = np.clip((np.where(np.isfinite(v), v, med) - med) / max(std, 1e-6), -4.0, 4.0)

    sz_arr = _size_bucket(row_df).to_numpy()
    gdp_anc = row_df["gdp_anchor_pit"].to_numpy(dtype=np.float64) if "gdp_anchor_pit" in row_df.columns else np.full(n, 0.045)
    p25 = np.empty(n, dtype=np.float64)
    p50 = np.empty(n, dtype=np.float64)
    p75 = np.empty(n, dtype=np.float64)
    for i in range(n):
        ms = model_spec["by_size"].get(str(sz_arr[i]), model_spec["global"])
        q50 = float(ms["p50"]["intercept"] + np.dot(X[i], ms["p50"]["coef"])) + gdp_anc[i]
        q25 = min(float(ms["p25"]["intercept"] + np.dot(X[i], ms["p25"]["coef"])) + gdp_anc[i], q50)
        q75 = max(float(ms["p75"]["intercept"] + np.dot(X[i], ms["p75"]["coef"])) + gdp_anc[i], q50)
        p25[i], p50[i], p75[i] = q25, q50, q75
    return p25, p50, p75


def _preview_live_deep_companies(
    df: pd.DataFrame,
    calibrated: Dict[str, Any],
    gdp_map: Dict[int, float],
) -> List[Dict[str, Any]]:
    """Evaluate our live DEEP companies on fresh FY2025/2026 SEC accounts + real 2Q YoY quarterly momentum."""
    db_p = settings.DATA_DIR / "federales.db"
    sic_path = settings.SEC_DIR / "sic_codes.json"
    if not (db_p.is_file() and settings.FACTS_ZIP_PATH.is_file() and sic_path.is_file()):
        return []
    conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT c.cik, c.ticker
            FROM analysis a JOIN company c ON c.cik = a.cik
            WHERE a.stage = 'done' AND a.mode = 'llm'
            ORDER BY c.ticker
            """
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return []

    from src.financials import facts as fin_facts

    cutoff = min("2026-12-31", date.today().isoformat())
    cfg = gm.load_config()
    fin_cfg = load_fin_cfg().concepts
    concept_tags = {
        k: list(spec.tags.get("us-gaap") or ()) + list(spec.tags.get("ifrs-full") or ())
        for k, spec in fin_cfg.items()
    }
    sic_map = json.loads(sic_path.read_text(encoding="utf-8"))

    # Use latest full cross-section from panel (`fy == max_fy`) as live peer universe
    latest_fy = int(df["fy"].max())
    sub_latest = df[df["fy"] == latest_fy]
    peer_pool = [
        gm.PeerPoint(
            cik=str(r["cik"]), sic4=str(r["sic4"] or ""), ff48=str(r["ff48"] or ""),
            revenue=float(r["revenue_usd"]), archetype=str(r["archetype"]),
            gross_margin=float(r["gross_margin"]) if pd.notna(r["gross_margin"]) else None,
            capex_to_rev=float(r["capex_to_rev"]) if pd.notna(r["capex_to_rev"]) else None,
            rnd_to_rev=float(r["rnd_to_rev"]) if pd.notna(r["rnd_to_rev"]) else None,
            asset_turnover=float(r["asset_turnover"]) if pd.notna(r["asset_turnover"]) else None,
            rev_vol_5y=float(r["rev_vol_5y"]) if pd.notna(r["rev_vol_5y"]) else None,
            g1=float(r["g1"]) if pd.notna(r["g1"]) else None,
            g3=float(r["g3"]) if pd.notna(r["g3"]) else None,
            g5=float(r["g5"]) if pd.notna(r["g5"]) else None,
            operating_margin=float(r["operating_margin"]) if ("operating_margin" in r and pd.notna(r["operating_margin"])) else None,
            fcf_sbc_margin=float(r["fcf_sbc_margin"]) if ("fcf_sbc_margin" in r and pd.notna(r["fcf_sbc_margin"])) else None,
        )
        for _, r in sub_latest.iterrows()
        if pd.notna(r["revenue_usd"]) and float(r["revenue_usd"]) > 0
    ]

    live_rows: List[Dict[str, Any]] = []
    with zipfile.ZipFile(settings.FACTS_ZIP_PATH) as z:
        for r in rows:
            cik, tk = r["cik"], r["ticker"]
            fname = f"CIK{cik}.json"
            if fname not in z.namelist():
                continue
            raw = json.loads(z.read(fname))
            hist = gm.extract_annual_history_from_usgaap(raw.get("facts") or {}, cutoff, concept_tags)
            if not hist:
                continue
            fy = max(y for y in hist if y <= 2026)
            sic4 = str((sic_map.get(cik) or {}).get("sic") or "")
            cf = fin_facts.extract(raw, cutoff, cik=cik)
            qmom = gm.extract_quarterly_momentum_from_facts(cf)
            gdp_ctx = nominal_gdp_context(fy, cutoff, gdp_by_year=gdp_map)
            ev = gm.evaluate_company_growth(cik, sic4, hist, fy, peer_pool, gdp_ctx=gdp_ctx, quarterly=qmom, cfg=cfg)
            if ev is None:
                continue
            vec = gm.extract_feature_vector(ev)
            vec["ticker"] = tk
            vec["revenue_usd"] = hist[fy].revenue
            vec["recent_2q_yoy"] = qmom.get("recent_2q_yoy")
            live_rows.append(vec)

    if not live_rows:
        return []

    live_df = _enrich_features_and_gdp(pd.DataFrame(live_rows), gdp_map)
    _, y1_mod, _ = _score_exported_model(live_df, calibrated["y1"])
    c5_25, c5_50, c5_75 = _score_exported_model(live_df, calibrated["cagr5"])
    m5_25 = m5_50 = m5_75 = None
    if "margin_5y" in calibrated:
        m5_25, m5_50, m5_75 = _score_exported_margin_model(live_df, calibrated["margin_5y"])

    out = []
    for i, row in live_df.iterrows():
        q2 = float(row["recent_2q_yoy"]) if pd.notna(row["recent_2q_yoy"]) else None
        # Gently anchor Year-1 with clean recent 2Q YoY when available (70% model / 30% live 2Q run-rate)
        y1_eff = (0.70 * float(y1_mod[i]) + 0.30 * max(-0.35, min(0.80, q2))) if q2 is not None else float(y1_mod[i])
        anc = float(row["long_run_anchor"]) if pd.notna(row["long_run_anchor"]) else float(row["gdp_anchor_pit"])
        coh = solve_coherent_path(y1_eff, float(c5_50[i]), anc)
        out.append({
            "ticker": row["ticker"],
            "fy": int(row["fy"]),
            "archetype": row["archetype"],
            "g1": round(float(row["g1"]), 4) if pd.notna(row["g1"]) else None,
            "recent_2q_yoy": round(q2, 4) if q2 is not None else None,
            "g3": round(float(row["g3"]), 4) if pd.notna(row["g3"]) else None,
            "fund_g": round(float(row["fundamental_growth"]), 4) if pd.notna(row["fundamental_growth"]) else None,
            "scale_drag": round(float(row["scale_drag"]), 2) if pd.notna(row["scale_drag"]) else None,
            "cal_a1_a5": coh["path_a1_a5"],
            "cal_cagr2": coh["cagr_2y"],
            "cal_cagr5_p25": round(float(c5_25[i]), 4),
            "cal_cagr5_p50": round(float(c5_50[i]), 4),
            "cal_cagr5_p75": round(float(c5_75[i]), 4),
            "half_life_years": coh["half_life_years"],
            "terminal_hint": coh["terminal_hint"],
            "fcf_sbc_margin_now": round(float(row["fcf_sbc_margin"]), 4) if pd.notna(row.get("fcf_sbc_margin")) else None,
            "maint_fcf_sbc_now": round(float(row["maintenance_fcf_sbc_margin"]), 4) if pd.notna(row.get("maintenance_fcf_sbc_margin")) else None,
            "fcf_sbc_5y_med": round(float(row["fcf_sbc_margin_5y_med"]), 4) if pd.notna(row.get("fcf_sbc_margin_5y_med")) else None,
            "steady_state_margin": round(float(row["steady_state_margin"]), 4) if pd.notna(row.get("steady_state_margin")) else None,
            "cal_m5_p25": round(float(m5_25[i]), 4) if m5_25 is not None else None,
            "cal_m5_p50": round(float(m5_50[i]), 4) if m5_50 is not None else None,
            "cal_m5_p75": round(float(m5_75[i]), 4) if m5_75 is not None else None,
        })
    return out


# ---------------------------------------------------------------------------
# 2B. Empirical Out-of-Sample (FCF - SBC) Margin Study (Year-5 & Avg Y3-5)
# ---------------------------------------------------------------------------

def _benchmark_margin_base_rates(train_df: pd.DataFrame, test_df: pd.DataFrame, target_col: str) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Current `src/deep/base_rates.py` margin benchmark: `m0 + median(m_future - m0)` by starting margin bucket."""
    edges = [-1e9, -0.10, 0.0, 0.05, 0.12, 0.20, 0.30, 1e9]
    tr_m0 = train_df["fcf_sbc_margin"].to_numpy(dtype=np.float64)
    te_m0 = test_df["fcf_sbc_margin"].to_numpy(dtype=np.float64)
    tr_dm = train_df[target_col].to_numpy(dtype=np.float64) - tr_m0
    tr_b = np.digitize(tr_m0, edges) - 1
    te_b = np.digitize(te_m0, edges) - 1
    glob = (float(np.percentile(tr_dm, 25)), float(np.median(tr_dm)), float(np.percentile(tr_dm, 75)))
    by_b: Dict[int, Tuple[float, float, float]] = {}
    for b in np.unique(tr_b):
        ds = tr_dm[tr_b == b]
        if len(ds) >= 20:
            by_b[int(b)] = (float(np.percentile(ds, 25)), float(np.median(ds)), float(np.percentile(ds, 75)))
    p25 = np.empty(len(test_df), dtype=np.float64)
    p50 = np.empty(len(test_df), dtype=np.float64)
    p75 = np.empty(len(test_df), dtype=np.float64)
    for i in range(len(test_df)):
        d25, d50, d75 = by_b.get(int(te_b[i]), glob)
        p25[i], p50[i], p75[i] = te_m0[i] + d25, te_m0[i] + d50, te_m0[i] + d75
    return p25, p50, p75


def _evaluate_margin_horizon(df: pd.DataFrame, target_col: str, train_max_fy: int = 2016) -> Dict[str, Any]:
    """Strict temporal OOS evaluation for future (FCF - SBC) margin (`actual_m5` or `actual_m_avg35`)."""
    sub = df[df[target_col].notna() & df["fcf_sbc_margin"].notna()].copy()
    sub = sub[(sub["fcf_sbc_margin"] >= -0.60) & (sub["fcf_sbc_margin"] <= 0.70)].copy()
    train_df, test_df = _temporal_split(sub, train_max_fy, 5)
    y_tr = train_df[target_col].to_numpy(dtype=np.float64)
    y_te = test_df[target_col].to_numpy(dtype=np.float64)

    # Baselines: B0 frozen current margin (current mechanical DEEP), B1 base_rates margin bucket, B2 own 5y median
    b0_pred = test_df["fcf_sbc_margin"].to_numpy(dtype=np.float64)
    b1_25, b1_50, b1_75 = _benchmark_margin_base_rates(train_df, test_df, target_col)
    b2_pred = test_df["fcf_sbc_margin_5y_med"].fillna(test_df["fcf_sbc_margin"]).to_numpy(dtype=np.float64)

    scores: Dict[str, Any] = {
        "B0_frozen_current_margin": _metrics(y_te, b0_pred),
        "B1_current_base_rates_margin": _metrics(y_te, b1_50, b1_25, b1_75),
        "B2_own_5y_median_margin": _metrics(y_te, b2_pred),
    }

    # M1: Global Quantile Margin Model
    X_tr, X_te, feat_names, _ = _prep_design_matrix(train_df, test_df, MARGIN_FEATURES, include_archetype_dummies=True)
    b50_g, c50_g = fit_quantile_irls(X_tr, y_tr, tau=0.50, l2=80.0)
    b25_g, c25_g = fit_quantile_irls(X_tr, y_tr, tau=0.25, l2=80.0)
    b75_g, c75_g = fit_quantile_irls(X_tr, y_tr, tau=0.75, l2=80.0)
    m1_50 = _predict_linear(X_te, b50_g, c50_g)
    m1_25 = np.minimum(_predict_linear(X_te, b25_g, c25_g), m1_50)
    m1_75 = np.maximum(_predict_linear(X_te, b75_g, c75_g), m1_50)
    scores["M1_margin_quantile_global"] = _metrics(y_te, m1_50, m1_25, m1_75)

    # M2: Archetype-Shrunk Quantile Margin Model (Empirical-Bayes toward M1)
    tr_a = train_df["archetype"].astype(str).to_numpy()
    te_a = test_df["archetype"].astype(str).to_numpy()
    m2_50 = np.empty_like(m1_50)
    m2_25 = np.empty_like(m1_25)
    m2_75 = np.empty_like(m1_75)
    for a in sorted(test_df["archetype"].unique()):
        mt = tr_a == a
        me = te_a == a
        if int(np.sum(mt)) >= 150:
            b50_a, c50_a = fit_quantile_irls(X_tr[mt], y_tr[mt], tau=0.50, l2=20.0, prior_coef=c50_g, prior_l2=120.0)
            b25_a, c25_a = fit_quantile_irls(X_tr[mt], y_tr[mt], tau=0.25, l2=20.0, prior_coef=c25_g, prior_l2=120.0)
            b75_a, c75_a = fit_quantile_irls(X_tr[mt], y_tr[mt], tau=0.75, l2=20.0, prior_coef=c75_g, prior_l2=120.0)
        else:
            b50_a, c50_a, b25_a, c25_a, b75_a, c75_a = b50_g, c50_g, b25_g, c25_g, b75_g, c75_g
        if np.any(me):
            p50 = _predict_linear(X_te[me], b50_a, c50_a)
            m2_50[me] = p50
            m2_25[me] = np.minimum(_predict_linear(X_te[me], b25_a, c25_a), p50)
            m2_75[me] = np.maximum(_predict_linear(X_te[me], b75_a, c75_a), p50)
    scores["M2_margin_by_archetype"] = _metrics(y_te, m2_50, m2_25, m2_75)

    # Top predictors
    feat_imp = []
    y_tr_s = pd.Series(y_tr, index=train_df.index)
    for j, fname in enumerate(feat_names):
        spearman = None
        if fname in train_df.columns:
            s_v = pd.to_numeric(train_df[fname], errors="coerce")
            valid = s_v.notna()
            if int(valid.sum()) >= 50 and s_v[valid].nunique() >= 2:
                sp_val = s_v[valid].rank().corr(y_tr_s[valid].rank())
                if pd.notna(sp_val):
                    spearman = round(float(sp_val), 4)
        feat_imp.append({
            "feature": fname,
            "coef_std": round(float(c50_g[j]), 5),
            "abs_coef": round(abs(float(c50_g[j])), 5),
            "spearman_train": spearman,
        })
    feat_imp.sort(key=lambda x: -x["abs_coef"])

    by_arch: Dict[str, Any] = {}
    for a in sorted(test_df["archetype"].unique()):
        m = te_a == a
        by_arch[a] = {
            "n": int(np.sum(m)),
            "B0_frozen_mae": _metrics(y_te[m], b0_pred[m])["mae"],
            "B1_base_rates_mae": _metrics(y_te[m], b1_50[m])["mae"],
            "M1_global_mae": _metrics(y_te[m], m1_50[m])["mae"],
            "M2_arch_mae": _metrics(y_te[m], m2_50[m])["mae"],
        }

    # Special diagnostic: heavy expansion CapEx (capex/DA > 1.5) & cyclical peak margins!
    cap_da = pd.to_numeric(test_df["capex_to_da"], errors="coerce").to_numpy(dtype=np.float64)
    heavy_cap = np.isfinite(cap_da) & (cap_da > 1.5)
    cyc_pk = test_df["cycle_peak"].fillna(0).to_numpy() == 1
    regimes = {
        "heavy_expansion_capex": {
            "n": int(np.sum(heavy_cap)),
            "B0_frozen_mae": _metrics(y_te[heavy_cap], b0_pred[heavy_cap])["mae"],
            "B0_frozen_bias": _metrics(y_te[heavy_cap], b0_pred[heavy_cap])["bias"],
            "M2_arch_mae": _metrics(y_te[heavy_cap], m2_50[heavy_cap])["mae"],
            "M2_arch_bias": _metrics(y_te[heavy_cap], m2_50[heavy_cap])["bias"],
        },
        "cyclical_margin_peak": {
            "n": int(np.sum(cyc_pk)),
            "B0_frozen_mae": _metrics(y_te[cyc_pk], b0_pred[cyc_pk])["mae"],
            "B0_frozen_bias": _metrics(y_te[cyc_pk], b0_pred[cyc_pk])["bias"],
            "M2_arch_mae": _metrics(y_te[cyc_pk], m2_50[cyc_pk])["mae"],
            "M2_arch_bias": _metrics(y_te[cyc_pk], m2_50[cyc_pk])["bias"],
        },
    }

    return {
        "target": target_col,
        "validation": _validation_groups(test_df, y_te, {
            "frozen": b0_pred, "base_rates": b1_50, "own_median": b2_pred, "M2": m2_50,
        }),
        "train_years": f"{int(train_df['fy'].min())}..{int(train_df['fy'].max())}",
        "test_years": f"{int(test_df['fy'].min())}..{int(test_df['fy'].max())}",
        "n_train": int(len(train_df)),
        "n_test": int(len(test_df)),
        "scores": scores,
        "top_features": feat_imp[:14],
        "by_archetype": by_arch,
        "stress_regimes": regimes,
    }


def _fit_final_margin_model(df: pd.DataFrame, target_col: str = "actual_m_avg35") -> Dict[str, Any]:
    """Fit final archetype-shrunk quantile (FCF - SBC) margin model on ALL closed historical data."""
    sub = df[df[target_col].notna() & df["fcf_sbc_margin"].notna()].copy()
    sub = sub[(sub["fcf_sbc_margin"] >= -0.60) & (sub["fcf_sbc_margin"] <= 0.70)].reset_index(drop=True)
    y = sub[target_col].to_numpy(dtype=np.float64)
    X, _, feat_names, scaler = _prep_design_matrix(sub, sub.iloc[:1], MARGIN_FEATURES, include_archetype_dummies=True)
    b50_g, c50_g = fit_quantile_irls(X, y, tau=0.50, l2=80.0)
    b25_g, c25_g = fit_quantile_irls(X, y, tau=0.25, l2=80.0)
    b75_g, c75_g = fit_quantile_irls(X, y, tau=0.75, l2=80.0)

    a_arr = sub["archetype"].astype(str).to_numpy()
    by_arch: Dict[str, Any] = {}
    for a in sorted(sub["archetype"].unique()):
        m = a_arr == a
        if int(np.sum(m)) >= 150:
            b50, c50 = fit_quantile_irls(X[m], y[m], tau=0.50, l2=20.0, prior_coef=c50_g, prior_l2=120.0)
            b25, c25 = fit_quantile_irls(X[m], y[m], tau=0.25, l2=20.0, prior_coef=c25_g, prior_l2=120.0)
            b75, c75 = fit_quantile_irls(X[m], y[m], tau=0.75, l2=20.0, prior_coef=c75_g, prior_l2=120.0)
        else:
            b50, c50, b25, c25, b75, c75 = b50_g, c50_g, b25_g, c25_g, b75_g, c75_g
        by_arch[a] = {
            "n_train": int(np.sum(m)),
            "p25": {"intercept": round(b25, 6), "coef": [round(float(x), 6) for x in c25]},
            "p50": {"intercept": round(b50, 6), "coef": [round(float(x), 6) for x in c50]},
            "p75": {"intercept": round(b75, 6), "coef": [round(float(x), 6) for x in c75]},
        }

    return {
        "target": target_col,
        "n_train": int(len(sub)),
        "train_years": f"{int(sub['fy'].min())}..{int(sub['fy'].max())}",
        "feature_names": feat_names,
        "num_stats": {k: [round(v[0], 6), round(v[1], 6)] for k, v in scaler["num_stats"].items()},
        "global": {
            "p25": {"intercept": round(b25_g, 6), "coef": [round(float(x), 6) for x in c25_g]},
            "p50": {"intercept": round(b50_g, 6), "coef": [round(float(x), 6) for x in c50_g]},
            "p75": {"intercept": round(b75_g, 6), "coef": [round(float(x), 6) for x in c75_g]},
        },
        "by_archetype": by_arch,
    }


def _score_exported_margin_model(row_df: pd.DataFrame, model_spec: Dict[str, Any]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    feat_names = model_spec["feature_names"]
    num_stats = model_spec["num_stats"]
    n = len(row_df)
    X = np.zeros((n, len(feat_names)), dtype=np.float64)
    for j, fname in enumerate(feat_names):
        if fname.startswith("arch:"):
            arch_name = fname.split(":", 1)[1]
            X[:, j] = (row_df["archetype"].astype(str).to_numpy() == arch_name).astype(np.float64)
        else:
            med, std = num_stats[fname]
            v = pd.to_numeric(row_df[fname], errors="coerce").to_numpy(dtype=np.float64) if fname in row_df.columns else np.full(n, np.nan)
            X[:, j] = np.clip((np.where(np.isfinite(v), v, med) - med) / max(std, 1e-6), -4.0, 4.0)

    a_arr = row_df["archetype"].astype(str).to_numpy()
    p25 = np.empty(n, dtype=np.float64)
    p50 = np.empty(n, dtype=np.float64)
    p75 = np.empty(n, dtype=np.float64)
    for i in range(n):
        ms = model_spec["by_archetype"].get(str(a_arr[i]), model_spec["global"])
        q50 = float(ms["p50"]["intercept"] + np.dot(X[i], ms["p50"]["coef"]))
        q25 = min(float(ms["p25"]["intercept"] + np.dot(X[i], ms["p25"]["coef"])), q50)
        q75 = max(float(ms["p75"]["intercept"] + np.dot(X[i], ms["p75"]["coef"])), q50)
        p25[i], p50[i], p75[i] = q25, q50, q75
    return p25, p50, p75


# ---------------------------------------------------------------------------
# 3. Markdown Report & Entry Point
# ---------------------------------------------------------------------------

def _pct(x: Optional[float], d: int = 1) -> str:
    return "—" if x is None else f"{x * 100:.{d}f} %"


def _render_report(res: Dict[str, Any]) -> str:
    L: List[str] = [
        f"# Estudio empírico del modelo de crecimiento (`growth-model` {res['panel']['study_version']})",
        "",
        f"- **Panel:** {res['panel']['rows']:,} observaciones empresa-año ({res['panel']['companies']:,} empresas no financieras, años base `{res['panel']['years']}`)",
        f"- **Cobertura a 5 años (base ≤ 2020):** {res['survivorship']['eligible_n']:,} casos elegibles, **{_pct(res['survivorship']['overall_stopped_5y_pct'])}** sin más cierres observables antes del año 5. No prueba una baja bursátil.",
        "- Cohorte Y: último ejercicio publicado entre julio de Y y junio de Y+1, sin repetir ejercicios reexpresados. Sector reconstruido con el SIC disponible; errores solo de pares observables. Las bajas no se imputan como rendimiento.",
        ("- PIB reconstruido con la última revisión de FRED; disponibilidad estimada con "
         f"{res['panel']['gdp_release_lag_days']} días de retraso, no es la serie original de cada fecha."
         if res["panel"]["gdp_vintage"] != "dated" else "- PIB según fechas de publicación y revisión disponibles."),
        "- Validación temporal: solo se entrenan resultados conocidos al primer corte de prueba. Repetición histórica, no validación prospectiva independiente de la elección del modelo. No se actualizan parámetros publicados.",
        "- **Refinamiento:** entrenamiento en **exceso sobre el PIB nominal realizado** (limpiando olas inflacionarias), sin colinealidad `g3`/`g3_vs_gdp`, con interacciones no lineales (`SOFTWARE_DIGITAL × org_g1`, `IP_PHARMA_RND × org_g1`, `scale_drag × org_g1`, bisagra `>25 %`) y curva coherente `A1..A5`.",
        "",
        "---",
        "",
        "## 1. Comparativa fuera de muestra (MAE / MedAE / Sesgo / R² / Cobertura P25–P75)",
        "",
    ]

    for hk in ("y1", "cagr2", "cagr3", "cagr5"):
        hr = res["horizons"][hk]
        L.append(f"### Horizonte `{hk.upper()}` — Entreno `{hr['train_years']}` (n={hr['n_train']:,}) → Test OOS `{hr['test_years']}` (n={hr['n_test']:,})")
        L.append("")
        L.append("| Modelo | MAE | MedAE | RMSE | Sesgo | R² | Cobertura P25–P75 |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        for mname, sc in hr["scores"].items():
            L.append(
                f"| `{mname}` | {_pct(sc['mae'], 2)} | {_pct(sc['medae'], 2)} | {_pct(sc['rmse'], 2)} | "
                f"{_pct(sc['bias'], 2)} | {sc['r2']:.3f} | {_pct(sc['cov_iqr'], 1)} |"
            )
        L.append("")

    # Size & Archetype breakdown for CAGR5 and Y1
    for hk in ("y1", "cagr5"):
        hr = res["horizons"][hk]
        L.append(f"## 2. Desglose por tamaño y arquetipo económico (`{hk.upper()}` OOS — MAE)")
        L.append("")
        L.append("| Tamaño (vs PIB) | n | Base rates | kNN actual | M1 Global | M2 Por tamaño | M3 Estructural | M4 Ensamble |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for sz in ("Small", "Mid", "Large"):
            d = hr["by_size"][sz]
            L.append(
                f"| **{sz}** | {d['n']:,} | {_pct(d['B1_base_rates_mae'], 2)} | {_pct(d['B2_knn_mae'], 2)} | "
                f"{_pct(d['M1_global_mae'], 2)} | {_pct(d['M2_size_mae'], 2)} | {_pct(d['M3_struct_mae'], 2)} | **{_pct(d['M4_ens_mae'], 2)}** |"
            )
        L.append("")
        L.append("| Arquetipo económico | n | Base rates | kNN actual | M1 Global | M2 Por tamaño | M4 Ensamble |")
        L.append("|---|---:|---:|---:|---:|---:|---:|")
        for a, d in hr["by_archetype"].items():
            L.append(
                f"| `{a}` | {d['n']:,} | {_pct(d['B1_base_rates_mae'], 2)} | {_pct(d['B2_knn_mae'], 2)} | "
                f"{_pct(d['M1_global_mae'], 2)} | {_pct(d.get('M2_size_mae'), 2)} | **{_pct(d['M4_ens_mae'], 2)}** |"
            )
        L.append("")

    # Feature importance
    L.append("## 3. Variables que realmente predicen el exceso de crecimiento sobre el PIB (M1 y Spearman)")
    L.append("")
    for hk in ("y1", "cagr5"):
        hr = res["horizons"][hk]
        L.append(f"### Top predictores para `{hk.upper()}`")
        L.append("")
        L.append("| Variable | Coef. estandarizado (M1) | Spearman (entreno) |")
        L.append("|---|---:|---:|")
        for f in hr["top_features"][:14]:
            sp = f"{f['spearman_train']:+.3f}" if f["spearman_train"] is not None else "—"
            L.append(f"| `{f['feature']}` | {f['coef_std']:+.4f} | {sp} |")
        L.append("")

    # Structural weights discovered by size
    L.append("## 4. Pesos estructurales descubiertos por tamaño (M3 — exceso sobre ancla macro/pares)")
    L.append("")
    for hk in ("y1", "cagr5"):
        sp = res["horizons"][hk]["structural_params"]["by_size"]
        L.append(f"### `{hk.upper()}`")
        L.append("")
        L.append("| Tamaño | n entreno | Peso Inercia org. | Peso Reinversión | Peso Pares | Efecto M&A 3a | Pico cíclico | Presión escala | Margen vs 5a |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for sz in ("Small", "Mid", "Large"):
            p = sp[sz]
            L.append(
                f"| **{sz}** | {p['n_train']:,} | {p['w_momentum_excess']:+.3f} | {p['w_reinvestment_excess']:+.3f} | "
                f"{p['w_peer_excess']:+.3f} | {p['c_ma_3y']:+.3f} | {p['c_cycle_peak']:+.3f} | "
                f"{p['c_scale_drag']:+.3f} | {p['c_op_margin_vs_5y']:+.3f} |"
            )
        L.append("")

    # Realized decay curves
    L.append("## 5. Curvas reales de frenada (A1 → A5) por arquetipo y crecimiento inicial")
    L.append("")
    L.append("| Arquetipo | n | `g1` inicial | A1 | A2 | A3 | A4 | A5 | CAGR 5a med. | IQR 5a | Half-life empírica |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for a, d in res["decay_curves"]["by_archetype"].items():
        ps = " | ".join(_pct(x, 1) for x in d["path_a1_a5"])
        hl = f"{d['implied_half_life_y']:.1f} a" if d["implied_half_life_y"] is not None else "—"
        L.append(f"| `{a}` | {d['n']:,} | {_pct(d['start_g1_med'])} | {ps} | {_pct(d['cagr5_med'])} | {_pct(d['cagr5_iqr'])} | {hl} |")
    L.append("")

    L.append("| Tramo `g1` inicial | n | `g1` med. | A1 | A2 | A3 | A4 | A5 | CAGR 5a med. | IQR 5a | Half-life empírica |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for b in ("<0%", "0-8%", "8-18%", "18-35%", ">35%"):
        d = res["decay_curves"]["by_starting_growth"].get(b)
        if not d:
            continue
        ps = " | ".join(_pct(x, 1) for x in d["path_a1_a5"])
        hl = f"{d['implied_half_life_y']:.1f} a" if d["implied_half_life_y"] is not None else "—"
        L.append(f"| **{b}** | {d['n']:,} | {_pct(d['start_g1_med'])} | {ps} | {_pct(d['cagr5_med'])} | {_pct(d['cagr5_iqr'])} | {hl} |")
    L.append("")

    if res.get("margin_study"):
        L.append("## 7. Estudio empírico del margen `FCF − SBC` a 5 años (OOS estricto)")
        L.append("")
        for mk, title in (("m5", "Margen `FCF − SBC` año 5 puntual (`actual_m5`)"), ("m_avg35", "Margen `FCF − SBC` medio años 3–5 (`actual_m_avg35`, suavizado)")):
            mr = res["margin_study"].get(mk)
            if not mr:
                continue
            L.append(f"### {title} — Entreno `{mr['train_years']}` (n={mr['n_train']:,}) → Test OOS `{mr['test_years']}` (n={mr['n_test']:,})")
            L.append("")
            L.append("| Modelo | MAE | MedAE | RMSE | Sesgo | R² | Cobertura P25–P75 |")
            L.append("|---|---:|---:|---:|---:|---:|---:|")
            for mname, sc in mr["scores"].items():
                L.append(
                    f"| `{mname}` | {_pct(sc['mae'], 2)} | {_pct(sc['medae'], 2)} | {_pct(sc['rmse'], 2)} | "
                    f"{_pct(sc['bias'], 2)} | {sc['r2']:.3f} | {_pct(sc['cov_iqr'], 1)} |"
                )
            L.append("")
            reg = mr.get("stress_regimes") or {}
            hc = reg.get("heavy_expansion_capex") or {}
            cp = reg.get("cyclical_margin_peak") or {}
            if hc.get("n") or cp.get("n"):
                L.append("**Regímenes críticos (donde congelar el margen actual falla más):**")
                if hc.get("n"):
                    L.append(
                        f"- CapEx de expansión fuerte (`CapEx/D&A > 1,5`, n={hc['n']:,}): "
                        f"margen congelado MAE {_pct(hc['B0_frozen_mae'], 2)} (sesgo {_pct(hc['B0_frozen_bias'], 2)}) → "
                        f"**M2 calibrado MAE {_pct(hc['M2_arch_mae'], 2)}** (sesgo {_pct(hc['M2_arch_bias'], 2)})."
                    )
                if cp.get("n"):
                    L.append(
                        f"- Pico cíclico de margen (`cycle_peak=1`, n={cp['n']:,}): "
                        f"margen congelado MAE {_pct(cp['B0_frozen_mae'], 2)} (sesgo {_pct(cp['B0_frozen_bias'], 2)}) → "
                        f"**M2 calibrado MAE {_pct(cp['M2_arch_mae'], 2)}** (sesgo {_pct(cp['M2_arch_bias'], 2)})."
                    )
                L.append("")

        m_ref = res["margin_study"].get("m_avg35") or res["margin_study"].get("m5")
        if m_ref:
            L.append("### Top predictores del margen `FCF − SBC` futuro (M1 y Spearman)")
            L.append("")
            L.append("| Variable | Coef. estandarizado (M1) | Spearman (entreno) |")
            L.append("|---|---:|---:|")
            for f in m_ref["top_features"][:12]:
                sp = f"{f['spearman_train']:+.3f}" if f["spearman_train"] is not None else "—"
                L.append(f"| `{f['feature']}` | {f['coef_std']:+.4f} | {sp} |")
            L.append("")
            L.append("### Desglose de error de margen por arquetipo económico (OOS — MAE)")
            L.append("")
            L.append("| Arquetipo | n | Congelado actual | Base rates margen | M1 Global | M2 Arquetipo |")
            L.append("|---|---:|---:|---:|---:|---:|")
            for a, d in m_ref["by_archetype"].items():
                L.append(
                    f"| `{a}` | {d['n']:,} | {_pct(d['B0_frozen_mae'], 2)} | {_pct(d['B1_base_rates_mae'], 2)} | "
                    f"{_pct(d['M1_global_mae'], 2)} | **{_pct(d['M2_arch_mae'], 2)}** |"
                )
            L.append("")

    if res.get("live_preview"):
        L.append("## 6. Vista previa diagnóstica en empresas DEEP (FY2025/2026 + 2T YoY, sin LLM)")
        L.append("")
        L.append("| Empresa | FY | Arquetipo | `g1` / `2T YoY` | Curva coherente `A1 → A5` | CAGR 5a (`P25 / P50 / P75`) | Margen `FCF-SBC` hoy / mant. / 5a med. | Margen 5a calibrado (`P25 / P50 / P75`) | Terminal teórico |")
        L.append("|---|---:|---|---:|---|---:|---:|---:|---:|")
        for r in res["live_preview"]:
            path_s = " → ".join(_pct(x, 1) for x in r["cal_a1_a5"])
            m_now = f"{_pct(r.get('fcf_sbc_margin_now'))} / {_pct(r.get('maint_fcf_sbc_now'))} / {_pct(r.get('fcf_sbc_5y_med'))}"
            m_cal = f"{_pct(r.get('cal_m5_p25'))} / **{_pct(r.get('cal_m5_p50'))}** / {_pct(r.get('cal_m5_p75'))}"
            L.append(
                f"| **{r['ticker']}** | {r['fy']} | `{r['archetype']}` | {_pct(r['g1'])} / {_pct(r['recent_2q_yoy'])} | "
                f"`{path_s}` | {_pct(r['cal_cagr5_p25'])} / **{_pct(r['cal_cagr5_p50'])}** / {_pct(r['cal_cagr5_p75'])} | "
                f"{m_now} | {m_cal} | {_pct(r.get('steady_state_margin'))} |"
            )
        L.append("")

    return "\n".join(L)


def run(*, rebuild: bool = False, workers: int = 6, online: bool = True) -> Tuple[Path, Path]:
    """Execute the full empirical growth + FCF-SBC margin study and write report.md + results.json."""
    df_raw = build_panel(rebuild=rebuild, workers=workers, online=online)
    series = load_macro_cfg()["fred"]["series"]["us_nominal_gdp"]
    vintages = _read_gdp_vintages(cache_dir() / f"fred_{series['id']}.csv")
    gdp_map = _gdp_as_of(vintages, min("2026-12-31", date.today().isoformat()))
    df = _enrich_features_and_gdp(df_raw)

    h_specs = (
        ("y1", "actual_y1", 1, 2019),
        ("cagr2", "actual_cagr2", 2, 2018),
        ("cagr3", "actual_cagr3", 3, 2017),
        ("cagr5", "actual_cagr5", 5, 2016),
    )
    horizons: Dict[str, Any] = {}
    for hk, col, hor, tmax in h_specs:
        ev = _evaluate_horizon(df, col, hor, tmax)
        ev.pop("_m1_fit", None)
        horizons[hk] = ev

    margin_study = {
        "m5": _evaluate_margin_horizon(df, "actual_m5", train_max_fy=2016),
        "m_avg35": _evaluate_margin_horizon(df, "actual_m_avg35", train_max_fy=2016),
    }

    calibrated = _fit_final_calibrated_models(df)
    calibrated["margin_5y"] = _fit_final_margin_model(df, "actual_m_avg35")

    res = {
        "panel": {
            **df_raw.attrs,
            "rows": int(len(df)),
            "companies": int(df["cik"].nunique()),
            "years": f"{int(df['fy'].min())}..{int(df['fy'].max())}",
        },
        "survivorship": _survivorship_summary(df),
        "horizons": horizons,
        "margin_study": margin_study,
        "decay_curves": _empirical_decay_curves(df),
        "live_preview": _preview_live_deep_companies(df, calibrated, gdp_map),
        "calibrated_model": calibrated,
    }

    out = _out_dir()
    json_p = out / "results.json"
    md_p = out / "report.md"
    json_p.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    md_p.write_text(_render_report(res), encoding="utf-8")
    return md_p, json_p
