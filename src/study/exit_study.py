"""Empirical point-in-time study of fundamental deterioration exit rules (Task 3B.2).

Reuses the cached weekly FAST score matrices (`weekly_scores_*.pkl`), daily/weekly Yahoo prices
(`prices_strategy_comparison.parquet`), `deep_no_llm_*.json`, `companyfacts.zip`, FRED nominal
GDP and `growth_model_panel_v2.parquet` to evaluate — strictly point-in-time and with zero LLM:

1. **Signal-level diagnostics** across every historical entry (2012-2026) of each strategy
   (`value-investing >= 85`, `mid-large >= 80`, `small >= 80`):
   - Calibrated DEEP forecast deviation (`growth_model v1.1.0`: actual vs P25 path, delta CAGR 5y,
     delta Year-5 FCF-SBC margin, pure-fundamental calibrated intrinsic value erosion since entry).
   - Fast demand & peer-relative signals (`recent_2q_yoy`, deceleration vs 3y, gap vs economic peers,
     deferred revenue spread).
   - Fast unit-economics & capital signals (`Δ gross_margin`, `Δ operating_margin`, `Δ pre_rnd_om`,
     `Δ maintenance FCF-SBC margin`, negative operating leverage, `Δ econ_roic`, `roiic_3y`).
   - Cash quality, working capital & financial stress (`ocf_to_ebit`, `accruals`, `wc_bloat`,
     `dilution_yoy`, `sbc_to_gp`, `cash_runway_months`, `net_debt_to_ebit`, `defensive_ma`).
   - FAST dynamics (`quality_score`, `Δ quality` since entry, `S2` 1Q vs 2Q persistence, `DEEP` reds).

2. **Strategy-tailored weekly portfolio simulations (2012-2026)** using the exact `compare.py`
   simulator mechanics (10 % slot, max 10 positions, 15/40 bps cost, BIL A1 & SPY A2, identical
   entry veto and identical overextension rule held constant per strategy so only the fundamental
   deterioration exit varies), reporting full-period + split-period (`2012-2018` vs `2019-2026`)
   alpha, drawdown, Sharpe, PME ex-Top-3, turnover, and 12m/36m post-exit hit rates.
"""
from __future__ import annotations

import bisect
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
import json
import logging
import math
from pathlib import Path
import pickle
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import zipfile

import numpy as np
import pandas as pd

from src.deep import growth_model as GM
from src.deep import signals as S
from src.deep import valuation as V
from src.financials import facts as F
from src.macro.fetch import nominal_gdp_by_year, nominal_gdp_context
from src.screening.config.settings import settings
from src.study import compare as CMP
from src.study import panel as P
from src.study import prices as PX
from src.study import weekly as W

logger = logging.getLogger(__name__)

# Strategy configurations aligned 1:1 with `config/studies/strategy_comparison.json`
STRATEGY_SPECS: Dict[str, Dict[str, Any]] = {
    "value-investing": {
        "strategy_id": "VALUE_INVESTING",
        "label": "Value Investing",
        "threshold": 85.0,
        "min_quality": 70.0,
        "discount_rate": 0.09,
        "cost_bps": 15.0,
        "primary_benchmark": "IEF",
        "val_expensive_below": 20.0,
        "val_basis": "profitable",
        "sma_weeks": 40,
        "entry_veto_any_red": None,
        "baseline_rule": "BASE_COMBINED75",
    },
    "mid-large": {
        "strategy_id": "MID_LARGE_COMPOUNDER",
        "label": "Mid/Large Compounders",
        "threshold": 80.0,
        "min_quality": 60.0,
        "discount_rate": 0.10,
        "cost_bps": 15.0,
        "primary_benchmark": "QQQ",
        "val_expensive_below": 35.0,
        "val_basis": "profitable",
        "sma_weeks": 50,
        "entry_veto_any_red": None,
        "baseline_rule": "BASE_S2",
    },
    "small": {
        "strategy_id": "SMALL_CAP_ASYMMETRY",
        "label": "Small & Micro Caps",
        "threshold": 80.0,
        "min_quality": 55.0,
        "discount_rate": 0.11,
        "cost_bps": 40.0,
        "primary_benchmark": "IWM",
        "val_expensive_below": 50.0,
        "val_basis": "profitable",
        "sma_weeks": 40,
        "entry_veto_any_red": ["bought_growth", "gross_margin_falling", "structural_slowdown"],
        "baseline_rule": "BASE_S2",
    },
}

_WORKER_ZIP: Optional[zipfile.ZipFile] = None
_WORKER_PEERS_BY_FY: Dict[int, List[GM.PeerPoint]] = {}
_WORKER_GDP_MAP: Dict[int, float] = {}
_WORKER_GM_CFG: Dict[str, Any] = {}


def _sf(x: Any) -> Optional[float]:
    if x is None:
        return None
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _out_dir() -> Path:
    d = settings.DATA_DIR / "studies" / "exit_deterioration"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# 1. Reuse cached weekly FAST scores, snapshots, prices & DEEP no-llm cache
# ---------------------------------------------------------------------------

def _pick_cached_tag(cache_dir: Path) -> str:
    """Pick the most complete cached `weekly_scores_<tag>.pkl` matching the published study."""
    # Prefer the exact tag used in `data/studies/strategy_comparison/results.json` if cached
    res_p = settings.DATA_DIR / "studies" / "strategy_comparison" / "results.json"
    if res_p.is_file():
        try:
            tag = (json.loads(res_p.read_text(encoding="utf-8")).get("meta") or {}).get("cache_tag")
            if tag and (cache_dir / f"weekly_scores_{tag}.pkl").is_file() and (cache_dir / f"weekly_snaps_{tag}.pkl").is_file():
                return str(tag)
        except Exception:
            pass
    cands = sorted(cache_dir.glob("weekly_scores_*.pkl"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in cands:
        tag = p.stem.replace("weekly_scores_", "")
        if (cache_dir / f"weekly_snaps_{tag}.pkl").is_file():
            return tag
    raise FileNotFoundError(
        f"No cached weekly_scores_*.pkl + weekly_snaps_*.pkl found in {cache_dir}. "
        "Run `honey_money study compare` first."
    )


def _load_peer_pools_by_fy() -> Dict[int, List[GM.PeerPoint]]:
    """Build point-in-time `PeerPoint` pools per fiscal year from `growth_model_panel_v2.parquet`."""
    p = settings.CACHE_DIR / "study" / "growth_model_panel_v2.parquet"
    if not p.is_file():
        raise FileNotFoundError(f"Missing {p}; run `honey_money study growth-model` first.")
    cols = [
        "cik", "fy", "sic4", "ff48", "revenue_usd", "archetype",
        "gross_margin", "capex_to_rev", "rnd_to_rev", "asset_turnover",
        "rev_vol_5y", "g1", "g3", "g5", "operating_margin", "fcf_sbc_margin",
    ]
    df = pd.read_parquet(p, columns=cols)
    by_fy: Dict[int, List[GM.PeerPoint]] = {}
    for row in df.itertuples(index=False):
        fy = int(row.fy)
        rev = _sf(row.revenue_usd)
        if not rev or rev <= 0:
            continue
        by_fy.setdefault(fy, []).append(
            GM.PeerPoint(
                cik=str(row.cik),
                sic4=str(row.sic4 or ""),
                ff48=str(row.ff48 or "Other"),
                revenue=rev,
                archetype=str(row.archetype or "GENERAL_MIXED"),
                gross_margin=_sf(row.gross_margin),
                capex_to_rev=_sf(row.capex_to_rev),
                rnd_to_rev=_sf(row.rnd_to_rev),
                asset_turnover=_sf(row.asset_turnover),
                rev_vol_5y=_sf(row.rev_vol_5y),
                g1=_sf(row.g1),
                g3=_sf(row.g3),
                g5=_sf(row.g5),
                operating_margin=_sf(row.operating_margin),
                fcf_sbc_margin=_sf(row.fcf_sbc_margin),
            )
        )
    return by_fy


def _load_base_dataset(cache_tag: Optional[str] = None) -> Dict[str, Any]:
    """Load cached weekly FAST scores, snapshots, Yahoo weekly prices, and deep_no_llm lookup."""
    cache_dir = settings.CACHE_DIR / "study"
    tag = cache_tag or _pick_cached_tag(cache_dir)
    cfg = P.load_config("strategy_comparison")
    per = cfg["period"]
    sma_list = sorted({int(x) for x in (cfg["exit"].get("sma_weeks_available") or [cfg["exit"]["sma_weeks"]])})
    warmup_w = max(sma_list)
    all_fridays, study_fridays = W.build_fridays(per["start"], per["end"], warmup_weeks=warmup_w)

    with (cache_dir / f"weekly_scores_{tag}.pkl").open("rb") as fh:
        scored = pickle.load(fh)
    with (cache_dir / f"weekly_snaps_{tag}.pkl").open("rb") as fh:
        listed_snaps = pickle.load(fh)

    bench_syms = W._all_benchmarks(cfg)
    px = PX.load(
        name=cfg["prices"]["cache_name"],
        symbols=scored["tickers"],
        start=per["price_history_start"],
        until=per["end"],
        extra_benchmarks=bench_syms,
        reuse_caches=cfg["prices"].get("reuse_caches") or [],
        offline=True,
    )
    last_px_date = px.last_date()
    if last_px_date and last_px_date < study_fridays[-1]:
        study_fridays = [d for d in study_fridays if d <= last_px_date]
        all_fridays = all_fridays[: warmup_w + len(study_fridays)]

    # Align study_fridays to exact matrix width
    n_w = scored["strategies"]["value-investing"]["quality"].shape[1]
    study_fridays = study_fridays[:n_w]
    all_fridays = all_fridays[: warmup_w + n_w]

    max_gap = int(cfg["prices"]["max_gap_days"])
    px_weekly: Dict[str, Dict[str, np.ndarray]] = {}
    for tk in scored["tickers"]:
        arr = PX.weekly_arrays(px, tk, all_fridays, max_gap_days=max_gap)
        if arr is not None:
            arr["smas"] = {sw: PX.rolling_sma(arr["close"], sw) for sw in sma_list}
            arr["sma"] = arr["smas"][int(cfg["exit"]["sma_weeks"])]
            px_weekly[tk] = arr

    bench_adj: Dict[str, np.ndarray] = {}
    for b in bench_syms:
        arr = PX.weekly_arrays(px, b, study_fridays, max_gap_days=max_gap)
        if arr is not None:
            bench_adj[b] = arr["adj"]

    # Index cached `deep_no_llm` entries by `(strategy_id, cik, cutoff)` for instant O(1) lookup
    deep_raw: Dict[str, Dict[str, Any]] = {}
    for p_dl in sorted(cache_dir.glob("deep_no_llm_*.json"), key=lambda x: x.stat().st_mtime):
        try:
            d = json.loads(p_dl.read_text(encoding="utf-8"))
            deep_raw.update(d)
        except Exception:
            pass
    deep_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for k, v in deep_raw.items():
        parts = k.split("|")
        if len(parts) >= 4:
            sid, _ver, cik, cutoff = parts[0], parts[1], parts[2], parts[3]
            deep_by_key[(sid, cik, cutoff)] = v

    return {
        "tag": tag,
        "cfg": cfg,
        "scored": scored,
        "listed_snaps": listed_snaps,
        "study_fridays": study_fridays,
        "sma_offset": warmup_w,
        "px_weekly": px_weekly,
        "bench_adj": bench_adj,
        "deep_by_key": deep_by_key,
    }


# ---------------------------------------------------------------------------
# 2. Point-in-time fundamental + calibrated growth/margin extraction for candidates
# ---------------------------------------------------------------------------

def _init_worker(zip_path: str, peers_by_fy: Dict[int, List[GM.PeerPoint]], gdp_map: Dict[int, float]) -> None:
    global _WORKER_ZIP, _WORKER_PEERS_BY_FY, _WORKER_GDP_MAP, _WORKER_GM_CFG
    _WORKER_ZIP = zipfile.ZipFile(zip_path)
    _WORKER_PEERS_BY_FY = peers_by_fy
    _WORKER_GDP_MAP = gdp_map
    _WORKER_GM_CFG = GM.load_config()


def _ttm_pair(cf: F.CompanyFacts, concept: str, offset: int = 0) -> Optional[Tuple[str, float]]:
    qs = S.quarters(cf, concept)
    return S.ttm(qs, offset)


def _latest_inst(cf: F.CompanyFacts, concept: str) -> Optional[Tuple[str, float]]:
    pts = cf.instants.get(concept) or {}
    if not pts:
        return None
    d = max(pts)
    return d, float(pts[d].val)


def _inst_year_ago(cf: F.CompanyFacts, concept: str, ref_end: str) -> Optional[float]:
    pts = cf.instants.get(concept) or {}
    if not pts:
        return None
    target = date.fromisoformat(ref_end[:10]).replace(year=date.fromisoformat(ref_end[:10]).year - 1) if not (ref_end[5:10] == "02-29") else date(int(ref_end[:4]) - 1, 2, 28)
    best_d, best_gap = None, 999
    for d in pts:
        gap = abs((date.fromisoformat(d[:10]) - target).days)
        if gap < best_gap and gap <= 55:
            best_gap = gap
            best_d = d
    return float(pts[best_d].val) if best_d else None


def _pure_fundamental_iv_per_share(
    rev_ttm: Optional[float],
    m_now: Optional[float],
    net_debt: Optional[float],
    shares: Optional[float],
    cal: Optional[Dict[str, Any]],
    discount_rate: float,
) -> Optional[float]:
    """Pure-fundamental calibrated DCF equity value per share (ZERO market price input!)."""
    if not (rev_ttm and rev_ttm > 0 and m_now is not None and shares and shares > 0 and cal):
        return None
    g5 = _sf(cal.get("cagr_5y_p50"))
    m5 = _sf(cal.get("margin_5y_p50"))
    if g5 is None:
        return None
    m_end = _clamp(m5 if m5 is not None else m_now, -0.20, 0.55)
    mt = _sf(cal.get("margin_terminal"))
    if mt is not None:
        mt = _clamp(mt, -0.20, 0.55)
    tg = _sf(cal.get("terminal_hint"))
    tg_eff = _clamp(tg if tg is not None else 0.025, -0.02, min(0.035, discount_rate - 0.02))
    pol = V.Policy(discount_rate=discount_rate, terminal_growth=tg_eff, explicit_years=5, fade_years=5)
    nd = float(net_debt) if (net_debt is not None and math.isfinite(float(net_debt))) else 0.0
    b = V.Base(revenue=float(rev_ttm), margin=_clamp(float(m_now), -0.35, 0.60), net_debt=nd, shares=float(shares), price=1.0)
    try:
        return float(V.value_per_share(b, _clamp(g5, -0.25, 0.45), m_end, pol, margin_terminal=mt))
    except Exception:
        return None


def _extract_company_timeline(task: Tuple[int, str, str, str, List[Dict[str, Any]]]) -> Tuple[int, List[Dict[str, Any]]]:
    """Worker: compute rich point-in-time fundamental + calibrated growth/margin records at every filing."""
    comp_i, cik, ticker, sic4, snaps = task
    assert _WORKER_ZIP is not None
    try:
        raw = json.loads(_WORKER_ZIP.read(f"CIK{cik}.json"))
    except (KeyError, ValueError):
        return comp_i, []

    avail_peer_fys = sorted(_WORKER_PEERS_BY_FY.keys())
    max_peer_fy = avail_peer_fys[-1] if avail_peer_fys else 0
    min_peer_fy = avail_peer_fys[0] if avail_peer_fys else 0

    # Keep only actual SEC filings (deduplicated by date, sorted ascending)
    filing_snaps = [s for s in snaps if s.get("filing")]
    if not filing_snaps:
        filing_snaps = list(snaps)

    out: List[Dict[str, Any]] = []
    for snap in filing_snaps:
        cutoff = str(snap["d"])
        try:
            cf = F.extract(raw, cutoff, cik=cik)
        except Exception:
            continue

        rev_t = _ttm_pair(cf, "revenue", 0)
        if not rev_t or rev_t[1] <= 0:
            continue
        period_end, rev_ttm = rev_t
        rev_prev = _ttm_pair(cf, "revenue", 4)
        rev_ttm_yoy = (rev_ttm / rev_prev[1] - 1.0) if (rev_prev and rev_prev[1] > 0) else None

        # Clean quarterly momentum (2Q YoY & last Q YoY)
        qmom = GM.extract_quarterly_momentum_from_facts(cf)
        recent_2q_yoy = _sf(qmom.get("recent_2q_yoy"))
        last_q_yoy = _sf(qmom.get("last_q_yoy"))

        # Margins & cash flow TTM
        gp_t = _ttm_pair(cf, "gross_profit", 0)
        oi_t = _ttm_pair(cf, "operating_income", 0)
        oi_prev = _ttm_pair(cf, "operating_income", 4)
        rnd_t = _ttm_pair(cf, "research_and_development", 0)
        ocf_t = _ttm_pair(cf, "operating_cash_flow", 0)
        capex_t = _ttm_pair(cf, "capital_expenditures", 0)
        da_t = _ttm_pair(cf, "depreciation_and_amortization", 0)
        sbc_t = _ttm_pair(cf, "stock_based_compensation", 0)
        ni_t = _ttm_pair(cf, "net_income", 0)
        div_t = _ttm_pair(cf, "dividends_paid", 0)
        buy_t = _ttm_pair(cf, "share_repurchases", 0)

        gp_ttm = gp_t[1] if gp_t else None
        oi_ttm = oi_t[1] if oi_t else None
        rnd_ttm = abs(rnd_t[1]) if rnd_t else 0.0
        ocf_ttm = ocf_t[1] if ocf_t else None
        capex_ttm = abs(capex_t[1]) if capex_t else None
        da_ttm = abs(da_t[1]) if da_t else None
        sbc_ttm = abs(sbc_t[1]) if sbc_t else 0.0
        ni_ttm = ni_t[1] if ni_t else None

        gm_ttm = (gp_ttm / rev_ttm) if gp_ttm is not None else None
        om_ttm = (oi_ttm / rev_ttm) if oi_ttm is not None else None
        pre_rnd_om_ttm = ((oi_ttm + rnd_ttm) / rev_ttm) if oi_ttm is not None else None

        # 3-year gross margin baseline from TTM offsets 4, 8, 12
        gm_hist = []
        for off in (4, 8, 12):
            rp = _ttm_pair(cf, "revenue", off)
            gpp = _ttm_pair(cf, "gross_profit", off)
            if rp and gpp and rp[1] > 0:
                gm_hist.append(gpp[1] / rp[1])
        gm_vs_3y = (gm_ttm - sum(gm_hist) / len(gm_hist)) if (gm_ttm is not None and gm_hist) else None

        # FCF - SBC & Maintenance FCF - SBC
        fcf_sbc = (ocf_ttm - (capex_ttm or 0.0) - sbc_ttm) if ocf_ttm is not None else None
        maint_capex = min(capex_ttm, da_ttm) if (capex_ttm is not None and da_ttm is not None) else (capex_ttm or 0.0)
        maint_fcf_sbc = (ocf_ttm - maint_capex - sbc_ttm) if ocf_ttm is not None else None
        fcf_sbc_margin = (fcf_sbc / rev_ttm) if fcf_sbc is not None else None
        maint_fcf_margin = (maint_fcf_sbc / rev_ttm) if maint_fcf_sbc is not None else None
        capex_to_da = (capex_ttm / da_ttm) if (capex_ttm is not None and da_ttm and da_ttm > 0) else None

        # Negative operating leverage & YoY operating margin change
        om_prev = (oi_prev[1] / rev_prev[1]) if (oi_prev and rev_prev and rev_prev[1] > 0) else None
        om_yoy_chg = (om_ttm - om_prev) if (om_ttm is not None and om_prev is not None) else None
        neg_op_lev = (
            1.0
            if (rev_ttm_yoy is not None and rev_ttm_yoy > 0.0 and om_yoy_chg is not None and om_yoy_chg <= -0.025)
            else 0.0
        )

        # Cash quality, accruals, working capital bloat, deferred revenue
        ocf_to_ebit = (ocf_ttm / oi_ttm) if (ocf_ttm is not None and oi_ttm is not None and oi_ttm > 0) else None
        ta_p = _latest_inst(cf, "total_assets")
        ta = ta_p[1] if (ta_p and ta_p[1] > 0) else None
        accruals_ratio = ((ni_ttm - ocf_ttm) / ta) if (ni_ttm is not None and ocf_ttm is not None and ta) else None

        def _inst_spread(concept: str) -> Optional[float]:
            cur = _latest_inst(cf, concept)
            if not cur or cur[1] <= 0 or rev_ttm_yoy is None:
                return None
            prev = _inst_year_ago(cf, concept, cur[0])
            if prev is None or prev <= 0:
                return None
            return (cur[1] / prev - 1.0) - rev_ttm_yoy

        ar_spread = _inst_spread("accounts_receivable")
        inv_spread = _inst_spread("inventory")
        def_rev_spread = _inst_spread("deferred_revenue")
        wc_vals = [x for x in (ar_spread, inv_spread) if x is not None]
        wc_bloat = max(wc_vals) if wc_vals else None

        # Solvency, dilution, SBC burden, cash runway, debt-funded payout
        nd = _sf(snap.get("nd"))
        sh = _sf(snap.get("sh"))
        ebitda_ttm = (oi_ttm + da_ttm) if (oi_ttm is not None and da_ttm is not None) else oi_ttm
        net_debt_to_ebit = (nd / oi_ttm) if (nd is not None and oi_ttm is not None and oi_ttm > 0) else (9.9 if (nd is not None and nd > 0 and oi_ttm is not None and oi_ttm <= 0) else None)
        net_debt_to_ebitda = (nd / ebitda_ttm) if (nd is not None and ebitda_ttm is not None and ebitda_ttm > 0) else None

        sh_q = S.quarters(cf, "shares_diluted")
        dilution_yoy = None
        if len(sh_q) >= 5 and sh_q[0][1] > 0 and sh_q[4][1] > 0:
            dilution_yoy = sh_q[0][1] / sh_q[4][1] - 1.0

        sbc_to_gp = (sbc_ttm / gp_ttm) if (gp_ttm is not None and gp_ttm > 0) else None

        cash_p = _latest_inst(cf, "cash_and_equivalents")
        sti_p = _latest_inst(cf, "short_term_investments")
        cash_tot = (cash_p[1] if cash_p else 0.0) + (sti_p[1] if sti_p else 0.0)
        cash_runway_m = (12.0 * cash_tot / abs(fcf_sbc)) if (fcf_sbc is not None and fcf_sbc < 0 and cash_tot > 0) else None

        payout = (abs(div_t[1]) if div_t else 0.0) + (abs(buy_t[1]) if buy_t else 0.0)
        debt_funded_payout = (payout / maint_fcf_sbc) if (payout > 0 and maint_fcf_sbc is not None and maint_fcf_sbc > 0) else (2.5 if (payout > 0 and maint_fcf_sbc is not None and maint_fcf_sbc <= 0) else 0.0)

        # Calibrated growth + margin model (pure Python, strictly point-in-time peers & GDP!)
        cal = None
        ev_gm = None
        peer_g1 = peer_g3 = peer_om = peer_fcf = None
        econ_roic = roiic_3y = ma_1y = g3 = None
        hist_ann = GM.extract_annual_history_from_facts(cf, cutoff)
        if hist_ann:
            fy = max(hist_ann)
            # Point-in-time peer pool: use latest fiscal year <= fy available in panel (never future!)
            peer_fy = max(min_peer_fy, min(fy, max_peer_fy)) if avail_peer_fys else 0
            peers = _WORKER_PEERS_BY_FY.get(peer_fy, [])
            gdp_ctx = nominal_gdp_context(fy, cutoff, gdp_by_year=_WORKER_GDP_MAP, online=False)
            ev_gm = GM.evaluate_company_growth(
                cik, sic4, hist_ann, fy, peers, gdp_ctx=gdp_ctx, quarterly=qmom, cfg=_WORKER_GM_CFG
            )
            if ev_gm is not None:
                cal = GM.predict_calibrated_growth(ev_gm, gdp_ctx=gdp_ctx, recent_2q_yoy=recent_2q_yoy, cfg=_WORKER_GM_CFG)
                mom = ev_gm["momentum"]
                rei = ev_gm["reinvestment"]
                prs = ev_gm["peers"]
                g3 = _sf(mom.get("g3"))
                ma_1y = _sf(mom.get("ma_intensity_1y"))
                econ_roic = _sf(rei.get("econ_roic"))
                peer_g1 = _sf(prs.get("peer_median_g1"))
                peer_g3 = _sf(prs.get("peer_median_g3"))
                peer_om = _sf(prs.get("peer_median_op_margin"))
                peer_fcf = _sf(prs.get("peer_median_fcf_sbc_margin"))

        # Compute ROIIC 3y from annual history when available
        if hist_ann and len(hist_ann) >= 4:
            fys_s = sorted(hist_ann)
            f_now, f_old = hist_ann[fys_s[-1]], hist_ann[fys_s[-4]]
            if (
                f_now.operating_income is not None and f_old.operating_income is not None
                and f_now.total_assets is not None and f_old.total_assets is not None
            ):
                ic_now = f_now.total_assets - (f_now.cash_and_st or 0.0)
                ic_old = f_old.total_assets - (f_old.cash_and_st or 0.0)
                d_ic = ic_now - ic_old
                if d_ic > 0.05 * max(ic_old, 1.0):
                    roiic_3y = _clamp(0.79 * (f_now.operating_income - f_old.operating_income) / d_ic, -1.0, 2.0)

        # Pure-fundamental calibrated intrinsic value per share at 9%, 10%, 11%
        iv_9 = _pure_fundamental_iv_per_share(rev_ttm, fcf_sbc_margin, nd, sh, cal, 0.09)
        iv_10 = _pure_fundamental_iv_per_share(rev_ttm, fcf_sbc_margin, nd, sh, cal, 0.10)
        iv_11 = _pure_fundamental_iv_per_share(rev_ttm, fcf_sbc_margin, nd, sh, cal, 0.11)

        pace_now = recent_2q_yoy if recent_2q_yoy is not None else rev_ttm_yoy
        rev_vs_peer_g1 = (pace_now - peer_g1) if (pace_now is not None and peer_g1 is not None) else None
        decel_2q_vs_g3 = (pace_now - g3) if (pace_now is not None and g3 is not None) else None
        defensive_ma = 1.0 if (ma_1y is not None and ma_1y >= 0.10 and decel_2q_vs_g3 is not None and decel_2q_vs_g3 <= -0.05) else 0.0

        out.append({
            "d": cutoff,
            "period_end": period_end,
            "rev_ttm": rev_ttm,
            "rev_ttm_yoy": rev_ttm_yoy,
            "recent_2q_yoy": recent_2q_yoy,
            "last_q_yoy": last_q_yoy,
            "pace_now": pace_now,
            "g3": g3,
            "decel_2q_vs_g3": decel_2q_vs_g3,
            "rev_vs_peer_g1": rev_vs_peer_g1,
            "peer_g1": peer_g1,
            "peer_g3": peer_g3,
            "peer_om": peer_om,
            "peer_fcf": peer_fcf,
            "gm_ttm": gm_ttm,
            "gm_vs_3y": gm_vs_3y,
            "om_ttm": om_ttm,
            "om_yoy_chg": om_yoy_chg,
            "pre_rnd_om_ttm": pre_rnd_om_ttm,
            "neg_op_lev": neg_op_lev,
            "fcf_sbc_margin": fcf_sbc_margin,
            "maint_fcf_margin": maint_fcf_margin,
            "capex_to_da": capex_to_da,
            "ocf_to_ebit": ocf_to_ebit,
            "accruals_ratio": accruals_ratio,
            "ar_spread": ar_spread,
            "inv_spread": inv_spread,
            "wc_bloat": wc_bloat,
            "def_rev_spread": def_rev_spread,
            "net_debt_to_ebit": net_debt_to_ebit,
            "net_debt_to_ebitda": net_debt_to_ebitda,
            "dilution_yoy": dilution_yoy,
            "sbc_to_gp": sbc_to_gp,
            "cash_runway_m": cash_runway_m,
            "debt_funded_payout": debt_funded_payout,
            "econ_roic": econ_roic,
            "roiic_3y": roiic_3y,
            "ma_1y": ma_1y,
            "defensive_ma": defensive_ma,
            "archetype": cal.get("archetype") if cal else None,
            "cal_cagr5_p25": _sf(cal.get("cagr_5y_p25")) if cal else None,
            "cal_cagr5_p50": _sf(cal.get("cagr_5y_p50")) if cal else None,
            "cal_cagr5_p75": _sf(cal.get("cagr_5y_p75")) if cal else None,
            "cal_m5_p25": _sf(cal.get("margin_5y_p25")) if cal else None,
            "cal_m5_p50": _sf(cal.get("margin_5y_p50")) if cal else None,
            "cal_m5_p75": _sf(cal.get("margin_5y_p75")) if cal else None,
            "cal_mt_base": _sf(cal.get("margin_terminal")) if cal else None,
            "iv_9": iv_9,
            "iv_10": iv_10,
            "iv_11": iv_11,
        })
    return comp_i, out


def load_or_build_timelines(
    ds: Dict[str, Any],
    rebuild: bool = False,
    workers: int = 6,
    thresholds: Optional[Dict[str, float]] = None,
) -> Dict[int, Tuple[List[str], List[Dict[str, Any]]]]:
    """Build (or load cached) point-in-time fundamental + calibrated forecast timelines for all candidate CIKs.

    `thresholds` maps each strategy key of the dataset to the entry threshold whose candidates need a
    timeline (default: the study's own strategies). The Laboratory passes its draft key and threshold."""
    ths = thresholds if thresholds is not None else {k: float(v["threshold"]) for k, v in STRATEGY_SPECS.items()}
    suffix = "" if thresholds is None else "_" + "_".join(f"{k}{int(v)}" for k, v in sorted(ths.items()))
    cache_p = settings.CACHE_DIR / "study" / f"exit_study_timelines_{ds['tag']}{suffix}_v2.pkl"
    ciks = list(ds["scored"]["ciks"])
    if cache_p.is_file() and not rebuild:
        with cache_p.open("rb") as fh:
            cached = pickle.load(fh)
        # Timelines are keyed by the company's position in the dataset: rebuilt snapshots (other prices,
        # `--rebuild`, a pruned file) can shift positions, and a stale cache would read another company.
        if all(0 <= ci < len(ciks) and ciks[ci] == cik for ci, cik in cached["ciks"].items()):
            logger.info("Loading cached exit study timelines: %s", cache_p.name)
            return cached["timelines"]
        logger.info("Cached exit study timelines belong to other snapshots; rebuilding %s", cache_p.name)

    scored = ds["scored"]
    cand_indices: set = set()
    for skey, th in ths.items():
        if skey not in scored["strategies"]:
            continue
        for wlist in scored["strategies"][skey]["candidates"]:
            for cb, ci in wlist:
                if cb >= th:
                    cand_indices.add(int(ci))

    logger.info("Extracting point-in-time fundamental & calibrated timelines for %d candidate companies...", len(cand_indices))
    peers_by_fy = _load_peer_pools_by_fy()
    gdp_map = nominal_gdp_by_year("2026-12-31", online=False)
    snaps_list = ds.get("listed_snaps")
    if snaps_list is None:
        snaps_p = settings.CACHE_DIR / "study" / f"weekly_snaps_{ds['tag']}.pkl"
        with snaps_p.open("rb") as fh:
            snaps_list = pickle.load(fh)

    tasks = []
    for ci in sorted(cand_indices):
        comp = snaps_list[ci]
        tasks.append((ci, comp["cik"], comp["ticker"], str(comp.get("sic") or ""), comp["snaps"]))

    timelines: Dict[int, Tuple[List[str], List[Dict[str, Any]]]] = {}
    with ProcessPoolExecutor(
        max_workers=workers,
        initializer=_init_worker,
        initargs=(str(settings.FACTS_ZIP_PATH), peers_by_fy, gdp_map),
    ) as ex:
        for done_i, (ci, recs) in enumerate(ex.map(_extract_company_timeline, tasks, chunksize=4), 1):
            recs.sort(key=lambda r: r["d"])
            timelines[ci] = ([r["d"] for r in recs], recs)
            if done_i % 50 == 0 or done_i == len(tasks):
                logger.info("  exit timelines: %d/%d companies done", done_i, len(tasks))

    cache_p.parent.mkdir(parents=True, exist_ok=True)
    with cache_p.open("wb") as fh:
        pickle.dump({"ciks": {ci: ciks[ci] for ci in timelines}, "timelines": timelines}, fh, protocol=pickle.HIGHEST_PROTOCOL)
    logger.info("Saved exit study timelines -> %s", cache_p.name)
    return timelines


def _lookup_rec(timelines: Dict[int, Tuple[List[str], List[Dict[str, Any]]]], ci: int, fri: str) -> Optional[Dict[str, Any]]:
    pair = timelines.get(ci)
    if not pair:
        return None
    dates, recs = pair
    idx = bisect.bisect_right(dates, fri) - 1
    return recs[idx] if idx >= 0 else None


# ---------------------------------------------------------------------------
# 3. Entry-relative deterioration state & calibrated P25 path interpolation
# ---------------------------------------------------------------------------

def compute_filing_state(
    entry_rec: Optional[Dict[str, Any]],
    cur_rec: Optional[Dict[str, Any]],
    entry_q: Optional[float],
    cur_q: Optional[float],
    cur_passed: bool,
    cur_comb: Optional[float],
    min_q: float,
    iv_key: str,
) -> Dict[str, Any]:
    """Compute all entry-relative & point-in-time deterioration features for a held position."""
    st: Dict[str, Any] = {
        "s2_broken": (not cur_passed) or (cur_q is None) or (not math.isfinite(cur_q)) or (cur_q < min_q),
        "combined_below_75": (not cur_passed) or (cur_comb is None) or (not math.isfinite(cur_comb)) or (cur_comb < 75.0),
        "combined_below_70": (not cur_passed) or (cur_comb is None) or (not math.isfinite(cur_comb)) or (cur_comb < 70.0),
        "delta_q_entry": (cur_q - entry_q) if (cur_q is not None and entry_q is not None and math.isfinite(cur_q) and math.isfinite(entry_q)) else None,
        "cur_q": cur_q if (cur_q is not None and math.isfinite(cur_q)) else None,
        "cur_comb": cur_comb if (cur_comb is not None and math.isfinite(cur_comb)) else None,
    }
    if not cur_rec:
        return st

    # Copy direct point-in-time features
    for k in (
        "rev_ttm_yoy", "recent_2q_yoy", "pace_now", "g3", "decel_2q_vs_g3", "rev_vs_peer_g1",
        "gm_ttm", "gm_vs_3y", "om_ttm", "om_yoy_chg", "pre_rnd_om_ttm", "neg_op_lev",
        "fcf_sbc_margin", "maint_fcf_margin", "capex_to_da", "ocf_to_ebit", "accruals_ratio",
        "wc_bloat", "def_rev_spread", "net_debt_to_ebit", "net_debt_to_ebitda",
        "dilution_yoy", "sbc_to_gp", "cash_runway_m", "debt_funded_payout",
        "econ_roic", "roiic_3y", "defensive_ma", "archetype",
    ):
        st[k] = cur_rec.get(k)

    # Entry-relative deltas + calibrated P25 trajectory check
    if entry_rec:
        def _diff(k: str) -> Optional[float]:
            a, b = cur_rec.get(k), entry_rec.get(k)
            return (a - b) if (a is not None and b is not None) else None

        st["delta_gm_entry"] = _diff("gm_ttm")
        st["delta_om_entry"] = _diff("om_ttm")
        st["delta_pre_rnd_om_entry"] = _diff("pre_rnd_om_ttm")
        st["delta_fcf_entry"] = _diff("fcf_sbc_margin")
        st["delta_maint_fcf_entry"] = _diff("maint_fcf_margin")
        st["delta_roic_entry"] = _diff("econ_roic")
        st["delta_cal_cagr5"] = _diff("cal_cagr5_p50")
        st["delta_cal_m5"] = _diff("cal_m5_p50")
        st["delta_pace_entry"] = _diff("pace_now")

        iv0, iv1 = entry_rec.get(iv_key), cur_rec.get(iv_key)
        st["delta_cal_iv"] = (iv1 / iv0 - 1.0) if (iv0 is not None and iv1 is not None and iv0 > 0) else None

        # Interpolated calibrated P25 (bear) path from entry `t0` to current `period_end`
        try:
            yrs = max(0.0, (date.fromisoformat(cur_rec["period_end"][:10]) - date.fromisoformat(entry_rec["period_end"][:10])).days / 365.25)
        except Exception:
            yrs = 0.0
        rev0 = entry_rec.get("rev_ttm")
        rev1 = cur_rec.get("rev_ttm")
        g25 = entry_rec.get("cal_cagr5_p25")
        g50 = entry_rec.get("cal_cagr5_p50")
        m0 = entry_rec.get("fcf_sbc_margin")
        m1 = cur_rec.get("fcf_sbc_margin")
        m25 = entry_rec.get("cal_m5_p25")
        m50 = entry_rec.get("cal_m5_p50")
        mm0 = entry_rec.get("maint_fcf_margin")
        mm1 = cur_rec.get("maint_fcf_margin")

        rev_vs_p25 = m_vs_p25 = maint_vs_p25 = None
        below_bear_path = False
        below_bear_maint = False
        if yrs >= 0.20 and rev0 and rev0 > 0 and rev1 and rev1 > 0 and g25 is not None:
            exp_rev_p25 = rev0 * ((1.0 + g25) ** yrs)
            exp_rev_p50 = rev0 * ((1.0 + (g50 if g50 is not None else g25 + 0.04)) ** yrs)
            rev_vs_p25 = rev1 / exp_rev_p25 - 1.0
            rev_scale = max(abs(exp_rev_p50 - exp_rev_p25), 0.05 * exp_rev_p50, 1.0)
            score_rev = (rev1 - exp_rev_p25) / rev_scale

            frac = min(1.0, yrs / 5.0)
            if m0 is not None and m1 is not None and m25 is not None:
                exp_m_p25 = m0 + (m25 - m0) * frac
                exp_m_p50 = m0 + ((m50 if m50 is not None else m25 + 0.04) - m0) * frac
                m_vs_p25 = m1 - exp_m_p25
                m_scale = max(abs(exp_m_p50 - exp_m_p25), 0.025)
                score_m = (m1 - exp_m_p25) / m_scale
                below_bear_path = (rev1 < exp_rev_p25 and m1 < exp_m_p25) or ((score_rev + score_m) < -0.75)

            # CapEx-safe version: uses maintenance FCF-SBC margin so AI/expansion CapEx isn't misread!
            if mm0 is not None and mm1 is not None and m25 is not None:
                exp_mm_p25 = mm0 + (m25 - mm0) * frac
                maint_vs_p25 = mm1 - exp_mm_p25
                below_bear_maint = (rev1 < exp_rev_p25 and mm1 < exp_mm_p25) or (rev_vs_p25 <= -0.08 and maint_vs_p25 <= -0.02)

        st["yrs_held"] = yrs
        st["rev_vs_p25"] = rev_vs_p25
        st["m_vs_p25"] = m_vs_p25
        st["maint_vs_p25"] = maint_vs_p25
        st["below_bear_path"] = below_bear_path
        st["below_bear_maint"] = below_bear_maint
    return st


# ---------------------------------------------------------------------------
# 4. Signal-level empirical diagnostic (separating true deterioration vs dip)
# ---------------------------------------------------------------------------

SIGNAL_PROBES: List[Tuple[str, str, str, Callable[[Dict[str, Any]], bool]]] = [
    # (id, group, label, predicate(state))
    ("s2_broken", "FAST", "FAST S2 (calidad < mín. o mandato roto)", lambda s: bool(s.get("s2_broken"))),
    ("combined_below_75", "FAST", "FAST combined < 75", lambda s: bool(s.get("combined_below_75"))),
    ("delta_q_le_m15", "FAST", "Calidad FAST cae ≥ 15 pts desde entrada", lambda s: s.get("delta_q_entry") is not None and s["delta_q_entry"] <= -15.0),
    ("deep_reds_ge_2", "DEEP_OLD", "DEEP checklist ≥ 2 rojas críticas", lambda s: (s.get("deep_reds") or 0) >= 2),
    ("deep_reds_ge_1", "DEEP_OLD", "DEEP checklist ≥ 1 roja crítica", lambda s: (s.get("deep_reds") or 0) >= 1),

    ("below_bear_path", "CAL_DEEP", "Camino real < P25 calibrado (ingresos + margen)", lambda s: bool(s.get("below_bear_path"))),
    ("below_bear_maint", "CAL_DEEP", "Camino real < P25 calibrado (margen mantenim.)", lambda s: bool(s.get("below_bear_maint"))),
    ("cal_iv_drop_25", "CAL_DEEP", "Valor intrínseco calibrado cae ≥ 25 % vs entrada", lambda s: s.get("delta_cal_iv") is not None and s["delta_cal_iv"] <= -0.25),
    ("cal_iv_drop_35", "CAL_DEEP", "Valor intrínseco calibrado cae ≥ 35 % vs entrada", lambda s: s.get("delta_cal_iv") is not None and s["delta_cal_iv"] <= -0.35),
    ("cal_cagr5_cut_4", "CAL_DEEP", "CAGR 5a calibrado recortado ≥ 4 pts vs entrada", lambda s: s.get("delta_cal_cagr5") is not None and s["delta_cal_cagr5"] <= -0.04),
    ("cal_m5_cut_3", "CAL_DEEP", "Margen A5 calibrado recortado ≥ 3 pts vs entrada", lambda s: s.get("delta_cal_m5") is not None and s["delta_cal_m5"] <= -0.03),

    ("pace_2q_neg", "DEMANDA", "Ritmo limpio 2T YoY < 0 %", lambda s: s.get("pace_now") is not None and s["pace_now"] < 0.0),
    ("pace_2q_lt_5", "DEMANDA", "Ritmo limpio 2T YoY < +5 %", lambda s: s.get("pace_now") is not None and s["pace_now"] < 0.05),
    ("decel_vs_g3_10", "DEMANDA", "Frenazo fuerte: 2T YoY − CAGR 3a ≤ −10 pts", lambda s: s.get("decel_2q_vs_g3") is not None and s["decel_2q_vs_g3"] <= -0.10),
    ("lag_peers_5", "DEMANDA", "Crece ≥ 5 pts menos que sus pares económicos", lambda s: s.get("rev_vs_peer_g1") is not None and s["rev_vs_peer_g1"] <= -0.05),
    ("def_rev_lag_5", "DEMANDA", "Ingresos diferidos crecen ≥ 5 pts menos que ventas", lambda s: s.get("def_rev_spread") is not None and s["def_rev_spread"] <= -0.05),

    ("delta_gm_m2", "MARGEN", "Margen bruto cae ≥ 2 pts desde entrada", lambda s: s.get("delta_gm_entry") is not None and s["delta_gm_entry"] <= -0.02),
    ("gm_vs_3y_m2", "MARGEN", "Margen bruto cae ≥ 2 pts vs media 3a", lambda s: s.get("gm_vs_3y") is not None and s["gm_vs_3y"] <= -0.02),
    ("delta_om_m3", "MARGEN", "Margen operativo cae ≥ 3 pts desde entrada", lambda s: s.get("delta_om_entry") is not None and s["delta_om_entry"] <= -0.03),
    ("delta_pre_rnd_om_m4", "MARGEN", "Margen pre-I+D cae ≥ 4 pts desde entrada", lambda s: s.get("delta_pre_rnd_om_entry") is not None and s["delta_pre_rnd_om_entry"] <= -0.04),
    ("neg_op_lev", "MARGEN", "Apalancamiento operativo negativo (ventas ↑, OM ↓)", lambda s: (s.get("neg_op_lev") or 0.0) >= 1.0),
    ("delta_maint_fcf_m4", "MARGEN", "Margen mantenimiento FCF−SBC cae ≥ 4 pts vs entrada", lambda s: s.get("delta_maint_fcf_entry") is not None and s["delta_maint_fcf_entry"] <= -0.04),
    ("delta_roic_m5", "MARGEN", "ROIC económico cae ≥ 5 pts desde entrada", lambda s: s.get("delta_roic_entry") is not None and s["delta_roic_entry"] <= -0.05),
    ("roiic_lt_5", "MARGEN", "ROIIC 3a < 5 %", lambda s: s.get("roiic_3y") is not None and s["roiic_3y"] < 0.05),

    ("ocf_ebit_lt_06", "CAJA_RIESGO", "Conversión caja pobre (OCF / EBIT < 0,6×)", lambda s: s.get("ocf_to_ebit") is not None and s["ocf_to_ebit"] < 0.60),
    ("wc_bloat_10", "CAJA_RIESGO", "Atasco de circulante (cobros/inv ≥ +10 pts vs ventas)", lambda s: s.get("wc_bloat") is not None and s["wc_bloat"] >= 0.10),
    ("dilution_gt_5", "CAJA_RIESGO", "Dilución anual > 5 %", lambda s: s.get("dilution_yoy") is not None and s["dilution_yoy"] > 0.05),
    ("debt_ebit_gt_4", "CAJA_RIESGO", "Deuda neta / EBIT > 4× (o deuda con pérdidas)", lambda s: s.get("net_debt_to_ebit") is not None and s["net_debt_to_ebit"] > 4.0),
    ("debt_payout_gt_12", "CAJA_RIESGO", "Dividendo/recompra > 1,2× caja de mantenimiento", lambda s: s.get("debt_funded_payout") is not None and s["debt_funded_payout"] > 1.2),
    ("defensive_ma", "CAJA_RIESGO", "M&A fuerte (>10 % ventas) con frenazo orgánico", lambda s: (s.get("defensive_ma") or 0.0) >= 1.0),
]


def _deep_reds_for(ds: Dict[str, Any], sid: str, cik: str, fri: str) -> Optional[int]:
    dr = ds["deep_by_key"].get((sid, cik, fri))
    if dr is not None:
        return int(dr.get("critical_reds", 0))
    return None


def _passes_entry_veto(ds: Dict[str, Any], spec: Dict[str, Any], cik: str, fri: str) -> bool:
    dr = ds["deep_by_key"].get((spec["strategy_id"], cik, fri))
    if dr is None:
        return True
    if int(dr.get("critical_reds", 0)) > 1:
        return False
    veto = spec.get("entry_veto_any_red")
    if veto:
        red_names = set(dr.get("critical_red_names") or [])
        if any(v in red_names for v in veto):
            return False
    return True


def evaluate_signals_for_strategy(
    ds: Dict[str, Any],
    timelines: Dict[int, Tuple[List[str], List[Dict[str, Any]]]],
    skey: str,
) -> Dict[str, Any]:
    """Build holding-filing diagnostic panel across every qualifying entry of `skey` (up to 3y hold)."""
    spec = STRATEGY_SPECS[skey]
    scored = ds["scored"]
    sdata = scored["strategies"][skey]
    fridays = ds["study_fridays"]
    n_w = len(fridays)
    sma_off = ds["sma_offset"]
    px_weekly = ds["px_weekly"]
    spy_adj = ds["bench_adj"]["SPY"]
    pb_adj = ds["bench_adj"][spec["primary_benchmark"]]
    tickers = scored["tickers"]
    ciks = scored["ciks"]
    q_mat = sdata["quality"]
    c_mat = sdata["combined"]
    flags = sdata["flags"]
    candidates = sdata["candidates"]
    th = float(spec["threshold"])
    min_q = float(spec["min_quality"])
    iv_key = {0.09: "iv_9", 0.10: "iv_10", 0.11: "iv_11"}[spec["discount_rate"]]

    # Collect non-overlapping qualifying entries per company (cooldown >= 156w = 3y so events are independent)
    entries: List[Tuple[int, int]] = []
    last_entry_w: Dict[int, int] = {}
    for w in range(n_w - 52):  # need at least 1y forward horizon
        for cb, ci in candidates[w]:
            if cb < th:
                continue
            if ci in last_entry_w and w < last_entry_w[ci] + 156:
                continue
            if not _passes_entry_veto(ds, spec, ciks[ci], fridays[w]):
                continue
            arr = px_weekly.get(tickers[ci])
            if arr is None or not (math.isfinite(arr["adj"][sma_off + w]) and arr["adj"][sma_off + w] > 0):
                continue
            entries.append((ci, w))
            last_entry_w[ci] = w

    # Sample every new filing over weeks (w0+1 .. min(w0+156, n_w-1))
    obs: List[Dict[str, Any]] = []
    for ci, w0 in entries:
        tk = tickers[ci]
        cik = ciks[ci]
        arr = px_weekly[tk]["adj"]
        rec0 = _lookup_rec(timelines, ci, fridays[w0])
        q0 = _sf(q_mat[ci, w0])
        # Track first quarter S2 fires in this holding to compute signal lead-time!
        first_s2_w: Optional[int] = None
        first_hit_w: Dict[str, int] = {}
        entry_obs_indices: List[int] = []

        for w in range(w0 + 1, min(w0 + 157, n_w)):
            if not (int(flags[ci, w]) & 8):  # new filing week only
                continue
            p_now = float(arr[sma_off + w])
            if not (math.isfinite(p_now) and p_now > 0):
                continue
            rec_t = _lookup_rec(timelines, ci, fridays[w])
            fl = int(flags[ci, w])
            st = compute_filing_state(
                rec0, rec_t, q0, _sf(q_mat[ci, w]), bool(fl & 2), _sf(c_mat[ci, w]), min_q, iv_key
            )
            st["deep_reds"] = _deep_reds_for(ds, spec["strategy_id"], cik, fridays[w])

            # Forward excess returns from date `w`
            def _fwd_ex(horizon_w: int, bench: np.ndarray) -> Optional[float]:
                w2 = w + horizon_w
                if w2 >= n_w:
                    return None
                p2 = float(arr[sma_off + w2])
                b1, b2 = float(bench[w]), float(bench[w2])
                if not (math.isfinite(p2) and p2 > 0 and math.isfinite(b1) and b1 > 0 and math.isfinite(b2) and b2 > 0):
                    return None
                return (p2 / p_now - 1.0) - (b2 / b1 - 1.0)

            ex12 = _fwd_ex(52, spy_adj)
            ex36 = _fwd_ex(156, spy_adj)
            ex12_pb = _fwd_ex(52, pb_adj)

            # Forward fundamental deterioration: does operating margin or rev growth drop further in +1y?
            fwd_fund_bad = None
            if w + 52 < n_w and rec_t is not None:
                rec_f = _lookup_rec(timelines, ci, fridays[w + 52])
                if rec_f is not None and rec_t.get("om_ttm") is not None and rec_f.get("om_ttm") is not None:
                    d_om_f = rec_f["om_ttm"] - rec_t["om_ttm"]
                    g_f = rec_f.get("rev_ttm_yoy")
                    fwd_fund_bad = bool(d_om_f <= -0.025 or (g_f is not None and g_f < 0.0))

            if st["s2_broken"] and first_s2_w is None:
                first_s2_w = w
            for pid, _, _, pred in SIGNAL_PROBES:
                if pred(st) and pid not in first_hit_w:
                    first_hit_w[pid] = w

            obs.append({
                "ci": ci, "ticker": tk, "entry_w": w0, "w": w,
                "st": st, "ex12": ex12, "ex36": ex36, "ex12_pb": ex12_pb,
                "fwd_fund_bad": fwd_fund_bad,
            })
            entry_obs_indices.append(len(obs) - 1)

        # Attach lead-time metadata per entry
        for idx_o in entry_obs_indices:
            obs[idx_o]["_first_s2_w"] = first_s2_w
            obs[idx_o]["_first_hit_w"] = first_hit_w

    # Aggregate signal statistics
    n_obs = len(obs)
    base_ex12 = [o["ex12"] for o in obs if o["ex12"] is not None]
    base_ex36 = [o["ex36"] for o in obs if o["ex36"] is not None]
    base_med12 = float(np.median(base_ex12)) if base_ex12 else 0.0
    base_med36 = float(np.median(base_ex36)) if base_ex36 else 0.0

    rows_sig = []
    # Deduplicated per-entry lead time vs S2
    entry_map: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for o in obs:
        ek = (o["ci"], o["entry_w"])
        if ek not in entry_map:
            entry_map[ek] = {"s2": o["_first_s2_w"], "hits": o["_first_hit_w"]}

    for pid, grp, lbl, pred in SIGNAL_PROBES:
        hits = [o for o in obs if pred(o["st"])]
        n_h = len(hits)
        if n_h < 5:
            continue
        h12 = [o["ex12"] for o in hits if o["ex12"] is not None]
        h36 = [o["ex36"] for o in hits if o["ex36"] is not None]
        hf = [o["fwd_fund_bad"] for o in hits if o["fwd_fund_bad"] is not None]
        # Lead time in quarters vs S2 (positive = fires EARLIER than S2!)
        leads = [
            (em["s2"] - em["hits"][pid]) / 13.0
            for em in entry_map.values()
            if em["s2"] is not None and pid in em["hits"]
        ]
        rows_sig.append({
            "id": pid,
            "group": grp,
            "label": lbl,
            "n_hits": n_h,
            "trigger_pct": round(n_h / max(n_obs, 1), 4),
            "hit_underperf_12m": round(float(np.mean([x < 0 for x in h12])), 4) if h12 else None,
            "med_ex12_spy": round(float(np.median(h12)), 4) if h12 else None,
            "edge_12m_vs_hold": round(base_med12 - float(np.median(h12)), 4) if h12 else None,
            "hit_underperf_36m": round(float(np.mean([x < 0 for x in h36])), 4) if h36 else None,
            "med_ex36_spy": round(float(np.median(h36)), 4) if h36 else None,
            "false_pos_winner_36m": round(float(np.mean([x > 0.20 for x in h36])), 4) if h36 else None,
            "fwd_fund_bad_pct": round(float(np.mean(hf)), 4) if hf else None,
            "lead_q_vs_s2": round(float(np.median(leads)), 2) if leads else None,
        })

    rows_sig.sort(key=lambda r: (r["med_ex36_spy"] if r["med_ex36_spy"] is not None else 9.0))
    return {
        "n_entries": len(entries),
        "n_filing_obs": n_obs,
        "base_med_ex12_spy": round(base_med12, 4),
        "base_med_ex36_spy": round(base_med36, 4),
        "signals": rows_sig,
    }


# ---------------------------------------------------------------------------
# 5. Strategy-tailored deterioration exit rules (weekly portfolio backtest)
# ---------------------------------------------------------------------------

def _demand_break(st: Dict[str, Any], pace_max: float, peer_gap: float, decel_max: float) -> bool:
    p = st.get("pace_now")
    pv = st.get("rev_vs_peer_g1")
    dc = st.get("decel_2q_vs_g3")
    dr = st.get("def_rev_spread")
    return bool(
        (p is not None and p < pace_max)
        or (pv is not None and pv <= peer_gap)
        or (dc is not None and dc <= decel_max)
        or (dr is not None and dr <= -0.08)
    )


def _margin_cash_break(st: Dict[str, Any], gm_drop: float, maint_drop: float, roic_drop: float, pre_rnd_drop: Optional[float] = None) -> bool:
    dgm = st.get("delta_gm_entry")
    gm3 = st.get("gm_vs_3y")
    dmf = st.get("delta_maint_fcf_entry")
    dro = st.get("delta_roic_entry")
    dpr = st.get("delta_pre_rnd_om_entry")
    wc = st.get("wc_bloat")
    return bool(
        (dgm is not None and dgm <= gm_drop)
        or (gm3 is not None and gm3 <= gm_drop)
        or (dmf is not None and dmf <= maint_drop)
        or (dro is not None and dro <= roic_drop)
        or (pre_rnd_drop is not None and dpr is not None and dpr <= pre_rnd_drop)
        or (wc is not None and wc >= 0.12)
    )


def _small_fatal_survival(st: Dict[str, Any]) -> bool:
    rw = st.get("cash_runway_m")
    dil = st.get("dilution_yoy")
    deb = st.get("net_debt_to_ebit")
    return bool(
        (rw is not None and rw < 18.0)
        or (dil is not None and dil > 0.08)
        or (deb is not None and deb > 5.0)
    )


def _eval_rule_on_filing(rule_id: str, st: Dict[str, Any], streaks: Dict[str, int]) -> Optional[str]:
    """Evaluate a named deterioration rule at a new filing (or weekly for FAST baselines)."""
    def _bump(key: str, cond: bool) -> int:
        streaks[key] = (streaks.get(key, 0) + 1) if cond else 0
        return streaks[key]

    if rule_id == "BASE_NO_DET":
        return None
    if rule_id == "BASE_COMBINED75":
        return "deterioro_fast" if st["combined_below_75"] else None
    if rule_id == "BASE_S2":
        return "deterioro_calidad" if st["s2_broken"] else None
    if rule_id == "BASE_DEEP2R":
        return "deterioro_deep" if (st.get("deep_reds") or 0) >= 2 else None
    if rule_id == "BASE_DEEP1R3Q":
        return "deterioro_deep_1r3q" if _bump("deep1r", (st.get("deep_reds") or 0) >= 1) >= 3 else None

    # --- Smoothed FAST S2 ---
    if rule_id == "S2_2Q":
        return "s2_2q" if _bump("s2", st["s2_broken"]) >= 2 else None
    if rule_id == "S2_PEER_OR_MARGIN_GUARD":
        # S2 exits only if not merely a clean sector dip (must lag peers OR erode GM/maint margin)
        confirm = (
            (st.get("rev_vs_peer_g1") is not None and st["rev_vs_peer_g1"] <= -0.03)
            or (st.get("delta_gm_entry") is not None and st["delta_gm_entry"] <= -0.015)
            or (st.get("delta_maint_fcf_entry") is not None and st["delta_maint_fcf_entry"] <= -0.03)
            or (st.get("delta_roic_entry") is not None and st["delta_roic_entry"] <= -0.04)
        )
        return "s2_guarded" if (st["s2_broken"] and confirm) else None
    if rule_id == "QDROP_15_OR_S2_2Q":
        dq = st.get("delta_q_entry")
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        if dq is not None and dq <= -15.0:
            return "qdrop_15"
        return None

    # --- Calibrated DEEP forecast / IV rules ---
    if rule_id == "CAL_BEAR_1Q":
        return "cal_bear_1q" if bool(st.get("below_bear_path")) else None
    if rule_id == "CAL_BEAR_2Q":
        return "cal_bear_2q" if _bump("cbear", bool(st.get("below_bear_path"))) >= 2 else None
    if rule_id == "CAL_BEAR_MAINT_2Q":
        return "cal_bear_maint_2q" if _bump("cbearm", bool(st.get("below_bear_maint"))) >= 2 else None
    if rule_id == "CAL_IV_DROP_25":
        dv = st.get("delta_cal_iv")
        return "cal_iv_25" if (dv is not None and dv <= -0.25) else None
    if rule_id == "CAL_IV_DROP_35":
        dv = st.get("delta_cal_iv")
        return "cal_iv_35" if (dv is not None and dv <= -0.35) else None
    if rule_id == "CAL_IV_25_2Q":
        dv = st.get("delta_cal_iv")
        return "cal_iv_25_2q" if _bump("civ25", dv is not None and dv <= -0.25) >= 2 else None
    if rule_id == "CAL_REVISED_DOWN":
        dg = st.get("delta_cal_cagr5")
        dm = st.get("delta_cal_m5")
        return "cal_revised" if (dg is not None and dg <= -0.04 and dm is not None and dm <= -0.03) else None

    # --- Small Caps short-term agile models ---
    if rule_id == "SC_XCONF_AGILE_1Q":
        if _small_fatal_survival(st):
            return "sc_fatal_survival"
        dem = _demand_break(st, pace_max=0.08, peer_gap=-0.06, decel_max=-0.12)
        mar = _margin_cash_break(st, gm_drop=-0.02, maint_drop=-0.04, roic_drop=-0.05, pre_rnd_drop=-0.04)
        return "sc_xconf_1q" if (dem and mar) else None
    if rule_id == "SC_S2_OR_AGILE_XCONF":
        if st["s2_broken"]:
            return "deterioro_calidad"
        if _small_fatal_survival(st):
            return "sc_fatal_survival"
        dem = _demand_break(st, pace_max=0.06, peer_gap=-0.07, decel_max=-0.14)
        mar = _margin_cash_break(st, gm_drop=-0.025, maint_drop=-0.05, roic_drop=-0.06, pre_rnd_drop=-0.05)
        return "sc_xconf_early" if (dem and mar) else None
    if rule_id == "SC_S2_CONFIRMED_OR_FATAL":
        if _small_fatal_survival(st):
            return "sc_fatal_survival"
        if not st["s2_broken"]:
            return None
        conf = (
            bool(st.get("below_bear_path"))
            or (st.get("rev_vs_peer_g1") is not None and st["rev_vs_peer_g1"] <= -0.03)
            or (st.get("delta_gm_entry") is not None and st["delta_gm_entry"] <= -0.015)
            or (st.get("delta_pre_rnd_om_entry") is not None and st["delta_pre_rnd_om_entry"] <= -0.03)
            or (st.get("delta_cal_iv") is not None and st["delta_cal_iv"] <= -0.20)
        )
        return "sc_s2_confirmed" if conf else None
    if rule_id == "SC_S2_OR_CAL_BEAR_1Q":
        if st["s2_broken"]:
            return "deterioro_calidad"
        if bool(st.get("below_bear_path")):
            return "cal_bear_1q"
        return None
    if rule_id == "SC_S2_2Q_OR_FATAL_XCONF":
        if _small_fatal_survival(st):
            return "sc_fatal_survival"
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        dem = _demand_break(st, pace_max=0.05, peer_gap=-0.08, decel_max=-0.15)
        mar = _margin_cash_break(st, gm_drop=-0.025, maint_drop=-0.05, roic_drop=-0.06, pre_rnd_drop=-0.05)
        return "sc_xconf_1q" if (dem and mar) else None

    # --- Compounders medium-long term / CapEx-safe models ---
    if rule_id == "CMP_XCONF_1Q":
        dem = _demand_break(st, pace_max=0.05, peer_gap=-0.05, decel_max=-0.10) or bool(st.get("rev_vs_p25") is not None and st["rev_vs_p25"] <= -0.08)
        mar = _margin_cash_break(st, gm_drop=-0.02, maint_drop=-0.04, roic_drop=-0.05)
        return "cmp_xconf_1q" if (dem and mar) else None
    if rule_id == "CMP_XCONF_2Q":
        dem = _demand_break(st, pace_max=0.05, peer_gap=-0.05, decel_max=-0.10)
        mar = _margin_cash_break(st, gm_drop=-0.02, maint_drop=-0.04, roic_drop=-0.05)
        return "cmp_xconf_2q" if _bump("cx2", dem and mar) >= 2 else None
    if rule_id == "CMP_S2_2Q_OR_XCONF":
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        dem = _demand_break(st, pace_max=0.04, peer_gap=-0.06, decel_max=-0.12)
        mar = _margin_cash_break(st, gm_drop=-0.02, maint_drop=-0.04, roic_drop=-0.05)
        return "cmp_xconf_1q" if (dem and mar) else None
    if rule_id == "CMP_S2_AND_CAL_OR_XCONF":
        if not st["s2_broken"]:
            return None
        dem = _demand_break(st, pace_max=0.06, peer_gap=-0.04, decel_max=-0.08)
        mar = _margin_cash_break(st, gm_drop=-0.015, maint_drop=-0.03, roic_drop=-0.04)
        dv = st.get("delta_cal_iv")
        if (dem and mar) or bool(st.get("below_bear_maint")) or (dv is not None and dv <= -0.20):
            return "cmp_s2_confirmed"
        return None
    if rule_id == "CMP_HYBRID_CAL_XCONF":
        # Pure fundamental without binary S2: calibrated IV drop >= 30% OR CapEx-safe 2Q bear path OR fast cross-confirmation
        dv = st.get("delta_cal_iv")
        if dv is not None and dv <= -0.30:
            return "cal_iv_30"
        if _bump("cbm", bool(st.get("below_bear_maint"))) >= 2:
            return "cal_bear_maint_2q"
        dem = _demand_break(st, pace_max=0.04, peer_gap=-0.06, decel_max=-0.12)
        mar = _margin_cash_break(st, gm_drop=-0.02, maint_drop=-0.04, roic_drop=-0.05)
        return "cmp_xconf_1q" if (dem and mar) else None

    # --- Value Investing models (value-trap protection + valuation discipline) ---
    if rule_id == "VAL_XCONF_TRAP":
        trap_cash = (
            (st.get("delta_maint_fcf_entry") is not None and st["delta_maint_fcf_entry"] <= -0.04)
            or (st.get("delta_gm_entry") is not None and st["delta_gm_entry"] <= -0.02)
            or (st.get("delta_roic_entry") is not None and st["delta_roic_entry"] <= -0.04)
            or (st.get("ocf_to_ebit") is not None and st["ocf_to_ebit"] < 0.55)
        )
        trap_dem_bal = (
            (st.get("pace_now") is not None and st["pace_now"] < -0.05)
            or (st.get("rev_vs_peer_g1") is not None and st["rev_vs_peer_g1"] <= -0.05)
            or (st.get("net_debt_to_ebit") is not None and st["net_debt_to_ebit"] > 4.0)
            or (st.get("debt_funded_payout") is not None and st["debt_funded_payout"] > 1.2)
        )
        return "val_trap_xconf" if (trap_cash and trap_dem_bal) else None
    if rule_id == "VAL_COMB75_OR_TRAP":
        if st["combined_below_75"]:
            return "deterioro_fast"
        return _eval_rule_on_filing("VAL_XCONF_TRAP", st, streaks)
    if rule_id == "VAL_COMB70_OR_TRAP":
        if st["combined_below_70"]:
            return "combined_70"
        res = _eval_rule_on_filing("VAL_XCONF_TRAP", st, streaks)
        if res:
            return res
        dv = st.get("delta_cal_iv")
        return "cal_iv_25" if (dv is not None and dv <= -0.25) else None
    if rule_id == "VAL_COMB75_OR_IV25":
        if st["combined_below_75"]:
            return "deterioro_fast"
        dv = st.get("delta_cal_iv")
        return "cal_iv_25" if (dv is not None and dv <= -0.25) else None
    if rule_id == "VAL_S2_OR_TRAP":
        if st["s2_broken"]:
            return "deterioro_calidad"
        return _eval_rule_on_filing("VAL_XCONF_TRAP", st, streaks)

    # --- Pass 2: Small Caps ablations, sensitivity neighbors & high-precision M&A/M5 ---
    if rule_id == "SC_S2_OR_FATAL_ONLY":
        if st["s2_broken"]:
            return "deterioro_calidad"
        return "sc_fatal_survival" if _small_fatal_survival(st) else None
    if rule_id == "SC_S2_OR_XCONF_NO_FATAL":
        if st["s2_broken"]:
            return "deterioro_calidad"
        dem = _demand_break(st, pace_max=0.06, peer_gap=-0.07, decel_max=-0.14)
        mar = _margin_cash_break(st, gm_drop=-0.025, maint_drop=-0.05, roic_drop=-0.06, pre_rnd_drop=-0.05)
        return "sc_xconf_early" if (dem and mar) else None
    if rule_id == "SC_S2_OR_AGILE_TIGHT":
        if st["s2_broken"]:
            return "deterioro_calidad"
        if _small_fatal_survival(st):
            return "sc_fatal_survival"
        dem = _demand_break(st, pace_max=0.08, peer_gap=-0.06, decel_max=-0.12)
        mar = _margin_cash_break(st, gm_drop=-0.02, maint_drop=-0.04, roic_drop=-0.05, pre_rnd_drop=-0.04)
        return "sc_xconf_tight" if (dem and mar) else None
    if rule_id == "SC_S2_OR_AGILE_LOOSE":
        if st["s2_broken"]:
            return "deterioro_calidad"
        if _small_fatal_survival(st):
            return "sc_fatal_survival"
        dem = _demand_break(st, pace_max=0.04, peer_gap=-0.08, decel_max=-0.16)
        mar = _margin_cash_break(st, gm_drop=-0.03, maint_drop=-0.06, roic_drop=-0.07, pre_rnd_drop=-0.06)
        return "sc_xconf_loose" if (dem and mar) else None
    if rule_id == "SC_S2_OR_AGILE_PLUS_MA_M5":
        r = _eval_rule_on_filing("SC_S2_OR_AGILE_XCONF", st, streaks)
        if r:
            return r
        if (st.get("defensive_ma") or 0.0) >= 1.0:
            return "sc_defensive_ma"
        dm5 = st.get("delta_cal_m5")
        p = st.get("pace_now")
        if dm5 is not None and dm5 <= -0.04 and p is not None and p < 0.08:
            return "sc_m5_cut"
        return None
    if rule_id == "SC_XCONF_AGILE_PLUS_MA":
        r = _eval_rule_on_filing("SC_XCONF_AGILE_1Q", st, streaks)
        if r:
            return r
        if (st.get("defensive_ma") or 0.0) >= 1.0:
            return "sc_defensive_ma"
        dm5 = st.get("delta_cal_m5")
        p = st.get("pace_now")
        if dm5 is not None and dm5 <= -0.04 and p is not None and p < 0.08:
            return "sc_m5_cut"
        return None

    # --- Pass 2: Compounders sensitivity neighbors & cash/peer refinements ---
    if rule_id == "QDROP_12_OR_S2_2Q":
        dq = st.get("delta_q_entry")
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        return "qdrop_12" if (dq is not None and dq <= -12.0) else None
    if rule_id == "QDROP_18_OR_S2_2Q":
        dq = st.get("delta_q_entry")
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        return "qdrop_18" if (dq is not None and dq <= -18.0) else None
    if rule_id == "CMP_S2_2Q_OR_QDROP15_CASH":
        dq = st.get("delta_q_entry")
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        if dq is not None and dq <= -15.0:
            return "qdrop_15"
        ocf_e = st.get("ocf_to_ebit")
        pv = st.get("rev_vs_peer_g1")
        if ocf_e is not None and ocf_e < 0.60 and pv is not None and pv <= -0.05:
            return "cmp_cash_peer"
        return None
    if rule_id == "CMP_S2_GUARD_OR_QDROP15":
        dq = st.get("delta_q_entry")
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        if dq is not None and dq <= -15.0:
            return "qdrop_15"
        return _eval_rule_on_filing("S2_PEER_OR_MARGIN_GUARD", st, streaks)
    if rule_id == "CMP_S2_2Q_OR_DEM_CASH":
        if _bump("s2", st["s2_broken"]) >= 2:
            return "s2_2q"
        dem = _demand_break(st, pace_max=0.05, peer_gap=-0.05, decel_max=-0.10)
        ocf_e = st.get("ocf_to_ebit")
        dc5 = st.get("delta_cal_cagr5")
        if dem and ((ocf_e is not None and ocf_e < 0.60) or (dc5 is not None and dc5 <= -0.05)):
            return "cmp_dem_cash_cal"
        return None

    # --- Pass 2: Value Investing surgical high-precision checks ---
    if rule_id == "VAL_COMB75_OR_IV35":
        if st["combined_below_75"]:
            return "deterioro_fast"
        dv = st.get("delta_cal_iv")
        return "cal_iv_35" if (dv is not None and dv <= -0.35) else None
    if rule_id == "VAL_COMB75_OR_QDROP15":
        if st["combined_below_75"]:
            return "deterioro_fast"
        dq = st.get("delta_q_entry")
        return "qdrop_15" if (dq is not None and dq <= -15.0) else None
    if rule_id == "VAL_COMB75_OR_SEVERE":
        if st["combined_below_75"]:
            return "deterioro_fast"
        dq = st.get("delta_q_entry")
        dro = st.get("delta_roic_entry")
        if dq is not None and dq <= -15.0 and dro is not None and dro <= -0.05:
            return "val_severe_trap"
        return None
    if rule_id == "VAL_COMB72_OR_QDROP15_IV35":
        comb_v = st.get("cur_comb")
        if st["s2_broken"] or (comb_v is not None and comb_v < 72.0):
            return "combined_72"
        dq = st.get("delta_q_entry")
        dv = st.get("delta_cal_iv")
        if (dq is not None and dq <= -15.0) or (dv is not None and dv <= -0.35):
            return "val_qdrop_iv35"
        return None

    raise ValueError(f"Unknown rule_id: {rule_id}")


PASS2_RULE_MATRIX: Dict[str, List[Tuple[str, str]]] = {
    "value-investing": [
        ("BASE_COMBINED75", "Ref. actual: combined < 75"),
        ("VAL_COMB75_OR_IV35", "combined < 75 o valor intrínseco −35 %"),
        ("VAL_COMB75_OR_QDROP15", "combined < 75 o caída calidad ≥ 15 pts"),
        ("VAL_COMB75_OR_SEVERE", "combined < 75 o trampa severa (ΔQ≤−15 y ΔROIC≤−5)"),
        ("VAL_COMB72_OR_QDROP15_IV35", "combined < 72 o ΔQ≤−15 / IV −35 %"),
    ],
    "mid-large": [
        ("BASE_S2", "Ref. actual: FAST S2 (cal. < 60 o mandato)"),
        ("S2_2Q", "FAST S2 persistente (2T)"),
        ("S2_PEER_OR_MARGIN_GUARD", "FAST S2 filtrado (pares o margen)"),
        ("QDROP_12_OR_S2_2Q", "Sensibilidad: FAST S2 (2T) o ΔQ ≤ −12 pts"),
        ("QDROP_15_OR_S2_2Q", "Ganadora: FAST S2 (2T) o ΔQ ≤ −15 pts"),
        ("QDROP_18_OR_S2_2Q", "Sensibilidad: FAST S2 (2T) o ΔQ ≤ −18 pts"),
        ("CMP_S2_2Q_OR_QDROP15_CASH", "FAST S2 (2T) o ΔQ≤−15 o (OCF/EBIT<0,6 y pares)"),
        ("CMP_S2_GUARD_OR_QDROP15", "FAST S2 filtrado (1T) o S2 (2T) o ΔQ≤−15"),
        ("CMP_S2_2Q_OR_DEM_CASH", "FAST S2 (2T) o (Demanda y OCF/EBIT<0,6 / CAGR5 −5pts)"),
    ],
    "small": [
        ("BASE_S2", "Ref. actual: FAST S2 (cal. < 55 o mandato)"),
        ("SC_S2_OR_FATAL_ONLY", "Ablación: FAST S2 o solo solvencia/dilución/runway"),
        ("SC_S2_OR_XCONF_NO_FATAL", "Ablación: FAST S2 o solo doble conf. ágil (sin solv.)"),
        ("SC_S2_OR_AGILE_TIGHT", "Sensibilidad (estricta): S2 o doble conf. + solv."),
        ("SC_S2_OR_AGILE_XCONF", "Ganadora (media): S2 o doble conf. ágil + solv."),
        ("SC_S2_OR_AGILE_LOOSE", "Sensibilidad (laxa): S2 o doble conf. + solv."),
        ("SC_S2_OR_AGILE_PLUS_MA_M5", "S2 o doble conf. + solv. + M&A defensivo / M5 −4pts"),
        ("SC_XCONF_AGILE_1Q", "Pura corto plazo: doble conf. ágil + solv. (sin S2)"),
        ("SC_XCONF_AGILE_PLUS_MA", "Pura corto plazo + M&A defensivo / M5 −4pts"),
    ],
}


STRATEGY_RULE_MATRIX: Dict[str, List[Tuple[str, str]]] = {
    "value-investing": [
        ("BASE_COMBINED75", "Ref. actual: combined < 75"),
        ("BASE_S2", "FAST S2 (calidad < 70 o mandato)"),
        ("BASE_DEEP2R", "DEEP checklist ≥ 2 rojas"),
        ("BASE_NO_DET", "Control: sin salida por deterioro"),
        ("S2_2Q", "FAST S2 persistente (2 trimestres)"),
        ("CAL_BEAR_MAINT_2Q", "Calibrado: camino < P25 mantenim. (2T)"),
        ("CAL_IV_DROP_25", "Calibrado: valor intrínseco −25 % vs entrada"),
        ("CAL_IV_DROP_35", "Calibrado: valor intrínseco −35 % vs entrada"),
        ("VAL_XCONF_TRAP", "Trampa de valor (doble confirmación rápida)"),
        ("VAL_S2_OR_TRAP", "FAST S2 o trampa de valor rápida"),
        ("VAL_COMB75_OR_TRAP", "combined < 75 o trampa de valor rápida"),
        ("VAL_COMB75_OR_IV25", "combined < 75 o valor intrínseco −25 %"),
        ("VAL_COMB70_OR_TRAP", "combined < 70 o trampa / IV −25 %"),
    ],
    "mid-large": [
        ("BASE_S2", "Ref. actual: FAST S2 (cal. < 60 o mandato)"),
        ("BASE_COMBINED75", "FAST combined < 75"),
        ("BASE_DEEP2R", "DEEP checklist ≥ 2 rojas"),
        ("BASE_NO_DET", "Control: sin salida por deterioro"),
        ("S2_2Q", "FAST S2 persistente (2 trimestres)"),
        ("S2_PEER_OR_MARGIN_GUARD", "FAST S2 filtrado (pares o margen bruto/mant.)"),
        ("QDROP_15_OR_S2_2Q", "FAST S2 (2T) o caída calidad ≥ 15 pts"),
        ("CAL_BEAR_MAINT_2Q", "Calibrado: camino < P25 mantenim. (2T)"),
        ("CAL_IV_DROP_25", "Calibrado: valor intrínseco −25 % vs entrada"),
        ("CAL_IV_DROP_35", "Calibrado: valor intrínseco −35 % vs entrada"),
        ("CAL_REVISED_DOWN", "Calibrado: recorte CAGR5 −4pts y M5 −3pts"),
        ("CMP_XCONF_1Q", "Doble confirmación rápida CapEx-safe (1T)"),
        ("CMP_XCONF_2Q", "Doble confirmación rápida CapEx-safe (2T)"),
        ("CMP_S2_2Q_OR_XCONF", "FAST S2 (2T) o doble confirmación rápida"),
        ("CMP_S2_AND_CAL_OR_XCONF", "FAST S2 confirmado por IV/camino o doble conf."),
        ("CMP_HYBRID_CAL_XCONF", "Híbrido puro (IV −30 % / P25 2T / doble conf.)"),
    ],
    "small": [
        ("BASE_S2", "Ref. actual: FAST S2 (cal. < 55 o mandato)"),
        ("BASE_COMBINED75", "FAST combined < 75"),
        ("BASE_DEEP2R", "DEEP checklist ≥ 2 rojas"),
        ("BASE_DEEP1R3Q", "DEEP checklist 1 roja × 3T"),
        ("BASE_NO_DET", "Control: sin salida por deterioro"),
        ("S2_2Q", "FAST S2 persistente (2 trimestres)"),
        ("QDROP_15_OR_S2_2Q", "FAST S2 (2T) o caída calidad ≥ 15 pts"),
        ("CAL_BEAR_1Q", "Calibrado: camino < P25 (1T ágil)"),
        ("CAL_BEAR_2Q", "Calibrado: camino < P25 (2T)"),
        ("CAL_IV_DROP_25", "Calibrado: valor intrínseco −25 % vs entrada"),
        ("CAL_IV_DROP_35", "Calibrado: valor intrínseco −35 % vs entrada"),
        ("SC_XCONF_AGILE_1Q", "Corto plazo: doble conf. ágil (1T) + solvencia"),
        ("SC_S2_OR_AGILE_XCONF", "FAST S2 o doble conf. ágil / solvencia (1T)"),
        ("SC_S2_CONFIRMED_OR_FATAL", "FAST S2 confirmado (pares/GM/P25/IV) + solv."),
        ("SC_S2_OR_CAL_BEAR_1Q", "FAST S2 o camino < P25 calibrado (1T)"),
        ("SC_S2_2Q_OR_FATAL_XCONF", "FAST S2 (2T) o doble conf. ágil / solvencia"),
    ],
}


def simulate_exit_rule(
    ds: Dict[str, Any],
    timelines: Dict[int, Tuple[List[str], List[Dict[str, Any]]]],
    skey: str,
    rule_id: str,
    cash_adj: np.ndarray,
) -> Dict[str, Any]:
    """Run one realistic weekly portfolio simulation holding entry & overextension strictly constant."""
    cfg = ds["cfg"]
    spec = STRATEGY_SPECS[skey]
    fridays = ds["study_fridays"]
    n_w = len(fridays)
    sma_off = ds["sma_offset"]
    scored = ds["scored"]
    sdata = scored["strategies"][skey]
    tickers = scored["tickers"]
    ciks = scored["ciks"]
    names = scored["names"]
    px_weekly = ds["px_weekly"]

    q_mat = sdata["quality"]
    v_mat = sdata["valuation"]
    v_ov_mat = sdata["valuation_profitable"] if spec["val_basis"] == "profitable" else v_mat
    c_mat = sdata["combined"]
    flags = sdata["flags"]
    candidates = sdata["candidates"]

    th = float(spec["threshold"])
    min_q = float(spec["min_quality"])
    val_exp = float(spec["val_expensive_below"])
    eff_sma = int(spec["sma_weeks"])
    cost = float(spec["cost_bps"]) / 10000.0
    iv_key = {0.09: "iv_9", 0.10: "iv_10", 0.11: "iv_11"}[spec["discount_rate"]]
    sid = spec["strategy_id"]

    pos_size = float(cfg["portfolio"]["position_size"])
    max_pos = int(cfg["portfolio"]["max_positions"])
    max_new = int(cfg["entry"]["max_new_per_week"])
    cooldown_w = int(cfg["exit"]["cooldown_weeks"])

    cash_s = cash_adj.astype(float).copy()
    for w in range(n_w):
        if not (math.isfinite(cash_s[w]) and cash_s[w] > 0):
            cash_s[w] = cash_s[w - 1] if w > 0 else 1.0

    cash_units = 1.0 / cash_s[0]
    positions: Dict[int, Dict[str, Any]] = {}
    cooldown_until: Dict[int, int] = {}
    trades: List[Dict[str, Any]] = []
    nav_arr = np.empty(n_w, dtype=float)
    cash_wt_arr = np.empty(n_w, dtype=float)
    exit_reasons: Dict[str, int] = {}
    buy_vol = sell_vol = 0.0

    # Baseline FAST rules check every week (exactly matching `compare.py`); filing-driven rules check on new filings!
    weekly_check_rules = {"BASE_COMBINED75", "BASE_S2"}
    weekly_comb_hybrids = {
        "VAL_COMB75_OR_TRAP": 75.0,
        "VAL_COMB75_OR_IV25": 75.0,
        "VAL_COMB70_OR_TRAP": 70.0,
        "VAL_COMB75_OR_IV35": 75.0,
        "VAL_COMB75_OR_QDROP15": 75.0,
        "VAL_COMB75_OR_SEVERE": 75.0,
        "VAL_COMB72_OR_QDROP15_IV35": 72.0,
    }

    for w in range(n_w):
        fri = fridays[w]
        cp = cash_s[w]
        to_exit: List[Tuple[int, str]] = []

        for ci, pos in positions.items():
            arr = px_weekly[tickers[ci]]
            adj_w = float(arr["adj"][sma_off + w])
            if math.isfinite(adj_w) and adj_w > 0:
                pos["last_adj"] = adj_w
                pos["missing_streak"] = 0
            else:
                pos["missing_streak"] += 1
                if pos["missing_streak"] > 8:
                    to_exit.append((ci, "sin_precio"))
                    continue
            if w <= pos["entry_week"]:
                continue

            fl = int(flags[ci, w])
            passed = bool(fl & 2)
            new_filing = bool(fl & 8)
            qs = _sf(q_mat[ci, w])
            vs_ov = float(v_ov_mat[ci, w])
            cs = _sf(c_mat[ci, w])
            reason: Optional[str] = None

            # 1. Fundamental deterioration rule
            if rule_id in weekly_check_rules:
                st = {
                    "s2_broken": (not passed) or (qs is None) or (qs < min_q),
                    "combined_below_75": (not passed) or (cs is None) or (cs < 75.0),
                }
                reason = _eval_rule_on_filing(rule_id, st, pos["streaks"])
            elif rule_id in weekly_comb_hybrids and not new_filing:
                # Price-sensitive combined portion still evaluated weekly just like baseline
                lim_c = weekly_comb_hybrids[rule_id]
                if (not passed) or (cs is None) or (cs < lim_c):
                    reason = "deterioro_fast" if lim_c == 75.0 else f"combined_{int(lim_c)}"
            elif new_filing:
                cur_rec = _lookup_rec(timelines, ci, fri)
                st = compute_filing_state(pos["entry_rec"], cur_rec, pos["entry_quality"], qs, passed, cs, min_q, iv_key)
                st["deep_reds"] = _deep_reds_for(ds, sid, ciks[ci], fri)
                reason = _eval_rule_on_filing(rule_id, st, pos["streaks"])

            # For hybrid Value rules on a filing week, evaluate full state
            if reason is None and new_filing and rule_id in weekly_comb_hybrids:
                cur_rec = _lookup_rec(timelines, ci, fri)
                st = compute_filing_state(pos["entry_rec"], cur_rec, pos["entry_quality"], qs, passed, cs, min_q, iv_key)
                reason = _eval_rule_on_filing(rule_id, st, pos["streaks"])

            # 2. Constant overextension rule ("two keys", untouched across all variants!)
            if reason is None and val_exp > 0 and math.isfinite(vs_ov) and vs_ov < val_exp:
                cl_w = float(arr["close"][sma_off + w])
                sm_w = float(arr["smas"][eff_sma][sma_off + w])
                if math.isfinite(cl_w) and math.isfinite(sm_w) and cl_w < sm_w:
                    reason = f"dos_llaves_precio_{eff_sma}s"

            if reason is not None:
                to_exit.append((ci, reason))

        for ci, reason in to_exit:
            pos = positions.pop(ci)
            exit_adj = pos["last_adj"]
            gross_val = pos["units"] * exit_adj
            proceeds = gross_val * (1.0 - cost)
            cash_units += proceeds / cp
            sell_vol += gross_val
            cooldown_until[ci] = w + cooldown_w
            exit_reasons[reason] = exit_reasons.get(reason, 0) + 1
            gross_ret = exit_adj / pos["entry_adj"] - 1.0
            net_ret = (1.0 + gross_ret) * (1.0 - cost) ** 2 - 1.0
            trades.append({
                "ticker": tickers[ci], "cik": ciks[ci], "name": names[ci], "delisted": False,
                "entry_week": pos["entry_week"], "entry_date": pos["entry_date"],
                "exit_week": w, "exit_date": fri, "hold_weeks": w - pos["entry_week"],
                "gross_return": float(gross_ret), "net_return": float(net_ret),
                "exit_reason": reason, "open": False,
            })

        # Entries (identical across every rule!)
        if len(positions) < max_pos and w < n_w - 1:
            stock_val = sum(p["units"] * p["last_adj"] for p in positions.values())
            cash_val = cash_units * cp
            nav_now = cash_val + stock_val
            pool = [(cb, ci) for cb, ci in candidates[w] if cb >= th]
            if pool:
                pool.sort(key=lambda x: (-x[0], tickers[x[1]]))
                entered = 0
                for cb, ci in pool:
                    if entered >= max_new or len(positions) >= max_pos:
                        break
                    cash_val = cash_units * cp
                    if cash_val < 0.01 * nav_now:
                        break
                    if ci in positions or w < cooldown_until.get(ci, -1):
                        continue
                    arr = px_weekly.get(tickers[ci])
                    if arr is None:
                        continue
                    adj_w = float(arr["adj"][sma_off + w])
                    if not (math.isfinite(adj_w) and adj_w > 0):
                        continue
                    if not _passes_entry_veto(ds, spec, ciks[ci], fri):
                        continue
                    alloc = min(nav_now * pos_size, cash_val)
                    invested = alloc * (1.0 - cost)
                    cash_units -= alloc / cp
                    buy_vol += alloc
                    entered += 1
                    positions[ci] = {
                        "units": invested / adj_w,
                        "entry_adj": adj_w,
                        "last_adj": adj_w,
                        "missing_streak": 0,
                        "entry_week": w,
                        "entry_date": fri,
                        "entry_quality": _sf(q_mat[ci, w]),
                        "entry_rec": _lookup_rec(timelines, ci, fri),
                        "streaks": {},
                    }

        stock_val = sum(p["units"] * p["last_adj"] for p in positions.values())
        cash_val = cash_units * cp
        nav = cash_val + stock_val
        nav_arr[w] = nav
        cash_wt_arr[w] = (cash_val / nav) if nav > 0 else 1.0

    # Mark open trades at study end
    for ci, pos in positions.items():
        gross_ret = pos["last_adj"] / pos["entry_adj"] - 1.0
        net_ret = (1.0 + gross_ret) * (1.0 - cost) - 1.0
        trades.append({
            "ticker": tickers[ci], "cik": ciks[ci], "name": names[ci], "delisted": False,
            "entry_week": pos["entry_week"], "entry_date": pos["entry_date"],
            "exit_week": n_w - 1, "exit_date": fridays[-1], "hold_weeks": (n_w - 1) - pos["entry_week"],
            "gross_return": float(gross_ret), "net_return": float(net_ret),
            "exit_reason": "abierta_al_cierre", "open": True,
        })

    yrs = CMP._years_span(fridays[0], fridays[-1])
    avg_nav = float(np.mean(nav_arr))
    turnover = (0.5 * (buy_vol + sell_vol) / avg_nav / yrs) if (avg_nav > 0 and yrs > 0) else 0.0
    hold_y = [t["hold_weeks"] / 52.0 for t in trades]
    return {
        "nav": nav_arr,
        "trades": trades,
        "avg_cash_pct": float(np.mean(cash_wt_arr)),
        "turnover": turnover,
        "avg_hold_y": float(np.mean(hold_y)) if hold_y else 0.0,
        "med_hold_y": float(np.median(hold_y)) if hold_y else 0.0,
        "exit_reasons": exit_reasons,
    }


def _deterioration_post_exit(trades: List[Dict[str, Any]], ds: Dict[str, Any], spy_adj: np.ndarray, horizon_w: int) -> Dict[str, Any]:
    """Post-exit audit specifically for fundamental deterioration exits (excluding overextension)."""
    det_trades = [
        t for t in trades
        if not t.get("open") and not str(t.get("exit_reason") or "").startswith("dos_llaves")
        and t.get("exit_reason") not in ("sin_precio", "abierta_al_cierre")
    ]
    return CMP._post_exit_audit(det_trades, ds, spy_adj, horizon_w)


def _fmt_pct(v: Optional[float], sign: bool = False) -> str:
    if v is None or not math.isfinite(v):
        return "—"
    s = f"{v * 100:+.1f} %" if sign else f"{v * 100:.1f} %"
    return s.replace(".", ",")


def _trade_diff_examples(
    base_trades: List[Dict[str, Any]],
    cand_trades: List[Dict[str, Any]],
    top_n: int = 5,
) -> Dict[str, List[Dict[str, Any]]]:
    """Compare matched entries `(ticker, entry_date)` between baseline and candidate exit rule."""
    bmap = {(t["ticker"], t["entry_date"]): t for t in base_trades}
    diffs = []
    for ct in cand_trades:
        bt = bmap.get((ct["ticker"], ct["entry_date"]))
        if bt is None or bt["exit_date"] == ct["exit_date"]:
            continue
        delta = float(ct["net_return"]) - float(bt["net_return"])
        if abs(delta) < 0.03:
            continue
        diffs.append({
            "ticker": ct["ticker"],
            "entry_date": ct["entry_date"],
            "base_exit": bt["exit_date"],
            "base_reason": bt["exit_reason"],
            "base_ret": round(float(bt["net_return"]), 4),
            "cand_exit": ct["exit_date"],
            "cand_reason": ct["exit_reason"],
            "cand_ret": round(float(ct["net_return"]), 4),
            "delta_ret": round(delta, 4),
        })
    diffs.sort(key=lambda x: -x["delta_ret"])
    return {
        "best_gains": [d for d in diffs if d["delta_ret"] > 0][:top_n],
        "worst_losses": list(reversed([d for d in diffs if d["delta_ret"] < 0][-top_n:])),
    }


def _render_matrix_table(rows: List[Dict[str, Any]], pb: str, baseline_id: str) -> List[str]:
    out = [
        f"| Regla | A1 CAGR | α SPY | α `{pb}` | α 12–18 | α 19–26 | A2 CAGR | Max DD | Sharpe | Liq. | Rot. | Estancia | Ops | PME SPY (sin T3) | Acierto det. 12m / 36m |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        d12 = row["det_exit_12m"]
        d36 = row["det_exit_36m"]
        ac12 = f"{_fmt_pct(d12.get('good_pct'))} ({d12.get('n', 0)})" if d12.get("n") else "—"
        ac36 = f"{_fmt_pct(d36.get('good_pct'))} ({d36.get('n', 0)}, >50%:{d36.get('missed_gt50', 0)})" if d36.get("n") else "—"
        pme_s = f"{row['pme_spy']:.2f} ({row['pme_no_top3']:.2f})".replace(".", ",") if (row["pme_spy"] and row["pme_no_top3"]) else "—"
        sh_s = f"{row['sharpe']:.2f}".replace(".", ",") if row["sharpe"] is not None else "—"
        est_s = f"{row['avg_hold_y']:.1f}a".replace(".", ",")
        bold = "**" if row["id"] == baseline_id else ""
        out.append(
            f"| {bold}{row['label']}{bold} | **{ _fmt_pct(row['a1_cagr']) }** | {_fmt_pct(row['a1_alpha_spy'], True)} | "
            f"{_fmt_pct(row['a1_alpha_primary'], True)} | {_fmt_pct(row['a1_alpha_12_18'], True)} | "
            f"{_fmt_pct(row['a1_alpha_19_26'], True)} | {_fmt_pct(row['a2_cagr'])} | {_fmt_pct(row['max_dd'])} | "
            f"{sh_s} | {_fmt_pct(row['avg_cash_pct'])} | {_fmt_pct(row['turnover'])} | {est_s} | {row['n_trades']} | "
            f"{pme_s} | {ac12} / {ac36} |"
        )
    return out


def _render_report(results: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# Estudio empírico de salidas por deterioro fundamental (3B.2)",
        "",
        f"**Fecha:** {results['meta']['generated_at'][:10]} · **Periodo:** `{results['meta']['start_date']}` → `{results['meta']['end_date']}` ({results['meta']['years']} años) · **Caché FAST reutilizada:** `{results['meta']['cache_tag']}`",
        "",
        "> **Diseño metodológico:** todas las variantes usan **exactamente la misma entrada** (umbral FAST + veto DEEP sin LLM) y **exactamente la misma salida técnica por sobreextensión** (`vProf` + media semanal). Lo único que cambia es la regla de **salida por deterioro fundamental**, 100 % mecánica (sin LLM) y sin usar precios futuros. Nota de calibración: los coeficientes de `growth_model.json v1.1.0` se ajustaron sobre 2011–2024; por eso se auditan siempre las dos mitades (`2012–2018` y `2019–2026`) para controlar sobreajuste.",
        "",
    ]

    for skey, sres in results["strategies"].items():
        sp = STRATEGY_SPECS[skey]
        sig = sres["signal_diagnostics"]
        lines += [
            f"---",
            f"## {sp['label']} (`{skey}` ≥ {int(sp['threshold'])}, sobreextensión fija: `vProf<{int(sp['val_expensive_below'])} SMA{sp['sma_weeks']}s`)",
            "",
            f"### 1. Poder predictivo individual de las señales ({sig['n_entries']} entradas independientes, {sig['n_filing_obs']} trimestres en cartera)",
            f"Referencia media al mantener sin salir: exceso mediano vs SPY **{_fmt_pct(sig['base_med_ex12_spy'], True)}** (12m) / **{_fmt_pct(sig['base_med_ex36_spy'], True)}** (36m).",
            "",
            "| Grupo | Señal | Disparos (%) | Acierto <SPY 12m | Exceso med. 12m | Acierto <SPY 36m | Exceso med. 36m | Falso pos. (>+20 % 36m) | Det. fund. +1a | Adelanto vs S2 (T) |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for r in sig["signals"]:
            lead = f"{r['lead_q_vs_s2']:+.1f}".replace(".", ",") if r["lead_q_vs_s2"] is not None else "—"
            lines.append(
                f"| `{r['group']}` | {r['label']} | {r['n_hits']} ({_fmt_pct(r['trigger_pct'])}) | "
                f"{_fmt_pct(r['hit_underperf_12m'])} | {_fmt_pct(r['med_ex12_spy'], True)} | "
                f"{_fmt_pct(r['hit_underperf_36m'])} | {_fmt_pct(r['med_ex36_spy'], True)} | "
                f"{_fmt_pct(r['false_pos_winner_36m'])} | {_fmt_pct(r['fwd_fund_bad_pct'])} | {lead} |"
            )

        lines += ["", "### 2. Primera pasada — Comparativa amplia de reglas de salida (2012–2026)", ""]
        lines += _render_matrix_table(sres["portfolio_matrix"], sp["primary_benchmark"], sp["baseline_rule"])

        if sres.get("pass2_matrix"):
            lines += ["", "### 3. Segunda pasada — Ablaciones, sensibilidad de umbrales y refinamiento", ""]
            lines += _render_matrix_table(sres["pass2_matrix"], sp["primary_benchmark"], sp["baseline_rule"])

        td = sres.get("trade_attribution") or {}
        if td and (td.get("best_gains") or td.get("worst_losses")):
            lines += ["", f"### 4. Casos reales diferenciales (`{td.get('candidate_id')}` frente a `{sp['baseline_rule']}`)", ""]
            if td.get("best_gains"):
                lines.append("**Mayores mejoras (evita caída o aguanta ganador):**")
                for d in td["best_gains"]:
                    lines.append(
                        f"- **{d['ticker']}** (ent. `{d['entry_date']}`): ref. sale `{d['base_exit']}` ({d['base_reason']}, {_fmt_pct(d['base_ret'], True)}) → "
                        f"nueva `{d['cand_exit']}` ({d['cand_reason']}, **{_fmt_pct(d['cand_ret'], True)}**, dif. **{_fmt_pct(d['delta_ret'], True)}**)"
                    )
            if td.get("worst_losses"):
                lines.append("\n**Mayores costes (salió peor que la referencia):**")
                for d in td["worst_losses"]:
                    lines.append(
                        f"- **{d['ticker']}** (ent. `{d['entry_date']}`): ref. sale `{d['base_exit']}` ({d['base_reason']}, {_fmt_pct(d['base_ret'], True)}) → "
                        f"nueva `{d['cand_exit']}` ({d['cand_reason']}, **{_fmt_pct(d['cand_ret'], True)}**, dif. **{_fmt_pct(d['delta_ret'], True)}**)"
                    )
        lines.append("")

    return "\n".join(lines)


def _eval_rule_row(
    ds: Dict[str, Any],
    timelines: Dict[int, Tuple[List[str], List[Dict[str, Any]]]],
    skey: str,
    rule_id: str,
    rule_lbl: str,
    rf_adj: np.ndarray,
    spy_adj: np.ndarray,
    b_keys: List[str],
    pb: str,
    stress_yrs: List[int],
    top_k: int,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    fridays = ds["study_fridays"]
    bench_adj = ds["bench_adj"]
    r1 = simulate_exit_rule(ds, timelines, skey, rule_id, rf_adj)
    r2 = simulate_exit_rule(ds, timelines, skey, rule_id, spy_adj)
    m1 = CMP.equity_metrics(r1["nav"], fridays, bench_adj, rf_adj, b_keys, [], stress_yrs)
    m2 = CMP.equity_metrics(r2["nav"], fridays, bench_adj, rf_adj, ["SPY"], [], [])
    pm = CMP._pme_block(r1["trades"], bench_adj, b_keys, top_k=top_k)
    pme_spy = ((pm.get("benchmarks") or {}).get("SPY") or {}).get("pme")
    pme_no3 = (((pm.get("top_k_excluded") or {}).get("benchmarks") or {}).get("SPY") or {}).get("pme")
    row = {
        "id": rule_id,
        "label": rule_lbl,
        "a1_cagr": round(float(m1["cagr"]), 4),
        "a1_alpha_spy": round(float(m1["alpha"]["SPY"]), 4) if m1["alpha"].get("SPY") is not None else None,
        "a1_alpha_primary": round(float(m1["alpha"][pb]), 4) if m1["alpha"].get(pb) is not None else None,
        "a1_alpha_12_18": round(float(CMP._subperiod_alpha(r1["nav"], fridays, spy_adj, "2012-01-01", "2018-12-31")), 4),
        "a1_alpha_19_26": round(float(CMP._subperiod_alpha(r1["nav"], fridays, spy_adj, "2019-01-01", fridays[-1])), 4),
        "a2_cagr": round(float(m2["cagr"]), 4),
        "max_dd": round(float(m1["max_drawdown"]), 4),
        "sharpe": round(float(m1["sharpe"]), 3) if m1["sharpe"] is not None else None,
        "avg_cash_pct": round(float(r1["avg_cash_pct"]), 4),
        "turnover": round(float(r1["turnover"]), 4),
        "avg_hold_y": round(float(r1["avg_hold_y"]), 2),
        "n_trades": pm["n_trades"],
        "pme_spy": round(float(pme_spy), 3) if pme_spy is not None else None,
        "pme_no_top3": round(float(pme_no3), 3) if pme_no3 is not None else None,
        "exit_reasons": r1["exit_reasons"],
        "det_exit_12m": _deterioration_post_exit(r1["trades"], ds, spy_adj, 52),
        "det_exit_36m": _deterioration_post_exit(r1["trades"], ds, spy_adj, 156),
    }
    return row, r1["trades"]


def run(rebuild: bool = False, workers: int = 6, cache_tag: Optional[str] = None) -> Tuple[Path, Path]:
    """Execute the full empirical deterioration-exit study (Pass 1 + Pass 2) and write reports."""
    ds = _load_base_dataset(cache_tag=cache_tag)
    timelines = load_or_build_timelines(ds, rebuild=rebuild, workers=workers)
    fridays = ds["study_fridays"]
    bench_adj = ds["bench_adj"]
    spy_adj = bench_adj["SPY"]
    rf_adj = bench_adj[ds["cfg"]["benchmarks"]["cash_etf"]]
    stress_yrs = list(ds["cfg"]["portfolio"]["stress_years"])
    top_k = int(ds["cfg"]["portfolio"]["top_dependency_k"])

    focus_cand = {
        "value-investing": "VAL_COMB75_OR_SEVERE",
        "mid-large": "QDROP_15_OR_S2_2Q",
        "small": "SC_S2_OR_AGILE_XCONF",
    }

    strat_out: Dict[str, Any] = {}
    for skey, spec in STRATEGY_SPECS.items():
        logger.info("Running deterioration exit study for %s...", skey)
        sig_diag = evaluate_signals_for_strategy(ds, timelines, skey)
        pb = spec["primary_benchmark"]
        b_keys = ["SPY", pb]

        trades_cache: Dict[str, List[Dict[str, Any]]] = {}
        matrix_rows: List[Dict[str, Any]] = []
        for rule_id, rule_lbl in STRATEGY_RULE_MATRIX[skey]:
            row, tr = _eval_rule_row(ds, timelines, skey, rule_id, rule_lbl, rf_adj, spy_adj, b_keys, pb, stress_yrs, top_k)
            matrix_rows.append(row)
            trades_cache[rule_id] = tr

        pass2_rows: List[Dict[str, Any]] = []
        for rule_id, rule_lbl in PASS2_RULE_MATRIX[skey]:
            row, tr = _eval_rule_row(ds, timelines, skey, rule_id, rule_lbl, rf_adj, spy_adj, b_keys, pb, stress_yrs, top_k)
            pass2_rows.append(row)
            trades_cache[rule_id] = tr

        fc = focus_cand[skey]
        base_id = spec["baseline_rule"]
        td = _trade_diff_examples(trades_cache.get(base_id, []), trades_cache.get(fc, []), top_n=5)
        td["candidate_id"] = fc

        strat_out[skey] = {
            "signal_diagnostics": sig_diag,
            "portfolio_matrix": matrix_rows,
            "pass2_matrix": pass2_rows,
            "trade_attribution": td,
        }

    results = {
        "meta": {
            "study_id": "exit_deterioration",
            "version": "1.1.0",
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "cache_tag": ds["tag"],
            "start_date": fridays[0],
            "end_date": fridays[-1],
            "years": round(CMP._years_span(fridays[0], fridays[-1]), 2),
            "growth_model_version": GM.load_config()["version"],
        },
        "strategies": strat_out,
    }
    out = _out_dir()
    md_p = out / "report.md"
    json_p = out / "results.json"
    json_p.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    md_p.write_text(_render_report(results), encoding="utf-8")
    return md_p, json_p
