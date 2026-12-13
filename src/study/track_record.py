"""Track record data loaders for Fase 7 (`/track-record`):

1. Historical strategy comparison (`2012-2026`) read from `data/studies/strategy_comparison/results.json`.
2. Forward engine registry (Fase 7.1): all persisted `fast_run` / `deep_selection` / `analysis` rows
   in `data/federales.db` tracked against `SPY` without survivorship bias (local price caches only).
3. DEEP projection calibration (Fase 7.2): projected `bear`/`base`/`bull` revenue and `FCF - SBC`
   margin (`projection` table) contrasted against subsequent reported SEC XBRL actuals.
"""
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import statistics
from typing import Any, Dict, List, Optional, Tuple

from src.deep import numbers as N
from src.deep import signals as S
from src.labels import strategy_choices, strategy_cli_key, strategy_label
from src.portfolio.config import load as load_portfolio_cfg
from src.screening.config.settings import settings


def study_dir() -> Path:
    return settings.DATA_DIR / "studies" / "strategy_comparison"


def _lean_strategy(sdata: Dict[str, Any]) -> Dict[str, Any]:
    """Strip bulky delisted company lists so the UI JSON payload stays compact and fast."""
    th_out: Dict[str, Any] = {}
    for th, esc_map in (sdata.get("thresholds") or {}).items():
        em: Dict[str, Any] = {}
        for eid, blk in esc_map.items():
            surv = blk.get("survivorship") or {}
            em[eid] = {
                "id": blk.get("id"),
                "num": blk.get("num"),
                "label": blk.get("label"),
                "a1": blk.get("a1"),
                "a2": blk.get("a2"),
                "ops": blk.get("ops"),
                "pme": blk.get("pme"),
                "fixed_horizons": blk.get("fixed_horizons"),
                "survivorship": {
                    "primary_count": surv.get("primary_count", 0),
                    "primary_healthy_proxy": surv.get("primary_healthy_proxy", 0),
                    "primary_distressed_proxy": surv.get("primary_distressed_proxy", 0),
                    "primary_unknown_proxy": surv.get("primary_unknown_proxy", 0),
                    "quality_only_count": surv.get("quality_only_count", 0),
                    "stress": surv.get("stress") or {},
                },
                "series": {
                    k: [round(x, 3) if isinstance(x, float) else x for x in (blk.get("series") or {}).get(k, [])]
                    for k in ("a1_nav", "a2_nav", "cash_weight")
                    if (blk.get("series") or {}).get(k)
                },
                "trades_sample_top": [
                    {"ticker": t.get("ticker"), "entry_date": t.get("entry_date"), "net_return": t.get("net_return"), "open": t.get("open")}
                    for t in (blk.get("trades_sample_top") or [])[:8]
                ],
                "trades_sample_worst": [
                    {"ticker": t.get("ticker"), "entry_date": t.get("entry_date"), "net_return": t.get("net_return"), "open": t.get("open")}
                    for t in (blk.get("trades_sample_worst") or [])[:8]
                ],
            }
        th_out[th] = em
    return {
        "meta": sdata.get("meta") or {},
        "strategy_id": sdata.get("strategy_id"),
        "strategy_version": sdata.get("strategy_version"),
        "deep_version": sdata.get("deep_version"),
        "min_quality": sdata.get("min_quality"),
        "quality_exponent": sdata.get("quality_exponent"),
        "benchmarks": sdata.get("benchmarks") or [],
        "exit_policy": sdata.get("exit_policy") or {},
        "exit_matrix": sdata.get("exit_matrix") or {},
        "thresholds": th_out,
    }


def load_study_summary(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load `strategy_comparison/results.json` in a compact structure ready for Jinja2 + ECharts."""
    root = base_dir or study_dir()
    rpath = root / "results.json"
    md_path = root / "report.md"
    html_path = root / "report.html"
    if not rpath.is_file():
        return {
            "available": False,
            "has_md": md_path.is_file(),
            "has_html": html_path.is_file(),
            "results_path": str(rpath),
        }
    raw = json.loads(rpath.read_text(encoding="utf-8"))
    meta = raw.get("meta") or {}
    strategies = {k: _lean_strategy(v) for k, v in (raw.get("strategies") or {}).items()}
    rec_raw = raw.get("recommended_combined") or {}
    # Deduplicate identical threshold tuples (e.g. when small.exit_policy.threshold is already 80)
    rec: Dict[str, Any] = {}
    seen_th = set()
    for rk in ("policy_small80", "policy_small85", *rec_raw.keys()):
        if rk not in rec_raw or rk in rec:
            continue
        tkey = tuple(sorted((rec_raw[rk].get("thresholds") or {}).items()))
        if tkey in seen_th:
            continue
        seen_th.add(tkey)
        rec[rk] = rec_raw[rk]
    primary_rec_key = "policy_small80" if "policy_small80" in rec else (next(iter(rec), None))
    primary_rec = rec.get(primary_rec_key) if primary_rec_key else None
    spy_m = ((raw.get("benchmarks") or {}).get("SPY") or {}).get("metrics") or {}
    qqq_m = ((raw.get("benchmarks") or {}).get("QQQ") or {}).get("metrics") or {}
    iwm_m = ((raw.get("benchmarks") or {}).get("IWM") or {}).get("metrics") or {}
    bil_m = ((raw.get("benchmarks") or {}).get("BIL") or {}).get("metrics") or {}

    macro = raw.get("macro") or {}
    payload = {
        "fridays": raw.get("fridays") or [],
        "benchmarks": raw.get("benchmarks") or {},
        "benchmark_series": raw.get("benchmark_series") or {},
        "strategies": strategies,
        "combined": raw.get("combined") or {},
        "recommended_combined": rec,
        "primary_rec_key": primary_rec_key,
        "macro": {
            "version": macro.get("version"),
            "coverage": macro.get("coverage"),
            "months_evaluated": macro.get("months_evaluated"),
            "months_with_oas": macro.get("months_with_oas"),
            "avg_weights_all": macro.get("avg_weights_all") or {},
            "avg_weights_full_subperiod": macro.get("avg_weights_full_subperiod") or {},
            "monthly_log": macro.get("monthly_log") or [],
        },
        "parameters": meta.get("parameters") or {},
    }

    # Build quick KPI cards for recommended operational portfolio (value>=85, mid>=80, small>=80)
    kpis: Dict[str, Any] = {}
    if primary_rec:
        a1_fix = ((primary_rec.get("modes") or {}).get("a1") or {}).get("fixed_40_40_20") or {}
        a1_mac = ((primary_rec.get("modes") or {}).get("a1") or {}).get("macro_bands") or {}
        a2_mac = ((primary_rec.get("modes") or {}).get("a2") or {}).get("macro_bands") or {}
        a2_fix = ((primary_rec.get("modes") or {}).get("a2") or {}).get("fixed_40_40_20") or {}
        kpis = {
            "rec_key": primary_rec_key,
            "thresholds": primary_rec.get("thresholds") or {},
            "a1_fixed": a1_fix.get("metrics") or {},
            "a1_fixed_12_18": a1_fix.get("alpha_12_18"),
            "a1_fixed_19_26": a1_fix.get("alpha_19_26"),
            "a1_macro": a1_mac.get("metrics") or {},
            "a1_macro_12_18": a1_mac.get("alpha_12_18"),
            "a1_macro_19_26": a1_mac.get("alpha_19_26"),
            "a2_fixed": a2_fix.get("metrics") or {},
            "a2_macro": a2_mac.get("metrics") or {},
            "spy": spy_m,
            "qqq": qqq_m,
            "iwm": iwm_m,
            "bil": bil_m,
        }

    # Precompute survivorship highlights per strategy using primary recommended thresholds (or lowest available)
    rec_ths = (primary_rec or {}).get("thresholds") or {}
    caveat_surv: Dict[str, Any] = {}
    for sk, sdata in strategies.items():
        ths = (sdata or {}).get("thresholds") or {}
        if not ths:
            continue
        pref_th = str(rec_ths.get(sk)) if sk in rec_ths else sorted(ths.keys())[0]
        th_str = pref_th if pref_th in ths else sorted(ths.keys())[0]
        e2 = (ths.get(th_str) or {}).get("e2_deep_entry") or {}
        sv = e2.get("survivorship") or {}
        caveat_surv[sk] = {
            "threshold": th_str,
            "primary_count": sv.get("primary_count", 0),
            "healthy_proxy": sv.get("primary_healthy_proxy", 0),
            "distressed_proxy": sv.get("primary_distressed_proxy", 0),
            "base_a1_cagr": (e2.get("a1") or {}).get("cagr"),
            "stress_m50_a1_cagr": ((sv.get("stress") or {}).get("-50%") or {}).get("a1_cagr"),
        }

    return {
        "available": True,
        "has_md": md_path.is_file(),
        "has_html": html_path.is_file(),
        "meta": meta,
        "excluded_signals": meta.get("excluded_signals") or [],
        "kpis": kpis,
        "caveat_surv": caveat_surv,
        "strategies": strategies,
        "benchmarks": raw.get("benchmarks") or {},
        "recommended_combined": rec,
        "macro": payload["macro"],
        "payload": payload,
    }


def _is_control_run(run_dir: Optional[str]) -> bool:
    s = str(run_dir or "").lower()
    return "control_" in s or "\\scratch\\" in s or "/scratch/" in s


def _lookup_prices_local(
    tickers: List[str],
    ref_cutoff: str,
) -> Dict[str, Any]:
    """Load daily cached close series from `src/portfolio/market.py` with zero network calls."""
    if not tickers:
        return {}
    try:
        from src.portfolio.market import fetch_market_batch
        return fetch_market_batch(sorted({t.upper() for t in tickers if t}), ref_cutoff, online=False)
    except Exception:
        return {}


def _close_on_or_before(df: Any, target_iso: str) -> Tuple[Optional[float], Optional[str]]:
    if df is None or getattr(df, "empty", True):
        return None, None
    try:
        from src.portfolio.market import latest_close
        px, dt = latest_close(df, cutoff=target_iso)
        return (float(px), str(dt)[:10]) if (px is not None and float(px) > 0) else (None, None)
    except Exception:
        return None, None


def load_forward_registry(
    conn: sqlite3.Connection,
    cutoff: Optional[str] = None,
    include_controls: bool = False,
    strategy_filter: Optional[str] = None,
    runs_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Fase 7.1: forward track record of every FAST/DEEP selection persisted in `federales.db` vs SPY."""
    ref_dt = cutoff or date.today().isoformat()
    q_rows = conn.execute(
        "SELECT ds.fast_run_id, ds.cik, ds.rank, ds.quality, ds.valuation, ds.combined, ds.reason, "
        "       f.run_dir, f.strategy_id, f.strategy_version, f.data_cutoff, "
        "       c.ticker, c.name, "
        "       (SELECT a.id FROM analysis a WHERE a.fast_run_id=ds.fast_run_id AND a.cik=ds.cik "
        "        ORDER BY (a.stage='done') DESC, a.id DESC LIMIT 1) AS analysis_id, "
        "       (SELECT a.stage FROM analysis a WHERE a.fast_run_id=ds.fast_run_id AND a.cik=ds.cik "
        "        ORDER BY (a.stage='done') DESC, a.id DESC LIMIT 1) AS analysis_stage, "
        "       (SELECT a.price FROM analysis a WHERE a.fast_run_id=ds.fast_run_id AND a.cik=ds.cik "
        "        ORDER BY (a.stage='done') DESC, a.id DESC LIMIT 1) AS analysis_price "
        "FROM deep_selection ds "
        "JOIN fast_run f ON f.id=ds.fast_run_id "
        "JOIN company c ON c.cik=ds.cik "
        "ORDER BY f.data_cutoff DESC, f.strategy_id, ds.rank ASC"
    ).fetchall()

    # Load weighted returns for linked analyses
    aids = [int(r["analysis_id"]) for r in q_rows if r["analysis_id"] is not None]
    wret_by_aid: Dict[int, Optional[float]] = {}
    if aids:
        marks = ",".join("?" * len(aids))
        for nr in conn.execute(
            f"SELECT analysis_id, content FROM result WHERE name='numbers' AND analysis_id IN ({marks})",
            aids,
        ):
            try:
                wret_by_aid[int(nr["analysis_id"])] = json.loads(nr["content"]).get("weighted_return")
            except Exception:
                pass

    raw_rows = [dict(r) for r in q_rows]
    control_count = sum(1 for r in raw_rows if _is_control_run(r.get("run_dir")))
    filtered = [r for r in raw_rows if include_controls or not _is_control_run(r.get("run_dir"))]
    if strategy_filter:
        sf = strategy_filter.strip().upper().replace("-", "_")
        filtered = [r for r in filtered if (r.get("strategy_id") or "").upper() == sf]

    tks = ["SPY"] + [r["ticker"] for r in filtered if r.get("ticker")]
    px_map = _lookup_prices_local(tks, ref_dt)
    spy_df = px_map.get("SPY")
    spy_now, spy_now_dt = _close_on_or_before(spy_df, ref_dt)

    # Also consult frozen market snapshot parquet if a ticker is missing in daily cache
    items: List[Dict[str, Any]] = []
    for r in filtered:
        tk = (r.get("ticker") or "").upper()
        c_dt = str(r.get("data_cutoff") or "")[:10]
        is_ctrl = _is_control_run(r.get("run_dir"))
        df_t = px_map.get(tk)
        entry_px = float(r["analysis_price"]) if r.get("analysis_price") else None
        if entry_px is None and c_dt:
            entry_px, _ = _close_on_or_before(df_t, c_dt)
        cur_px, cur_dt = _close_on_or_before(df_t, ref_dt)
        spy_entry, _ = _close_on_or_before(spy_df, c_dt) if c_dt else (None, None)

        ret_pct = (cur_px / entry_px - 1.0) if (entry_px and cur_px and entry_px > 0) else None
        spy_ret = (spy_now / spy_entry - 1.0) if (spy_entry and spy_now and spy_entry > 0) else None
        excess = (ret_pct - spy_ret) if (ret_pct is not None and spy_ret is not None) else None
        days_held = None
        if c_dt and cur_dt:
            try:
                days_held = max(0, (date.fromisoformat(cur_dt) - date.fromisoformat(c_dt)).days)
            except ValueError:
                days_held = None

        aid = r.get("analysis_id")
        items.append({
            "fast_run_id": r["fast_run_id"],
            "cik": r["cik"],
            "ticker": tk,
            "name": r.get("name") or tk,
            "strategy_id": r.get("strategy_id") or "",
            "strategy_label": strategy_label(r.get("strategy_id") or "", conn=conn),
            "strategy_version": r.get("strategy_version") or "",
            "cutoff": c_dt,
            "rank": r.get("rank"),
            "quality": r.get("quality"),
            "valuation": r.get("valuation"),
            "combined": r.get("combined"),
            "reason": r.get("reason") or "",
            "is_control": is_ctrl,
            "analysis_id": aid,
            "analysis_stage": r.get("analysis_stage") or "pendiente",
            "weighted_return": wret_by_aid.get(int(aid)) if aid is not None else None,
            "entry_price": entry_px,
            "current_price": cur_px,
            "price_date": cur_dt,
            "return_pct": ret_pct,
            "spy_return_pct": spy_ret,
            "excess_spy_pct": excess,
            "days_held": days_held,
        })

    rets = [x["return_pct"] for x in items if x["return_pct"] is not None]
    exs = [x["excess_spy_pct"] for x in items if x["excess_spy_pct"] is not None]
    days_list = [x["days_held"] for x in items if x["days_held"] is not None]
    by_strat: Dict[str, Dict[str, Any]] = {}
    strat_list = strategy_choices(include_external=False, include_inactive=True, conn=conn)
    seen_sids = {sid for sid, _ in strat_list}
    for x in items:
        xsid = x.get("strategy_id") or ""
        if xsid and xsid not in seen_sids:
            strat_list.append((xsid, strategy_label(xsid, conn=conn)))
            seen_sids.add(xsid)
    for sid, lbl in strat_list:
        sub = [x for x in items if x["strategy_id"] == sid]
        sr = [x["return_pct"] for x in sub if x["return_pct"] is not None]
        se = [x["excess_spy_pct"] for x in sub if x["excess_spy_pct"] is not None]
        by_strat[sid] = {
            "label": lbl,
            "count": len(sub),
            "done_deep": sum(1 for x in sub if x["analysis_stage"] == "done"),
            "with_price": len(sr),
            "avg_return": statistics.mean(sr) if sr else None,
            "avg_excess_spy": statistics.mean(se) if se else None,
            "beat_spy_pct": (sum(1 for e in se if e > 0) / len(se)) if se else None,
        }

    # Summarize recent FAST runs strictly from SQLite `fast_run`
    disk_runs: List[Dict[str, Any]] = []
    try:
        reg_ids = {int(r["fast_run_id"]) for r in raw_rows if r.get("fast_run_id")}
        for fr in conn.execute(
            "SELECT id, run_name, run_dir, strategy_id, strategy_version, data_cutoff, summary_json "
            "FROM fast_run WHERE is_control = 0 ORDER BY data_cutoff DESC, id DESC LIMIT 12"
        ).fetchall():
            meta = json.loads(fr["summary_json"] or "{}") if fr["summary_json"] else {}
            sid = fr["strategy_id"] or ""
            disk_runs.append({
                "name": fr["run_name"] or Path(str(fr["run_dir"] or "")).name,
                "cutoff": fr["data_cutoff"] or "",
                "strategy_id": sid,
                "strategy_label": strategy_label(sid, conn=conn),
                "strategy_version": fr["strategy_version"] or "",
                "survivors": meta.get("survivors") or meta.get("mandate_passed"),
                "auto_deep": meta.get("auto_deep") or meta.get("selected"),
                "manual_deep": meta.get("manual_deep") or meta.get("manual_eligible"),
                "in_db": int(fr["id"]) in reg_ids,
            })
    except sqlite3.OperationalError:
        pass

    return {
        "ref_date": ref_dt,
        "spy_price_date": spy_now_dt,
        "include_controls": include_controls,
        "control_count": control_count,
        "strategy_filter": strategy_filter or "",
        "strategies": [{"strategy_id": sid, "label": lbl} for sid, lbl in strat_list],
        "items": items,
        "summary": {
            "total": len(items),
            "done_deep": sum(1 for x in items if x["analysis_stage"] == "done"),
            "with_price": len(rets),
            "avg_return": statistics.mean(rets) if rets else None,
            "median_return": statistics.median(rets) if rets else None,
            "avg_excess_spy": statistics.mean(exs) if exs else None,
            "beat_spy_pct": (sum(1 for e in exs if e > 0) / len(exs)) if exs else None,
            "max_days_held": max(days_list) if days_list else 0,
            "recent_sample": (max(days_list) if days_list else 0) < load_portfolio_cfg()["track_record"]["recent_sample_days"],
            "min_cutoff": min((x["cutoff"] for x in items if x["cutoff"]), default=None),
        },
        "by_strategy": by_strat,
        "disk_runs": disk_runs[:12],
    }


def _match_actual_ttm(cf: Any, target_end: str, tolerance_days: int = 45) -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """Find reported TTM revenue & FCF-SBC margin matching `target_end` within `tolerance_days`."""
    try:
        td = date.fromisoformat(target_end[:10])
    except ValueError:
        return None, None, None
    rev_q = S.quarters(cf, "revenue")
    fcf_q = N._fcf_sbc(cf)
    best_rev: Optional[Tuple[int, str, float]] = None
    for k in range(0, max(0, len(rev_q) - 3)):
        rt = S.ttm(rev_q, k)
        if not rt or rt[1] <= 0:
            continue
        diff = abs((date.fromisoformat(rt[0][:10]) - td).days)
        if diff <= tolerance_days and (best_rev is None or diff < best_rev[0]):
            best_rev = (diff, rt[0], float(rt[1]))
    if best_rev is None:
        return None, None, None
    matched_end, rev_val = best_rev[1], best_rev[2]
    md = date.fromisoformat(matched_end[:10])
    margin_val = None
    for k in range(0, max(0, len(fcf_q) - 3)):
        ft = S.ttm(fcf_q, k)
        if ft and abs((date.fromisoformat(ft[0][:10]) - md).days) <= 15:
            margin_val = float(ft[1]) / rev_val
            break
    return rev_val, margin_val, matched_end


def load_projection_calibration(
    conn: sqlite3.Connection,
    cutoff: Optional[str] = None,
    include_controls: bool = False,
) -> Dict[str, Any]:
    """Fase 7.2: compare DEEP `projection` rows (`bear`/`base`/`bull`) against actual reported XBRL results."""
    from src.financials import store

    ref_dt = cutoff or date.today().isoformat()
    from src.deep.current import current_analyses

    analyses = current_analyses(conn, exclude_controls=not include_controls)
    selected = sorted([dict(a) for a in analyses], key=lambda a: (a["cutoff"], a["ticker"] or ""), reverse=True)
    closed_rows: List[Dict[str, Any]] = []
    pending_rows: List[Dict[str, Any]] = []
    cf_cache: Dict[str, Any] = {}

    # Batch-load projections and scenario values for all selected analyses in 2 queries (instead of 2*N)
    sel_aids = [int(a["id"]) for a in selected]
    projs_by_aid: Dict[int, List[sqlite3.Row]] = {}
    scens_by_aid: Dict[int, Dict[str, Any]] = {}
    if sel_aids:
        marks = ",".join("?" for _ in sel_aids)
        for pr in conn.execute(
            f"SELECT analysis_id, scenario, year, period_end, growth, revenue, fcf_margin "
            f"FROM projection WHERE analysis_id IN ({marks}) AND scenario IN ('bear','base','bull') "
            f"ORDER BY analysis_id, year, scenario",
            tuple(sel_aids),
        ).fetchall():
            projs_by_aid.setdefault(int(pr["analysis_id"]), []).append(pr)
        for sr in conn.execute(
            f"SELECT analysis_id, name, value_mid FROM scenario WHERE analysis_id IN ({marks})",
            tuple(sel_aids),
        ).fetchall():
            scens_by_aid.setdefault(int(sr["analysis_id"]), {})[sr["name"]] = sr["value_mid"]

    for a in selected:
        aid = int(a["id"])
        projs = projs_by_aid.get(aid) or []
        by_year: Dict[int, Dict[str, sqlite3.Row]] = {}
        for pr in projs:
            by_year.setdefault(int(pr["year"]), {})[pr["scenario"]] = pr

        for yr, sc_map in sorted(by_year.items()):
            base_r = sc_map.get("base")
            if not base_r or not base_r["period_end"]:
                continue
            pend = str(base_r["period_end"])[:10]
            bear_r, bull_r = sc_map.get("bear"), sc_map.get("bull")
            rec: Dict[str, Any] = {
                "analysis_id": aid,
                "cik": a["cik"],
                "ticker": (a["ticker"] or "").upper(),
                "name": a.get("name") or a["ticker"],
                "strategy_id": a.get("strategy_id") or "",
                "strategy_label": strategy_label(a.get("strategy_id") or "", conn=conn),
                "analysis_cutoff": str(a["cutoff"])[:10],
                "year": yr,
                "period_end": pend,
                "bear_rev": float(bear_r["revenue"]) if (bear_r and bear_r["revenue"] is not None) else None,
                "base_rev": float(base_r["revenue"]) if base_r["revenue"] is not None else None,
                "bull_rev": float(bull_r["revenue"]) if (bull_r and bull_r["revenue"] is not None) else None,
                "base_growth": float(base_r["growth"]) if base_r["growth"] is not None else None,
                "bear_margin": float(bear_r["fcf_margin"]) if (bear_r and bear_r["fcf_margin"] is not None) else None,
                "base_margin": float(base_r["fcf_margin"]) if base_r["fcf_margin"] is not None else None,
                "bull_margin": float(bull_r["fcf_margin"]) if (bull_r and bull_r["fcf_margin"] is not None) else None,
            }
            if pend <= ref_dt:
                if a["cik"] not in cf_cache:
                    try:
                        cf_cache[a["cik"]] = store.load(a["cik"], ref_dt)
                    except Exception:
                        cf_cache[a["cik"]] = None
                cf = cf_cache[a["cik"]]
                act_rev, act_m, act_end = _match_actual_ttm(cf, pend) if cf is not None else (None, None, None)
                if act_rev is not None:
                    rev_err = ((act_rev - rec["base_rev"]) / rec["base_rev"]) if (rec["base_rev"] and rec["base_rev"] > 0) else None
                    m_err = (act_m - rec["base_margin"]) if (act_m is not None and rec["base_margin"] is not None) else None
                    in_rev = (
                        rec["bear_rev"] <= act_rev <= rec["bull_rev"]
                        if (rec["bear_rev"] is not None and rec["bull_rev"] is not None)
                        else None
                    )
                    in_m = (
                        rec["bear_margin"] <= act_m <= rec["bull_margin"]
                        if (act_m is not None and rec["bear_margin"] is not None and rec["bull_margin"] is not None)
                        else None
                    )
                    bias = (
                        "optimista" if (rev_err is not None and rev_err < -0.02)
                        else "prudente" if (rev_err is not None and rev_err > 0.02)
                        else "en_linea"
                    )
                    rec.update({
                        "actual_end": act_end,
                        "actual_rev": act_rev,
                        "actual_margin": act_m,
                        "rev_error_pct": rev_err,
                        "margin_error_pts": m_err,
                        "in_band_rev": in_rev,
                        "in_band_margin": in_m,
                        "bias": bias,
                    })
                    closed_rows.append(rec)
                    continue
            try:
                rec["days_to_close"] = (date.fromisoformat(pend) - date.fromisoformat(ref_dt)).days
            except ValueError:
                rec["days_to_close"] = None
            pending_rows.append(rec)

    pending_rows.sort(key=lambda x: (x["period_end"], x["ticker"]))
    rev_errs = [r["rev_error_pct"] for r in closed_rows if r["rev_error_pct"] is not None]
    m_errs = [r["margin_error_pts"] for r in closed_rows if r["margin_error_pts"] is not None]
    rev_bands = [r["in_band_rev"] for r in closed_rows if r["in_band_rev"] is not None]
    m_bands = [r["in_band_margin"] for r in closed_rows if r["in_band_margin"] is not None]

    # Collect initial implied upside distribution on current analyses (transparent optimism check)
    upside_notes: List[Dict[str, Any]] = []
    for a in selected:
        px = a.get("price")
        if not px or px <= 0:
            continue
        sc_rows = scens_by_aid.get(int(a["id"])) or {}
        b_mid, n_mid, u_mid = sc_rows.get("bear"), sc_rows.get("base"), sc_rows.get("bull")
        upside_notes.append({
            "analysis_id": int(a["id"]),
            "ticker": (a["ticker"] or "").upper(),
            "strategy_label": strategy_label(a.get("strategy_id") or "", conn=conn),
            "cutoff": str(a["cutoff"])[:10],
            "deep_version": a.get("deep_config_version") or "",
            "price": float(px),
            "bear_vs_price": (b_mid / px - 1.0) if b_mid is not None else None,
            "base_vs_price": (n_mid / px - 1.0) if n_mid is not None else None,
            "base_optimistic": n_mid is not None and (n_mid / px - 1.0) > load_portfolio_cfg()["track_record"]["optimistic_base_upside"],
            "bull_vs_price": (u_mid / px - 1.0) if u_mid is not None else None,
        })

    return {
        "ref_date": ref_dt,
        "total_analyses": len(selected),
        "closed": closed_rows,
        "pending": pending_rows,
        "pending_y1": [r for r in pending_rows if r["year"] == 1],
        "upside_notes": upside_notes,
        "summary": {
            "closed_count": len(closed_rows),
            "pending_count": len(pending_rows),
            "median_rev_error_pct": statistics.median(rev_errs) if rev_errs else None,
            "median_margin_error_pts": statistics.median(m_errs) if m_errs else None,
            "in_band_rev_pct": (sum(1 for b in rev_bands if b) / len(rev_bands)) if rev_bands else None,
            "in_band_margin_pct": (sum(1 for b in m_bands if b) / len(m_bands)) if m_bands else None,
            "optimism_share_rev": (sum(1 for e in rev_errs if e < -0.02) / len(rev_errs)) if rev_errs else None,
            "next_period_end": pending_rows[0]["period_end"] if pending_rows else None,
        },
        "chart_closed": [
            {
                "label": f"{r['ticker']} A{r['year']} ({r['period_end'][:7]})",
                "rev_err": round(r["rev_error_pct"] * 100.0, 2) if r["rev_error_pct"] is not None else None,
                "margin_err": round(r["margin_error_pts"] * 100.0, 2) if r["margin_error_pts"] is not None else None,
            }
            for r in closed_rows
        ],
    }
