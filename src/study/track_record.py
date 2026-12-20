"""Track record data loaders for Fase 7 (`/track-record`):

1. Historical strategy comparison (`2012-2026`) read from `data/studies/strategy_comparison/results.json`.
2. Forward engine registry (Fase 7.1): all persisted `fast_run` / `deep_selection` / `analysis` rows
   in `data/federales.db` tracked against `SPY` without survivorship bias (local price caches only).
3. DEEP projection calibration (Fase 7.2): projected `bear`/`base`/`bull` revenue and `FCF - SBC`
   margin (`projection` table) contrasted against subsequent reported SEC XBRL actuals.
"""
import calendar
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import sqlite3
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.deep import numbers as N
from src.deep import signals as S
from src.labels import strategy_choices, strategy_cli_key, strategy_label
from src.portfolio.config import load as load_portfolio_cfg
from src.screening.config.settings import settings


def study_dir() -> Path:
    return settings.DATA_DIR / "studies" / "strategy_comparison"


def expected_study_contract() -> Dict[str, Any]:
    """Current expected versions of the four studies and built-in strategies, read solely from config/."""
    from src.paths import config_dir

    cdir = config_dir()
    sc_cfg = json.loads((cdir / "studies" / "strategy_comparison.json").read_text(encoding="utf-8"))
    gm_cfg = json.loads((cdir / "growth_model.json").read_text(encoding="utf-8"))
    tc_cfg = json.loads((cdir / "technical.json").read_text(encoding="utf-8"))
    strat_files = {
        "value-investing": "value_investing.json",
        "mid-large": "mid_large.json",
        "small": "small_cap.json",
    }
    strat_vers = {}
    for sk, fname in strat_files.items():
        p = cdir / "strategies" / fname
        if p.is_file():
            sd = json.loads(p.read_text(encoding="utf-8"))
            strat_vers[sk] = str(sd.get("strategy_version") or sd.get("version") or "")
    return {
        "strategy_comparison": str(sc_cfg.get("version") or ""),
        "growth_model_study": "3.0.0",
        "growth_model": str(gm_cfg.get("version") or ""),
        "exit_deterioration": "1.2.0",
        "technical_version": str(tc_cfg.get("version") or ""),
        "strategy_versions": strat_vers,
    }


def _study_public_status(info: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in info.items() if k != "data"}


def inspect_comparison_study(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Single shared reader and validity check for `strategy_comparison/results.json`.

    Distinguishes four states:
    - `missing`: `results.json` does not exist.
    - `incompatible`: unreadable JSON, wrong type, or missing required structural fields.
    - `outdated`: readable prior study whose `study_version`, strategy versions, or policy schema
      do not match the active `config/`. Never treated as current.
    - `current`: readable, complete, and aligned with the active `config/` versions.
    """
    from src import i18n

    root = base_dir or study_dir()
    rpath = root / "results.json"
    contract = expected_study_contract()
    exp_ver = contract["strategy_comparison"]
    exp_strats = contract["strategy_versions"]
    regen = "honey_money study compare --rebuild"

    base_out: Dict[str, Any] = {
        "study": "strategy_comparison",
        "status": "missing",
        "is_current": False,
        "readable": False,
        "version": None,
        "expected_version": exp_ver,
        "generated_at": None,
        "period": None,
        "strategy_versions": {},
        "expected_strategy_versions": exp_strats,
        "reasons": [],
        "regenerate_cmd": regen,
        "results_path": str(rpath),
        "data": None,
    }
    if not rpath.is_file():
        base_out["reasons"] = [i18n.choose(
            "No existe ningún resultado guardado de la comparativa histórica.",
            "No saved historical comparison result was found.",
        )]
        return base_out

    try:
        raw = json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        base_out["status"] = "incompatible"
        base_out["reasons"] = [i18n.choose(
            f"El archivo `results.json` es ilegible ({type(exc).__name__}).",
            f"The file `results.json` is unreadable ({type(exc).__name__}).",
        )]
        return base_out

    if not isinstance(raw, dict):
        base_out["status"] = "incompatible"
        base_out["reasons"] = [i18n.choose(
            "Formato incompatible: la raíz de `results.json` no es un objeto JSON.",
            "Incompatible format: root of `results.json` is not a JSON object.",
        )]
        return base_out

    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    fridays = raw.get("fridays") if isinstance(raw.get("fridays"), list) else []
    strategies = raw.get("strategies") if isinstance(raw.get("strategies"), dict) else {}
    benchmarks = raw.get("benchmarks") if isinstance(raw.get("benchmarks"), dict) else {}

    incomp_reasons: List[str] = []
    if not meta:
        incomp_reasons.append(i18n.choose("Falta el bloque `meta`.", "Missing `meta` block."))
    if not fridays:
        incomp_reasons.append(i18n.choose("Falta la serie semanal `fridays`.", "Missing weekly `fridays` series."))
    if not strategies:
        incomp_reasons.append(i18n.choose("Falta el bloque `strategies`.", "Missing `strategies` block."))
    if not benchmarks:
        incomp_reasons.append(i18n.choose("Falta el bloque `benchmarks`.", "Missing `benchmarks` block."))
    if incomp_reasons:
        base_out["status"] = "incompatible"
        base_out["version"] = str(meta.get("study_version") or "") or None
        base_out["generated_at"] = meta.get("generated_at")
        base_out["reasons"] = incomp_reasons
        return base_out

    ver = str(meta.get("study_version") or "") or None
    gen_at = meta.get("generated_at")
    found_strats = {
        sk: str((sv or {}).get("strategy_version") or "")
        for sk, sv in strategies.items()
        if isinstance(sv, dict)
    }
    period = {
        "start": meta.get("start_date") or fridays[0],
        "end": meta.get("end_date") or fridays[-1],
        "weeks": len(fridays),
    }

    stale_reasons: List[str] = []
    if ver != exp_ver:
        stale_reasons.append(i18n.choose(
            f"Versión del estudio guardada {ver or 'desconocida'} frente a la vigente {exp_ver}.",
            f"Saved study version {ver or 'unknown'} differs from current {exp_ver}.",
        ))
    for sk, exp_sv in exp_strats.items():
        if sk not in strategies:
            stale_reasons.append(i18n.choose(
                f"Falta la estrategia `{sk}` en los resultados guardados.",
                f"Missing strategy `{sk}` in saved results.",
            ))
            continue
        got_sv = found_strats.get(sk) or ""
        if exp_sv and got_sv != exp_sv:
            stale_reasons.append(i18n.choose(
                f"Estrategia `{sk}` en v{got_sv or '?'} frente a la vigente v{exp_sv}.",
                f"Strategy `{sk}` is v{got_sv or '?'} vs current v{exp_sv}.",
            ))
        if not (strategies[sk] or {}).get("policy_by_threshold"):
            stale_reasons.append(i18n.choose(
                f"Falta el desglose por puerta (`policy_by_threshold`) en `{sk}`.",
                f"Missing gate breakdown (`policy_by_threshold`) for `{sk}`.",
            ))

    base_out.update({
        "status": "outdated" if stale_reasons else "current",
        "is_current": not stale_reasons,
        "readable": True,
        "version": ver,
        "generated_at": gen_at,
        "period": period,
        "strategy_versions": found_strats,
        "reasons": stale_reasons,
        "data": raw,
    })
    return base_out


def inspect_all_studies(studies_root: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Inspect all four studies (`growth_model`, `exit_deterioration`, `technical_study`, `strategy_comparison`)."""
    from src import i18n

    root = studies_root or (settings.DATA_DIR / "studies")
    contract = expected_study_contract()
    out: Dict[str, Dict[str, Any]] = {}
    out["strategy_comparison"] = _study_public_status(inspect_comparison_study(root / "strategy_comparison"))

    # growth_model
    gm_p = root / "growth_model" / "results.json"
    if not gm_p.is_file():
        out["growth_model"] = {"study": "growth_model", "status": "missing", "is_current": False, "readable": False,
                               "version": None, "expected_version": contract["growth_model_study"],
                               "regenerate_cmd": "honey_money study growth-model --rebuild", "reasons": []}
    else:
        try:
            gm = json.loads(gm_p.read_text(encoding="utf-8"))
            panel = gm.get("panel") if isinstance(gm, dict) and isinstance(gm.get("panel"), dict) else {}
            sv = str(panel.get("study_version") or "") or None
            mv = str(panel.get("model_version") or "") or None
            reasons = []
            if sv != contract["growth_model_study"]:
                reasons.append(i18n.choose(f"Versión del estudio {sv or '?'} != {contract['growth_model_study']}.",
                                           f"Study version {sv or '?'} != {contract['growth_model_study']}."))
            if mv != contract["growth_model"]:
                reasons.append(i18n.choose(f"Versión del modelo {mv or '?'} != {contract['growth_model']}.",
                                           f"Model version {mv or '?'} != {contract['growth_model']}."))
            out["growth_model"] = {"study": "growth_model", "status": "outdated" if reasons else "current",
                                   "is_current": not reasons, "readable": True, "version": sv,
                                   "expected_version": contract["growth_model_study"], "model_version": mv,
                                   "rows": panel.get("rows"), "companies": panel.get("companies"),
                                   "regenerate_cmd": "honey_money study growth-model --rebuild", "reasons": reasons}
        except (OSError, ValueError):
            out["growth_model"] = {"study": "growth_model", "status": "incompatible", "is_current": False, "readable": False,
                                   "version": None, "expected_version": contract["growth_model_study"],
                                   "regenerate_cmd": "honey_money study growth-model --rebuild", "reasons": ["JSON ilegible"]}

    # exit_deterioration
    ex_p = root / "exit_deterioration" / "results.json"
    if not ex_p.is_file():
        out["exit_deterioration"] = {"study": "exit_deterioration", "status": "missing", "is_current": False, "readable": False,
                                     "version": None, "expected_version": contract["exit_deterioration"],
                                     "regenerate_cmd": "honey_money study exit-deterioration --rebuild", "reasons": []}
    else:
        try:
            ex = json.loads(ex_p.read_text(encoding="utf-8"))
            meta = ex.get("meta") if isinstance(ex, dict) and isinstance(ex.get("meta"), dict) else {}
            sv = str(meta.get("version") or "") or None
            gmv = str(meta.get("growth_model_version") or "") or None
            reasons = []
            if sv != contract["exit_deterioration"]:
                reasons.append(i18n.choose(f"Versión {sv or '?'} != {contract['exit_deterioration']}.",
                                           f"Version {sv or '?'} != {contract['exit_deterioration']}."))
            if gmv != contract["growth_model"]:
                reasons.append(i18n.choose(f"Modelo crecimiento {gmv or '?'} != {contract['growth_model']}.",
                                           f"Growth model {gmv or '?'} != {contract['growth_model']}."))
            out["exit_deterioration"] = {"study": "exit_deterioration", "status": "outdated" if reasons else "current",
                                         "is_current": not reasons, "readable": True, "version": sv,
                                         "expected_version": contract["exit_deterioration"],
                                         "generated_at": meta.get("generated_at"),
                                         "regenerate_cmd": "honey_money study exit-deterioration --rebuild", "reasons": reasons}
        except (OSError, ValueError):
            out["exit_deterioration"] = {"study": "exit_deterioration", "status": "incompatible", "is_current": False, "readable": False,
                                         "version": None, "expected_version": contract["exit_deterioration"],
                                         "regenerate_cmd": "honey_money study exit-deterioration --rebuild", "reasons": ["JSON ilegible"]}

    # technical_study
    tc_p = root / "technical_study" / "results.json"
    if not tc_p.is_file():
        out["technical_study"] = {"study": "technical_study", "status": "missing", "is_current": False, "readable": False,
                                  "version": None, "expected_version": contract["strategy_comparison"],
                                  "regenerate_cmd": "honey_money study technical --rebuild", "reasons": []}
    else:
        try:
            tc = json.loads(tc_p.read_text(encoding="utf-8"))
            if not isinstance(tc, dict):
                raise ValueError("not dict")
            sv = str(tc.get("study_version") or "") or None
            tv = str(tc.get("technical_version") or "") or None
            sver = tc.get("strategy_versions") if isinstance(tc.get("strategy_versions"), dict) else {}
            reasons = []
            if sv != contract["strategy_comparison"]:
                reasons.append(i18n.choose(f"Versión estudio {sv or '?'} != {contract['strategy_comparison']}.",
                                           f"Study version {sv or '?'} != {contract['strategy_comparison']}."))
            if tv != contract["technical_version"]:
                reasons.append(i18n.choose(f"Técnico {tv or '?'} != {contract['technical_version']}.",
                                           f"Technical {tv or '?'} != {contract['technical_version']}."))
            if sver != contract["strategy_versions"]:
                reasons.append(i18n.choose("Versiones de estrategia distintas a las vigentes.",
                                           "Strategy versions differ from active config."))
            out["technical_study"] = {"study": "technical_study", "status": "outdated" if reasons else "current",
                                      "is_current": not reasons, "readable": True, "version": sv,
                                      "expected_version": contract["strategy_comparison"],
                                      "technical_version": tv, "generated_at": tc.get("generated_at"),
                                      "regenerate_cmd": "honey_money study technical --rebuild", "reasons": reasons}
        except (OSError, ValueError):
            out["technical_study"] = {"study": "technical_study", "status": "incompatible", "is_current": False, "readable": False,
                                      "version": None, "expected_version": contract["strategy_comparison"],
                                      "regenerate_cmd": "honey_money study technical --rebuild", "reasons": ["JSON ilegible"]}
    return out


def _lean_block(blk: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Strip bulky delisted company lists from a single simulation block."""
    if not isinstance(blk, dict):
        return None
    surv = blk.get("survivorship") or {}
    out = {
        "id": blk.get("id"),
        "num": blk.get("num"),
        "label": blk.get("label"),
        "threshold": blk.get("threshold"),
        "a1": blk.get("a1"),
        "a2": blk.get("a2"),
        "alpha_12_18": blk.get("alpha_12_18"),
        "alpha_19_26": blk.get("alpha_19_26"),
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
    return out


def _lean_strategy(sdata: Dict[str, Any]) -> Dict[str, Any]:
    """Strip bulky delisted company lists so the UI JSON payload stays compact and fast."""
    th_out: Dict[str, Any] = {}
    for th, esc_map in (sdata.get("thresholds") or {}).items():
        th_out[th] = {eid: _lean_block(blk) for eid, blk in esc_map.items()}
    policies = {}
    for threshold, policy in (sdata.get("policy_by_threshold") or {}).items():
        entry = {key: policy.get(key) for key in ("threshold", "automatic_threshold", "a1", "a2",
                                                "mean_positions", "mean_exposure", "cash_only_weeks")}
        entry["manual_entries"] = [{k: t.get(k) for k in ("ticker", "cik", "entry_date", "entry_combined")}
                                   for t in policy.get("manual_entries", [])]
        policies[threshold] = entry
    return {
        "meta": sdata.get("meta") or {},
        "strategy_id": sdata.get("strategy_id"),
        "strategy_version": sdata.get("strategy_version"),
        "deep_version": sdata.get("deep_version"),
        "min_quality": sdata.get("min_quality"),
        "quality_exponent": sdata.get("quality_exponent"),
        "benchmarks": sdata.get("benchmarks") or [],
        "exit_policy": sdata.get("exit_policy") or {},
        "approved_policy": _lean_block(sdata.get("approved_policy")),
        "policy_by_threshold": policies,
        "exit_matrix": sdata.get("exit_matrix") or {},
        "thresholds": th_out,
    }


def load_study_summary(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load `strategy_comparison/results.json` in a compact structure ready for Jinja2 + ECharts."""
    root = base_dir or study_dir()
    md_path = root / "report.md"
    html_path = root / "report.html"
    inspected = inspect_comparison_study(root)
    if not inspected["readable"]:
        return {
            "available": False,
            "study_status": inspected["status"],
            "is_current": False,
            "status_reasons": inspected["reasons"],
            "expected_version": inspected["expected_version"],
            "generated_at": inspected["generated_at"],
            "regenerate_cmd": inspected["regenerate_cmd"],
            "has_md": md_path.is_file(),
            "has_html": html_path.is_file(),
            "results_path": inspected["results_path"],
        }
    raw = inspected["data"]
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
        ref_blk = (sdata or {}).get("approved_policy") or (ths.get(th_str) or {}).get("e2_deep_entry") or {}
        sv = ref_blk.get("survivorship") or {}
        caveat_surv[sk] = {
            "threshold": str(ref_blk.get("threshold") or th_str),
            "primary_count": sv.get("primary_count", 0),
            "healthy_proxy": sv.get("primary_healthy_proxy", 0),
            "distressed_proxy": sv.get("primary_distressed_proxy", 0),
            "base_a1_cagr": (ref_blk.get("a1") or {}).get("cagr"),
            "stress_m50_a1_cagr": ((sv.get("stress") or {}).get("-50%") or {}).get("a1_cagr"),
        }

    return {
        "available": True,
        "study_status": inspected["status"],
        "is_current": inspected["is_current"],
        "status_reasons": inspected["reasons"],
        "expected_version": inspected["expected_version"],
        "generated_at": inspected["generated_at"],
        "regenerate_cmd": inspected["regenerate_cmd"],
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


def _total_return(df, start, end, entry_price):
    """Same two sessions for the security and SPY; reinvest distributions only in (start, end]."""
    if df is None or not start or not end or start > end or not entry_price or entry_price <= 0:
        return None
    window = df.loc[(df["date"] >= start) & (df["date"] <= end)]
    if window.empty or window["date"].iloc[0] != start or window["date"].iloc[-1] != end:
        return None
    initial, last = window.iloc[0], window.iloc[-1]
    if initial["close"] <= 0 or last["close"] <= 0:
        return None
    if "adj_close" in window and initial["adj_close"] > 0 and last["adj_close"] > 0:
        if initial["adj_close"] != initial["close"] or last["adj_close"] != last["close"]:
            return float(last["adj_close"] / initial["adj_close"] * initial["close"] / entry_price - 1)
    shares = 1.0
    if "dividends" in window:
        cash = window.iloc[1:]
        shares = (1 + cash["dividends"].fillna(0) / cash["close"]).prod()
    return float(shares * last["close"] / entry_price - 1)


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
        "       f.run_dir, f.is_control, f.strategy_id, f.strategy_version, f.data_cutoff, "
        "       COALESCE(NULLIF(fc.ticker,''), c.ticker) AS ticker, c.name, a.id AS analysis_id, "
        "       a.stage AS analysis_stage, a.price AS analysis_price, "
        "       a.cutoff AS analysis_cutoff "
        "FROM deep_selection ds "
        "JOIN fast_run f ON f.id=ds.fast_run_id "
        "JOIN company c ON c.cik=ds.cik "
        "LEFT JOIN fast_company_result fc ON fc.fast_run_id=f.id AND fc.cik=ds.cik "
        "LEFT JOIN analysis a ON a.id = ("
        "    SELECT x.id FROM analysis x WHERE x.fast_run_id=ds.fast_run_id AND x.cik=ds.cik "
        "    AND x.strategy_id=f.strategy_id AND x.cutoff <= ? "
        "    ORDER BY (x.stage='done') DESC, x.cutoff, x.id DESC LIMIT 1) "
        "WHERE f.data_cutoff <= ? "
        "ORDER BY f.data_cutoff DESC, f.strategy_id, f.id DESC, ds.rank ASC",
        (ref_dt, ref_dt),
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

    unique = {}
    for row in q_rows:
        r = dict(row)
        r["is_control"] = bool(r["is_control"]) or _is_control_run(r["run_dir"])
        unique.setdefault((r["cik"], r["strategy_id"], r["data_cutoff"], r["is_control"]), r)
    raw_rows = list(unique.values())
    control_count = sum(r["is_control"] for r in raw_rows)
    filtered = [r for r in raw_rows if include_controls or not r["is_control"]]
    if strategy_filter:
        sf = strategy_filter.strip().upper().replace("-", "_")
        filtered = [r for r in filtered if (r.get("strategy_id") or "").upper() == sf]

    from src.portfolio.market import quote_symbol, split_factor_between
    for r in filtered:
        r["quote_symbol"] = quote_symbol(conn, r["cik"], r["ticker"], ref_dt) if r["ticker"] else None
    tks = ["SPY"] + [r["quote_symbol"] for r in filtered if r["quote_symbol"]]
    px_map = _lookup_prices_local(tks, ref_dt)
    spy_df = px_map.get("SPY")
    _, spy_now_dt = _close_on_or_before(spy_df, ref_dt)
    from src.portfolio.store import splits_for_ciks

    splits_by_cik = splits_for_ciks(conn, [r["cik"] for r in filtered if r.get("analysis_price")])

    items: List[Dict[str, Any]] = []
    for r in filtered:
        tk = (r.get("ticker") or "").upper()
        c_dt = str(r.get("data_cutoff") or "")[:10]
        df_t = px_map.get(r["quote_symbol"])
        cur_px, cur_dt = _close_on_or_before(df_t, ref_dt)
        # Entry: the DEEP price (traded that day), taken to today's share basis; else the close at the FAST cutoff.
        deep_price = r.get("analysis_price") if r.get("analysis_stage") == "done" else None
        price_cutoff = str(r.get("analysis_cutoff") or c_dt)[:10] if deep_price else c_dt
        entry_px, entry_dt = _close_on_or_before(df_t, price_cutoff)
        if deep_price and entry_dt:
            fac = split_factor_between(splits_by_cik.get(r["cik"], []), entry_dt, cur_dt or ref_dt)
            entry_px = float(deep_price) / fac
        spy_entry, _ = _close_on_or_before(spy_df, entry_dt) if entry_dt else (None, None)

        ret_pct = _total_return(df_t, entry_dt, cur_dt, entry_px)
        spy_ret = _total_return(spy_df, entry_dt, cur_dt, spy_entry)
        excess = (ret_pct - spy_ret) if (ret_pct is not None and spy_ret is not None) else None
        days_held = None
        if entry_dt and cur_dt:
            try:
                days_held = max(0, (date.fromisoformat(cur_dt) - date.fromisoformat(entry_dt)).days)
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
            "is_control": r["is_control"],
            "quote_symbol": r["quote_symbol"],
            "price_cutoff": price_cutoff,
            "analysis_id": aid,
            "analysis_stage": r.get("analysis_stage") or "pendiente",
            "weighted_return": wret_by_aid.get(int(aid)) if aid is not None else None,
            "entry_price": entry_px,
            "entry_date": entry_dt or None,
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
            "FROM fast_run WHERE is_control = 0 AND data_cutoff <= ? ORDER BY data_cutoff DESC, id DESC LIMIT 12",
            (ref_dt,),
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


_MONTH_ABBR_ES = {
    1: "ene", 2: "feb", 3: "mar", 4: "abr", 5: "may", 6: "jun",
    7: "jul", 8: "ago", 9: "sep", 10: "oct", 11: "nov", 12: "dic",
}

_PATHWAY_META: Tuple[Tuple[str, str], ...] = (
    ("base", "Normal DEEP"),
    ("v1", "Vía 1 · Abajo arriba"),
    ("v2", "Vía 2 · Modelo calibrado"),
    ("v3", "Vía 3 · Análogos"),
)


def _track_cfg() -> Dict[str, Any]:
    return load_portfolio_cfg()["track_record"]


def _annual_points(cf: Any, concept: str) -> List[Tuple[str, float]]:
    """Sorted descending `(end_iso, val)` pairs from `cf.annual[concept]`."""
    ann = getattr(cf, "annual", None)
    if not isinstance(ann, dict):
        return []
    bucket = ann.get(concept)
    if not isinstance(bucket, dict):
        return []
    pts: List[Tuple[str, float]] = []
    for k, fact in bucket.items():
        val = getattr(fact, "val", fact)
        if val is None:
            continue
        end_s = str(getattr(fact, "end", None) or k)[:10]
        try:
            date.fromisoformat(end_s)
            pts.append((end_s, float(val)))
        except (TypeError, ValueError):
            continue
    pts.sort(key=lambda x: x[0], reverse=True)
    return pts


def _detect_fiscal_calendar(cf: Any) -> Dict[str, Any]:
    """Detect fiscal year-end month/day and 52/53-week calendars from local annual XBRL facts."""
    pts = _annual_points(cf, "revenue")[:4]
    if not pts:
        return {"end_month": None, "end_day": None, "is_52_53_week": False, "label": "", "latest_annual_end": None}
    dates = [date.fromisoformat(e) for e, _ in pts]
    latest = dates[0]
    all_month_end = all(d.day == calendar.monthrange(d.year, d.month)[1] for d in dates)
    same_month = len({d.month for d in dates}) == 1
    varying_days = len({(d.month, d.day) for d in dates}) > 1
    # 52/53-week calendars (e.g. MLI last Saturday of Dec) either land off month-end or shift day across years
    is_52_53 = (not all_month_end) or (varying_days and not (all_month_end and same_month))
    m_lbl = _MONTH_ABBR_ES.get(latest.month, str(latest.month))
    if is_52_53:
        label = f"52/53 sem ({m_lbl})"
    else:
        label = f"{latest.day} {m_lbl}"
    return {
        "end_month": latest.month,
        "end_day": latest.day,
        "is_52_53_week": is_52_53,
        "label": label,
        "latest_annual_end": latest.isoformat(),
    }


def _aligns_fiscal_year(period_end: str, fcal: Dict[str, Any], tolerance_days: int) -> Optional[bool]:
    """True if `period_end` falls within `tolerance_days` of the company's fiscal year-end."""
    m, d = fcal.get("end_month"), fcal.get("end_day")
    if not m or not d:
        return None
    try:
        pd_dt = date.fromisoformat(period_end[:10])
    except ValueError:
        return None
    for yr in (pd_dt.year - 1, pd_dt.year, pd_dt.year + 1):
        max_d = calendar.monthrange(yr, int(m))[1]
        cand = date(yr, int(m), min(int(d), max_d))
        if abs((pd_dt - cand).days) <= tolerance_days:
            return True
    return False


def _annual_fcf_sbc(cf: Any, target_date: date, max_days: int) -> Optional[float]:
    """Exact audited annual `OCF - CapEx - SBC` matching `target_date` within `max_days`."""
    ocf_pts = _annual_points(cf, "operating_cash_flow")
    cap_pts = _annual_points(cf, "capex")
    sbc_pts = _annual_points(cf, "stock_based_compensation")

    def _closest(pts: List[Tuple[str, float]]) -> Optional[Tuple[int, float]]:
        best: Optional[Tuple[int, float]] = None
        for e, v in pts:
            diff = abs((date.fromisoformat(e) - target_date).days)
            if diff <= max_days and (best is None or diff < best[0]):
                best = (diff, v)
        return best

    ocf = _closest(ocf_pts)
    cap = _closest(cap_pts)
    sbc = _closest(sbc_pts)
    if ocf is None or cap is None or sbc is None:
        return None
    return ocf[1] - cap[1] - sbc[1]


def _match_actual_period(
    cf: Any,
    target_end: str,
    tolerance_days: Optional[int] = None,
    fcf_tolerance_days: Optional[int] = None,
) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[str]]:
    """Find reported 12m revenue & FCF-SBC margin matching `target_end` within `tolerance_days`.

    Prefers audited annual (`10-K`/`20-F`) values when `target_end` coincides with a fiscal year-end
    (avoiding quarterly capex proration and surviving missing Q4 tags), otherwise uses 4-quarter TTM.
    Returns `(revenue, margin, matched_end, source)` where `source` is `'10-K'` or `'TTM'`.
    """
    cfg = _track_cfg()
    tol = int(cfg["match_tolerance_days"]) if tolerance_days is None else int(tolerance_days)
    fcf_tol = int(cfg["fcf_match_tolerance_days"]) if fcf_tolerance_days is None else int(fcf_tolerance_days)
    try:
        td = date.fromisoformat(target_end[:10])
    except ValueError:
        return None, None, None, None

    best_ann: Optional[Tuple[int, str, float]] = None
    for e, v in _annual_points(cf, "revenue"):
        if v <= 0:
            continue
        diff = abs((date.fromisoformat(e) - td).days)
        if diff <= tol and (best_ann is None or diff < best_ann[0]):
            best_ann = (diff, e, v)

    rev_q = S.quarters(cf, "revenue")
    best_ttm: Optional[Tuple[int, str, float]] = None
    for k in range(0, max(0, len(rev_q) - 3)):
        rt = S.ttm(rev_q, k)
        if not rt or rt[1] <= 0:
            continue
        diff = abs((date.fromisoformat(rt[0][:10]) - td).days)
        if diff <= tol and (best_ttm is None or diff < best_ttm[0]):
            best_ttm = (diff, rt[0], float(rt[1]))

    if best_ann is None and best_ttm is None:
        return None, None, None, None

    if best_ann is not None and (best_ttm is None or best_ann[0] <= best_ttm[0] + 7):
        matched_end, rev_val, source = best_ann[1], best_ann[2], "10-K"
    else:
        assert best_ttm is not None
        matched_end, rev_val, source = best_ttm[1], best_ttm[2], "TTM"

    md = date.fromisoformat(matched_end[:10])
    margin_val: Optional[float] = None
    if source == "10-K":
        ann_fcf = _annual_fcf_sbc(cf, md, fcf_tol)
        if ann_fcf is not None:
            margin_val = ann_fcf / rev_val
    if margin_val is None:
        fcf_q = N._fcf_sbc(cf)
        for k in range(0, max(0, len(fcf_q) - 3)):
            ft = S.ttm(fcf_q, k)
            if ft and abs((date.fromisoformat(ft[0][:10]) - md).days) <= fcf_tol:
                margin_val = float(ft[1]) / rev_val
                break
    if margin_val is None and source == "TTM":
        ann_fcf = _annual_fcf_sbc(cf, md, fcf_tol)
        if ann_fcf is not None:
            margin_val = ann_fcf / rev_val
    return rev_val, margin_val, matched_end, source


def _match_actual_ttm(
    cf: Any,
    target_end: str,
    tolerance_days: Optional[int] = None,
) -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """Back-compat 3-tuple wrapper around `_match_actual_period`."""
    rev, margin, matched_end, _ = _match_actual_period(cf, target_end, tolerance_days=tolerance_days)
    return rev, margin, matched_end


def _compute_interim_progress(
    cf: Any,
    start_as_of: Optional[str],
    start_rev: Optional[float],
    target_end: str,
    base_growth: Optional[float],
    tolerance_days: int,
    fcf_tolerance_days: int,
) -> Optional[Dict[str, Any]]:
    """Interim TTM progress for a pending Year-1 projection once newer SEC filings arrive.

    Strictly informational (never mixed into closed-period error statistics): triggers only when
    the latest reported 12-month period is at least ~1 quarter after `start_as_of` and still
    before `target_end - tolerance_days`.
    """
    if not start_as_of:
        return None
    try:
        start_dt = date.fromisoformat(start_as_of[:10])
        target_dt = date.fromisoformat(target_end[:10])
    except ValueError:
        return None

    rev_q = S.quarters(cf, "revenue")
    ttm0 = S.ttm(rev_q, 0)
    ann_pts = _annual_points(cf, "revenue")
    ann0 = ann_pts[0] if ann_pts else None

    cands: List[Tuple[str, float, bool]] = []
    if ttm0 and ttm0[1] > 0:
        is_fy = any(abs((date.fromisoformat(e) - date.fromisoformat(ttm0[0][:10])).days) <= 7 for e, _ in ann_pts)
        cands.append((ttm0[0][:10], float(ttm0[1]), is_fy))
    if ann0 and ann0[1] > 0:
        cands.append((ann0[0][:10], float(ann0[1]), True))
    if not cands:
        return None
    # Prefer the newest date; on equal/near-equal date prefer audited annual (`10-K`)
    cands.sort(key=lambda x: (x[0], 1 if x[2] else 0), reverse=True)
    latest_end, ttm_rev, is_fiscal_close = cands[0]
    latest_dt = date.fromisoformat(latest_end)

    days_since_start = (latest_dt - start_dt).days
    days_before_target = (target_dt - latest_dt).days
    if days_since_start < 45 or days_before_target <= tolerance_days:
        return None

    quarters_elapsed = min(3, max(1, int(round(days_since_start / 91.25))))
    ttm_margin: Optional[float] = None
    if is_fiscal_close:
        ann_fcf = _annual_fcf_sbc(cf, latest_dt, fcf_tolerance_days)
        if ann_fcf is not None:
            ttm_margin = ann_fcf / ttm_rev
    if ttm_margin is None:
        fcf_q = N._fcf_sbc(cf)
        for k in range(0, max(0, len(fcf_q) - 3)):
            ft = S.ttm(fcf_q, k)
            if ft and abs((date.fromisoformat(ft[0][:10]) - latest_dt).days) <= fcf_tolerance_days:
                ttm_margin = float(ft[1]) / ttm_rev
                break

    cum_growth = (ttm_rev / start_rev - 1.0) if (start_rev and start_rev > 0) else None
    gap_vs_y1 = (cum_growth - base_growth) if (cum_growth is not None and base_growth is not None) else None
    return {
        "latest_end": latest_end,
        "quarters_elapsed": quarters_elapsed,
        "is_fiscal_close": is_fiscal_close,
        "ttm_rev": ttm_rev,
        "ttm_margin": ttm_margin,
        "cum_growth_vs_start": cum_growth,
        "gap_vs_base_y1": gap_vs_y1,
    }


def _compound_path(rates: Sequence[Any], years: int) -> Optional[float]:
    if years <= 0 or len(rates) < years:
        return None
    prod = 1.0
    for r in rates[:years]:
        if r is None:
            return None
        v = float(r)
        if v <= -1.0:
            return None
        prod *= 1.0 + v
    return (prod ** (1.0 / years)) - 1.0


def _extract_growth_pathways(tri: Optional[Dict[str, Any]], year: int) -> Dict[str, Optional[float]]:
    """Extract horizon-matched annualized growth (0 -> Year `year`) for the 3 current DEEP pathways:
    Vía 1 (bottom_up, 1-2y only), Vía 2 (calibrated_model only), Vía 3 (historical analogs)."""
    out: Dict[str, Optional[float]] = {
        "v1_cagr": None,
        "v2_cagr": None,
        "v3_cagr": None,
        "v2_margin_5y": None,
    }
    if not isinstance(tri, dict) or year < 1 or year > 5:
        return out

    bu = tri.get("bottom_up") or {}
    if year == 1 and bu.get("y1") is not None:
        out["v1_cagr"] = float(bu["y1"])
    elif year == 2:
        if bu.get("cagr_2y") is not None:
            out["v1_cagr"] = float(bu["cagr_2y"])
        elif bu.get("y1") is not None and bu.get("y2") is not None:
            out["v1_cagr"] = _compound_path([bu["y1"], bu["y2"]], 2)

    cal = tri.get("calibrated_model")
    if isinstance(cal, dict):
        path = cal.get("path_a1_a5") or []
        if year == 1:
            out["v2_cagr"] = float(path[0]) if path and path[0] is not None else None
        elif year == 2:
            out["v2_cagr"] = float(cal["cagr_2y"]) if cal.get("cagr_2y") is not None else _compound_path(path, 2)
        elif year in (3, 4):
            out["v2_cagr"] = _compound_path(path, year)
        elif year == 5:
            out["v2_cagr"] = float(cal["cagr_5y_p50"]) if cal.get("cagr_5y_p50") is not None else _compound_path(path, 5)
        if cal.get("margin_5y_p50") is not None:
            out["v2_margin_5y"] = float(cal["margin_5y_p50"])

    hist = tri.get("historical")
    if isinstance(hist, dict):
        crv = hist.get("curve5") or []
        if year == 1:
            v3 = hist.get("y1_p50") if hist.get("y1_p50") is not None else (crv[0] if crv else None)
            out["v3_cagr"] = float(v3) if v3 is not None else None
        elif year == 2:
            v3 = hist.get("y2_p50") if hist.get("y2_p50") is not None else _compound_path(crv, 2)
            out["v3_cagr"] = float(v3) if v3 is not None else None
        elif year in (3, 4):
            out["v3_cagr"] = _compound_path(crv, year)
        elif year == 5:
            v3 = hist.get("cagr_5y_p50") if hist.get("cagr_5y_p50") is not None else _compound_path(crv, 5)
            out["v3_cagr"] = float(v3) if v3 is not None else None

    return out


def _pathway_scorecard(closed_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aggregate accuracy (MAE, median signed bias, closest-pathway wins) across closed periods."""
    board: List[Dict[str, Any]] = []
    for key, label in _PATHWAY_META:
        errs = [float(r[f"err_{key}"]) for r in closed_rows if r.get(f"err_{key}") is not None]
        wins = sum(1 for r in closed_rows if r.get("closest_pathway") == key)
        board.append({
            "key": key,
            "label": label,
            "count": len(errs),
            "mae": statistics.mean(abs(e) for e in errs) if errs else None,
            "median_error": statistics.median(errs) if errs else None,
            "wins": wins,
        })
    return board


def load_projection_calibration(
    conn: sqlite3.Connection,
    cutoff: Optional[str] = None,
    include_controls: bool = False,
    include_xbrl: bool = True,
) -> Dict[str, Any]:
    """Fase 7.2: compare DEEP `projection` rows (`bear`/`base`/`bull`) and the 3 stored growth
    pathways (`result.growth_triangulation`) against subsequent reported SEC XBRL actuals."""
    from src.financials import store
    from src.deep.current import current_analyses, ever_current_analyses

    cfg = _track_cfg()
    tol_days = int(cfg["match_tolerance_days"])
    fcf_tol_days = int(cfg["fcf_match_tolerance_days"])
    bias_band = float(cfg["bias_neutral_band"])
    opt_upside = float(cfg["optimistic_base_upside"])

    ref_dt = cutoff or date.today().isoformat()
    ref_date = date.fromisoformat(ref_dt[:10])
    close_cutoff_iso = ref_date.isoformat()

    analyses = current_analyses(conn, cutoff=ref_dt, exclude_controls=not include_controls)
    if not include_controls:
        analyses = [a for a in analyses if not _is_control_run(a["run_dir"])]
    current_ids = {int(a["id"]) for a in analyses}
    current_sorted = sorted([dict(a) for a in analyses], key=lambda a: (a["cutoff"], a["ticker"] or ""), reverse=True)
    # The scorecard keeps the original prediction: every analysis that was the current one at some date counts,
    # and for each company, strategy and period only the earliest prediction is scored (a later DEEP review
    # never replaces it). Oldest first, so the first one seen for a period is the original.
    selected = [dict(a) for a in ever_current_analyses(conn, cutoff=ref_dt, exclude_controls=not include_controls)
                if include_controls or not _is_control_run(a["run_dir"])]
    seen_periods: dict[tuple[str, str], list[date]] = {}
    closed_rows: List[Dict[str, Any]] = []
    pending_rows: List[Dict[str, Any]] = []
    cf_cache: Dict[str, Any] = {}
    fcal_cache: Dict[str, Dict[str, Any]] = {}

    def _get_cf_and_fcal(cik: str) -> Tuple[Any, Dict[str, Any]]:
        if cik not in cf_cache:
            try:
                cf_cache[cik] = store.load(cik, ref_dt)
            except Exception:
                cf_cache[cik] = None
            cf = cf_cache[cik]
            if cf is not None:
                def available(fact):
                    return fact.end <= ref_dt and (fact.filed or "") <= ref_dt
                cf_cache[cik] = replace(
                    cf,
                    annual={k: {d: f for d, f in rows.items() if available(f)} for k, rows in cf.annual.items()},
                    quarters={k: [f for f in rows if available(f)] for k, rows in cf.quarters.items()},
                )
            fcal_cache[cik] = _detect_fiscal_calendar(cf_cache[cik]) if cf_cache[cik] is not None else {
                "end_month": None, "end_day": None, "is_52_53_week": False, "label": "", "latest_annual_end": None,
            }
        return cf_cache[cik], fcal_cache[cik]

    # Batch-load projections, scenario values, numbers.base and growth_triangulation in 3 queries total
    sel_aids = [int(a["id"]) for a in selected]
    projs_by_aid: Dict[int, List[sqlite3.Row]] = {}
    scens_by_aid: Dict[int, Dict[str, Any]] = {}
    num_base_by_aid: Dict[int, Dict[str, Any]] = {}
    tri_by_aid: Dict[int, Dict[str, Any]] = {}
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
        for rr in conn.execute(
            f"SELECT analysis_id, name, content FROM result "
            f"WHERE analysis_id IN ({marks}) AND name IN ('growth_triangulation', 'numbers')",
            tuple(sel_aids),
        ).fetchall():
            try:
                parsed = json.loads(rr["content"])
            except Exception:
                continue
            aid_k = int(rr["analysis_id"])
            if rr["name"] == "growth_triangulation" and isinstance(parsed, dict):
                tri_by_aid[aid_k] = parsed
            elif rr["name"] == "numbers" and isinstance(parsed, dict):
                nb = parsed.get("base")
                if isinstance(nb, dict):
                    num_base_by_aid[aid_k] = nb

    for a in selected:
        aid = int(a["id"])
        projs = projs_by_aid.get(aid) or []
        by_year: Dict[int, Dict[str, sqlite3.Row]] = {}
        for pr in projs:
            by_year.setdefault(int(pr["year"]), {})[pr["scenario"]] = pr

        nb = num_base_by_aid.get(aid) or {}
        tri = tri_by_aid.get(aid)
        start_rev: Optional[float] = float(nb["revenue"]) if nb.get("revenue") else None
        start_as_of: Optional[str] = str(nb["as_of"])[:10] if nb.get("as_of") else (
            str(a.get("facts_as_of") or "")[:10] or None
        )
        # Fallback start revenue from Year-1 base row when `result.numbers` is absent (e.g. minimal unit tests)
        if start_rev is None and 1 in by_year and "base" in by_year[1]:
            b1 = by_year[1]["base"]
            if b1["revenue"] is not None and b1["growth"] is not None and (1.0 + float(b1["growth"])) > 0:
                start_rev = float(b1["revenue"]) / (1.0 + float(b1["growth"]))

        for yr, sc_map in sorted(by_year.items()):
            base_r = sc_map.get("base")
            if not base_r or not base_r["period_end"]:
                continue
            pend = str(base_r["period_end"])[:10]
            pair = (a["cik"], str(a.get("strategy_id") or "").upper())
            try:
                projected_end = date.fromisoformat(pend)
            except ValueError:
                projected_end = None
            if projected_end:
                # A 53-week close can move a few days between two forecasts of the same period.
                prior = seen_periods.setdefault(pair, [])
                if any(abs((projected_end - end).days) <= tol_days for end in prior):
                    continue
                prior.append(projected_end)
            bear_r, bull_r = sc_map.get("bear"), sc_map.get("bull")
            base_rev_f = float(base_r["revenue"]) if base_r["revenue"] is not None else None
            base_g_f = float(base_r["growth"]) if base_r["growth"] is not None else None
            if yr == 1:
                base_cagr = base_g_f if base_g_f is not None else (
                    (base_rev_f / start_rev - 1.0) if (base_rev_f and start_rev and start_rev > 0) else None
                )
            elif base_rev_f and start_rev and start_rev > 0 and base_rev_f > 0:
                base_cagr = (base_rev_f / start_rev) ** (1.0 / yr) - 1.0
            else:
                base_cagr = None

            pw = _extract_growth_pathways(tri, yr)

            # Load local XBRL facts lazily only when needed (closed window or pending Year 1)
            cf = None
            fcal: Dict[str, Any] = {"end_month": None, "end_day": None, "is_52_53_week": False, "label": "", "latest_annual_end": None}
            if include_xbrl and (pend <= close_cutoff_iso or yr == 1):
                cf, fcal = _get_cf_and_fcal(a["cik"])

            rec: Dict[str, Any] = {
                "analysis_id": aid,
                "cik": a["cik"],
                "ticker": (a["ticker"] or "").upper(),
                "name": a.get("name") or a["ticker"],
                "strategy_id": a.get("strategy_id") or "",
                "strategy_label": strategy_label(a.get("strategy_id") or "", conn=conn),
                "analysis_cutoff": str(a["cutoff"])[:10],
                "revised": aid not in current_ids,
                "start_as_of": start_as_of,
                "start_rev": start_rev,
                "year": yr,
                "period_end": pend,
                "fiscal_year_end_label": fcal["label"],
                "is_52_53_week": bool(fcal["is_52_53_week"]),
                "aligns_fiscal_year": _aligns_fiscal_year(pend, fcal, tol_days) if fcal["label"] else None,
                "bear_rev": float(bear_r["revenue"]) if (bear_r and bear_r["revenue"] is not None) else None,
                "base_rev": base_rev_f,
                "bull_rev": float(bull_r["revenue"]) if (bull_r and bull_r["revenue"] is not None) else None,
                "base_growth": base_g_f,
                "base_cagr": base_cagr,
                "v1_cagr": pw["v1_cagr"],
                "v2_cagr": pw["v2_cagr"],
                "v3_cagr": pw["v3_cagr"],
                "v2_margin_5y": pw["v2_margin_5y"],
                "bear_margin": float(bear_r["fcf_margin"]) if (bear_r and bear_r["fcf_margin"] is not None) else None,
                "base_margin": float(base_r["fcf_margin"]) if base_r["fcf_margin"] is not None else None,
                "bull_margin": float(bull_r["fcf_margin"]) if (bull_r and bull_r["fcf_margin"] is not None) else None,
            }

            if projected_end and pend <= close_cutoff_iso and cf is not None:
                act_rev, act_m, act_end, act_src = _match_actual_period(
                    cf, pend, tolerance_days=tol_days, fcf_tolerance_days=fcf_tol_days,
                )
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
                        "optimistic" if (rev_err is not None and rev_err < -bias_band)
                        else "conservative" if (rev_err is not None and rev_err > bias_band)
                        else "in_line"
                    )
                    actual_cagr = (
                        ((act_rev / start_rev) ** (1.0 / yr) - 1.0)
                        if (start_rev and start_rev > 0 and act_rev > 0)
                        else None
                    )
                    errs_map: Dict[str, Optional[float]] = {}
                    for pk, field in (("base", "base_cagr"), ("v1", "v1_cagr"), ("v2", "v2_cagr"), ("v3", "v3_cagr")):
                        pred_v = rec.get(field)
                        errs_map[pk] = (actual_cagr - pred_v) if (actual_cagr is not None and pred_v is not None) else None
                    closest_pw = None
                    avail_pw = [(abs(errs_map[pk]), idx, pk) for idx, pk in enumerate(("base", "v2", "v1", "v3")) if errs_map[pk] is not None]
                    if avail_pw:
                        avail_pw.sort()
                        closest_pw = avail_pw[0][2]

                    rec.update({
                        "actual_end": act_end,
                        "actual_source": act_src,
                        "actual_rev": act_rev,
                        "actual_margin": act_m,
                        "actual_cagr": actual_cagr,
                        "rev_error_pct": rev_err,
                        "margin_error_pts": m_err,
                        "in_band_rev": in_rev,
                        "in_band_margin": in_m,
                        "bias": bias,
                        "err_base": errs_map["base"],
                        "err_v1": errs_map["v1"],
                        "err_v2": errs_map["v2"],
                        "err_v3": errs_map["v3"],
                        "closest_pathway": closest_pw,
                    })
                    closed_rows.append(rec)
                    continue

            rec["days_to_close"] = (projected_end - ref_date).days if projected_end else None
            if yr == 1 and cf is not None:
                rec["interim"] = _compute_interim_progress(
                    cf, start_as_of, start_rev, pend, rec["base_cagr"], tol_days, fcf_tol_days,
                )
            else:
                rec["interim"] = None
            pending_rows.append(rec)

    pending_rows.sort(key=lambda x: (x["period_end"], x["ticker"]))
    closed_rows.sort(key=lambda x: (x["analysis_cutoff"], x["ticker"]), reverse=True)
    rev_errs = [r["rev_error_pct"] for r in closed_rows if r["rev_error_pct"] is not None]
    m_errs = [r["margin_error_pts"] for r in closed_rows if r["margin_error_pts"] is not None]
    rev_bands = [r["in_band_rev"] for r in closed_rows if r["in_band_rev"] is not None]
    m_bands = [r["in_band_margin"] for r in closed_rows if r["in_band_margin"] is not None]
    scorecard = _pathway_scorecard(closed_rows)
    pending_y1 = [r for r in pending_rows if r["year"] == 1]

    # Collect initial implied upside distribution on current analyses (transparent optimism check)
    upside_notes: List[Dict[str, Any]] = []
    for a in current_sorted:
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
            "base_optimistic": n_mid is not None and (n_mid / px - 1.0) > opt_upside,
            "bull_vs_price": (u_mid / px - 1.0) if u_mid is not None else None,
        })

    return {
        "ref_date": ref_dt,
        "total_analyses": len(current_sorted),
        "scored_analyses": len(selected),
        "closed": closed_rows,
        "pending": pending_rows,
        "pending_y1": pending_y1,
        "upside_notes": upside_notes,
        "pathway_scorecard": scorecard,
        "summary": {
            "closed_count": len(closed_rows),
            "pending_count": len(pending_rows),
            "interim_y1_count": sum(1 for r in pending_y1 if r.get("interim")),
            "median_rev_error_pct": statistics.median(rev_errs) if rev_errs else None,
            "median_margin_error_pts": statistics.median(m_errs) if m_errs else None,
            "in_band_rev_pct": (sum(1 for b in rev_bands if b) / len(rev_bands)) if rev_bands else None,
            "in_band_margin_pct": (sum(1 for b in m_bands if b) / len(m_bands)) if m_bands else None,
            "optimism_share_rev": (sum(1 for e in rev_errs if e < -bias_band) / len(rev_errs)) if rev_errs else None,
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
