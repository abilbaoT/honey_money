"""Thin read-only data loaders for the federales web UI.

Reads state and results strictly from SQLite (`data/federales.db`) and reuses existing engine
helpers without duplicating any financial or strategy calculation.
"""
from datetime import date, timedelta
import html
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from src import i18n
from src.db import connect, resolve_path
from src.i18n import choose
from src.labels import (
    all_strategies,
    default_strategy_id,
    risk_level_label,
    strategy_choices,
    strategy_label as _reg_strategy_label,
    thesis_state_word,
    valid_strategy_ids,
)
from src.scoring.selection import selection_config
from src.deep import fmt as F
from src.deep import html_report as HR
from src.deep import llm as deep_llm
from src.deep import report as R
from src.deep.config import default_profile, load as load_deep_cfg, strategy_profile
from src.deep.valuation import maximum_acceptable_price
from src.portfolio.market import sector_label
from src.screening.config.settings import settings
from src.technical import report as TR


REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _db_path() -> Path:
    from src import db

    return db.db_path()


def _connect_if_exists() -> Optional[sqlite3.Connection]:
    p = _db_path()
    if not p.is_file():
        return None
    return connect(p)


def strategy_label(strategy_id: Optional[str]) -> str:
    """The one display name of a strategy (single source in src/strategy_registry.py)."""
    return _reg_strategy_label(strategy_id)


def list_strategies(include_inactive: bool = False) -> List[Dict[str, Any]]:
    return [s.as_dict() for s in all_strategies(include_inactive=include_inactive)]


def llm_queue_state(running: bool) -> Dict[str, Any]:
    """What the assistant still has to answer, the answers no run has picked up yet, whether a task
    is running, and whether the LLM mode is active in Ajustes."""
    from src.deep import agent

    llm_on = deep_llm.is_llm_enabled()
    return {
        "queue": pending_llm_queue(),
        "answered": deep_llm.answered(),
        "running": running,
        "llm_enabled": llm_on,
        "mode": deep_llm.mode(),
        "mode_label": deep_llm.mode_label(deep_llm.mode()),
        "agent_label": agent.choices().get(agent.chosen(), ""),
    }


def pending_llm_queue() -> List[Dict[str, Any]]:
    qdir = deep_llm.queue_dir()
    if not qdir.is_dir():
        return []
    items = []
    for p in sorted(qdir.glob("*.request.json")):
        if (qdir / p.name.replace(".request.json", ".response.json")).is_file():
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            items.append({
                "key": p.name.replace(".request.json", ""),
                "stage": raw.get("stage", ""),
                "ticker": raw.get("ticker", ""),
                "file": p.name,
            })
        except Exception:
            items.append({"key": p.stem, "stage": "", "ticker": "", "file": p.name})
    return items


# ---------------------------------------------------------------------------
# Macro (100 % from SQLite `macro_snapshot`)
# ---------------------------------------------------------------------------

def _slice_series(pts: List[Any], cutoff: str, years: int) -> List[Tuple[str, Any]]:
    if not pts:
        return []
    start_iso = ""
    if cutoff and years > 0:
        try:
            start_iso = (date.fromisoformat(cutoff) - timedelta(days=365 * years)).isoformat()
        except ValueError:
            start_iso = ""
    out: List[Tuple[str, Any]] = []
    for item in pts:
        if not item or len(item) < 2:
            continue
        dt = str(item[0])[:10]
        if start_iso and dt < start_iso:
            continue
        if cutoff and dt > cutoff:
            continue
        out.append((dt, item[1]))
    return out


def _latest_review_run(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    try:
        rr = conn.execute(
            "SELECT * FROM review_run ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not rr:
            return None
        items = [
            dict(r) for r in conn.execute(
                "SELECT * FROM review_run_item WHERE review_run_id = ? ORDER BY outcome, ticker",
                (rr["id"],),
            ).fetchall()
        ]
        return {
            **dict(rr),
            "price_only_items": [i for i in items if i["outcome"] == "price_only"],
            "entry_hit_items": [i for i in items if i["outcome"] == "entry_level_hit"],
            "deep_required_items": [i for i in items if i["outcome"] == "deep_required"],
            "unchanged_items": [i for i in items if i["outcome"] == "unchanged"],
        }
    except sqlite3.OperationalError:
        return None


def legacy_commission_preview() -> Optional[Dict[str, Any]]:
    """Ajustes: a default commission an earlier version saved in USD, with its EUR value at the latest rate."""
    from src import user_settings
    from src.portfolio.market import fetch_eurusd, fx_on_date

    usd = user_settings.legacy_commission_usd()
    if usd is None:
        return None
    today = date.today().isoformat()
    try:
        fx_df = fetch_eurusd(today, online=False)
    except Exception:
        fx_df = None
    fx = fx_on_date(fx_df, today) if fx_df is not None else None
    fx_date = None
    if fx and fx_df is not None and not fx_df.empty:
        prior = fx_df[fx_df["date"] <= today]
        fx_date = str(prior["date"].iloc[-1]) if not prior.empty else None
    return {"usd": usd, "fx": fx, "fx_date": fx_date, "eur": round(usd / fx, 2) if fx else None}


def load_macro_view(cutoff: Optional[str] = None, years: int = 3) -> Dict[str, Any]:
    conn = _connect_if_exists()
    if conn is None:
        return {"available": False, "cutoffs": [], "selected": None, "snap": None, "charts": {}, "last_review_run": None}
    try:
        cutoffs = [str(r["cutoff"]) for r in conn.execute("SELECT cutoff FROM macro_snapshot ORDER BY cutoff DESC").fetchall()]
        selected = cutoff if (cutoff and cutoff in cutoffs) else (cutoffs[0] if cutoffs else None)
        last_rr = _latest_review_run(conn)
        if not selected:
            return {"available": False, "cutoffs": [], "selected": None, "snap": None, "charts": {}, "last_review_run": last_rr}

        row = conn.execute("SELECT payload_json, charts_json FROM macro_snapshot WHERE cutoff = ?", (selected,)).fetchone()
        from src.macro.engine import localize_macro_snapshot

        snap = localize_macro_snapshot(json.loads(row["payload_json"]))
        ch_raw = json.loads(row["charts_json"] or "{}")
        # The last complete reading is the one automatic decisions use; an incomplete one is shown as such.
        complete_row = conn.execute(
            "SELECT cutoff, payload_json FROM macro_snapshot WHERE complete = 1 AND cutoff <= ? "
            "ORDER BY cutoff DESC LIMIT 1", (selected,),
        ).fetchone()
        is_complete = snap.get("complete", True) is not False
        complete_snap = snap if is_complete else (
            localize_macro_snapshot(json.loads(complete_row["payload_json"])) if complete_row else None)

        charts = {
            "rates": {
                "us10y": _slice_series(ch_raw.get("us10y") or [], selected, years),
                "real10y": _slice_series(ch_raw.get("real10y") or [], selected, years),
            },
            "credit": {
                "hy": _slice_series(ch_raw.get("hy") or [], selected, years),
                "bbb": _slice_series(ch_raw.get("bbb") or [], selected, years),
            },
            "curve": {"curve": _slice_series(ch_raw.get("curve") or [], selected, years)},
            "vix": {
                "vix": _slice_series(ch_raw.get("vix") or [], selected, years),
                "vix3m": _slice_series(ch_raw.get("vix3m") or [], selected, years),
            },
            "spy": {
                "spy": _slice_series(ch_raw.get("spy") or [], selected, years),
                "sma200": _slice_series(ch_raw.get("spy_sma200") or [], selected, years),
            },
        }
        return {
            "available": True,
            "cutoffs": cutoffs,
            "selected": selected,
            "years": years,
            "snap": snap,
            "complete": is_complete,
            "complete_snap": complete_snap,
            "last_complete_cutoff": complete_row["cutoff"] if complete_row else None,
            "charts": charts,
            "last_review_run": last_rr,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# FAST
# ---------------------------------------------------------------------------

_TEN_K_FIGURES_ES = {
    "revenue": "ingresos", "operating_income": "beneficio operativo", "net_income": "beneficio neto",
    "operating_cash_flow": "flujo operativo", "capex": "inversión", "cash_and_equivalents": "caja",
    "total_assets": "activo total", "shares_diluted_weighted_avg": "acciones diluidas",
    "financial_debt": "deuda financiera", "fcf": "flujo de caja libre",
}

_FAST_REASONS_ES = [
    (r"rank (\d+): auto DEEP \(combined ([\d.]+) >= ([\d.]+)\)", r"Puesto \1: DEEP automático (puntuación \2 ≥ \3)"),
    (r"rank (\d+): combined ([\d.]+) >= ([\d.]+), capped at top (\d+) auto \(eligible manually\)",
     r"Puesto \1: puntuación \2 ≥ \3, pero fuera de las \4 automáticas (elegible a mano)"),
    (r"rank (\d+): eligible manually \(([\d.]+) <= ([\d.]+) < ([\d.]+)\)", r"Puesto \1: elegible a mano (puntuación \3, entre \2 y \4)"),
    (r"rank (\d+): combined ([\d.]+) < ([\d.]+) \(blocked for new DEEP\)", r"Puesto \1: puntuación \2 < \3 (sin DEEP nuevo)"),
    (r"rank (\d+): outside the (\d+) selected", r"Puesto \1: fuera de las \2 seleccionadas"),
    (r"rank (\d+) of (\d+) eligible", r"Puesto \1 de \2 elegibles"),
    (r"quality coverage incomplete \(a pillar without enough data\)", "calidad incompleta (un pilar sin datos suficientes)"),
    (r"quality ([\d.]+|None) < ([\d.]+)", r"calidad \1 < \2"),
    (r"valuation not computable: enterprise value <= 0", "valoración no calculable: valor de empresa ≤ 0"),
    (r"no valuation score", "sin puntuación de valoración"),
    (r"10-K contrast: (.+) \(to review\)", r"contraste 10-K: \1 (a revisar)"),
    (r"(\w+) differs from the 10-K", lambda m: f"{_TEN_K_FIGURES_ES.get(m.group(1), m.group(1))} no coincide con el 10-K"),
]

_FAST_REASONS_EN = [
    (r"rank (\d+): auto DEEP \(combined ([\d.]+) >= ([\d.]+)\)", r"Rank \1: auto DEEP (score \2 ≥ \3)"),
    (r"rank (\d+): combined ([\d.]+) >= ([\d.]+), capped at top (\d+) auto \(eligible manually\)",
     r"Rank \1: score \2 ≥ \3, outside top \4 auto cap (manually eligible)"),
    (r"rank (\d+): eligible manually \(([\d.]+) <= ([\d.]+) < ([\d.]+)\)", r"Rank \1: manually eligible (score \3, between \2 and \4)"),
    (r"rank (\d+): combined ([\d.]+) < ([\d.]+) \(blocked for new DEEP\)", r"Rank \1: score \2 < \3 (blocked for new DEEP)"),
    (r"rank (\d+): outside the (\d+) selected", r"Rank \1: outside the \2 selected"),
    (r"rank (\d+) of (\d+) eligible", r"Rank \1 of \2 eligible"),
    (r"quality coverage incomplete \(a pillar without enough data\)", "incomplete quality coverage (a pillar lacks enough data)"),
    (r"quality ([\d.]+|None) < ([\d.]+)", r"quality \1 < \2"),
    (r"no valuation score", "no valuation score"),
    (r"10-K contrast: (.+) \(to review\)", r"10-K check: \1 (to review)"),
]


_FAST_PENALTIES_ES = {
    "restatement": "reexpresión contable", "material_weakness": "debilidad material de control",
    "adverse_icfr": "opinión adversa sobre control interno", "late_filing": "presentación tardía",
    "extreme_leverage": "deuda extrema", "extreme_dilution": "dilución extrema", "serial_dilution": "dilución repetida",
    "chronic_underinvestment": "inversión insuficiente crónica", "debt_funded_payout": "reparto pagado con deuda",
    "low_f_score": "F-score bajo", "operating_loss": "pérdidas operativas", "short_runway": "poca caja para aguantar",
}
_FAST_PENALTIES_EN = {
    "restatement": "accounting restatement", "material_weakness": "material control weakness",
    "adverse_icfr": "adverse ICFR opinion", "late_filing": "late filing",
    "extreme_leverage": "extreme leverage", "extreme_dilution": "extreme dilution", "serial_dilution": "serial dilution",
    "chronic_underinvestment": "chronic underinvestment", "debt_funded_payout": "debt-funded payout",
    "low_f_score": "low F-score", "operating_loss": "operating loss", "short_runway": "short cash runway",
}
_FAST_TERMS_ES = {
    "ASSET_LIGHT": "poco capital", "HIGH_TURNOVER": "alta rotación", "CAPITAL_INTENSIVE": "intensivo en capital",
    "UNKNOWN": "sin clasificar", "MATURE": "madura", "GROWTH": "crecimiento", "MATCH": "coincide",
    "BLOCKED": "bloqueada", "MISMATCH": "no coincide", "NOT_CHECKED": "sin contrastar",
}
_FAST_TERMS_EN = {
    "ASSET_LIGHT": "asset-light", "HIGH_TURNOVER": "high turnover", "CAPITAL_INTENSIVE": "capital-intensive",
    "UNKNOWN": "unclassified", "MATURE": "mature", "GROWTH": "growth", "MATCH": "match",
    "BLOCKED": "blocked", "MISMATCH": "mismatch", "NOT_CHECKED": "not checked",
}


def _fast_term(code: Optional[str]) -> str:
    k = code or ""
    table = _FAST_TERMS_EN if i18n.active_lang() == "en" else _FAST_TERMS_ES
    return table.get(k, k)


def fast_penalties_es(text: str) -> str:
    """FAST penalties («extreme_leverage -16.91; …») localized for display."""
    import re

    is_en = i18n.active_lang() == "en"
    table = _FAST_PENALTIES_EN if is_en else _FAST_PENALTIES_ES

    def one(part: str) -> str:
        name, _, rest = part.strip().partition(" ")
        label = table.get(name, name.replace("_", " "))
        num = rest if is_en else re.sub(r"(\d)\.(\d)", r"\1,\2", rest)
        return f"{label} {num}".strip()

    return "; ".join(one(p) for p in (text or "").split(";") if p.strip())


def fast_reason_es(reason: str) -> str:
    """The FAST selection reason (written in English in the run files) localized for display."""
    import re

    out = reason or ""
    is_en = i18n.active_lang() == "en"
    patterns = _FAST_REASONS_EN if is_en else _FAST_REASONS_ES
    for pat, repl in patterns:
        out = re.sub(pat, repl, out)
    if not is_en:
        out = re.sub(r"(\d)\.(\d)", r"\1,\2", out)
    return out[:1].upper() + out[1:]


def list_fast_runs() -> List[Dict[str, Any]]:
    """Lists FAST runs from SQLite `fast_run` (non-control runs with results, newest first)."""
    conn = _connect_if_exists()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT f.id, f.run_dir, f.run_name, f.strategy_id, f.strategy_key, f.strategy_version, "
            "f.data_cutoff, f.code_commit, f.is_latest "
            "FROM fast_run f "
            "WHERE f.is_control = 0 AND EXISTS (SELECT 1 FROM fast_company_result fr WHERE fr.fast_run_id = f.id) "
            "ORDER BY f.data_cutoff DESC, (f.strategy_id = ?) DESC, f.id DESC",
            (default_strategy_id(),),
        ).fetchall()
        out = []
        for r in rows:
            rname = r["run_name"] or Path(str(r["run_dir"] or "")).name or f"run_{r['id']}"
            out.append({
                "id": int(r["id"]),
                "name": rname,
                "path": str(r["run_dir"] or ""),
                "strategy": r["strategy_key"] or "",
                "strategy_id": r["strategy_id"] or "",
                "strategy_label": strategy_label(r["strategy_id"]),
                "strategy_version": r["strategy_version"] or "",
                "data_cutoff": r["data_cutoff"] or "",
                "code_commit": (r["code_commit"] or "")[:8],
                "is_latest": bool(r["is_latest"]),
            })
        return out
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def load_fast_run_view(run_name: Optional[str] = None) -> Dict[str, Any]:
    from src import state as st

    runs = list_fast_runs()
    selected_meta = next((r for r in runs if r["name"] == run_name), runs[0] if runs else None)
    if not selected_meta:
        return {
            "available": False,
            "runs": [],
            "selected": None,
            "summary": {},
            "companies": [],
            "bias_html": "",
            "strategies": list_strategies(),
        }

    sel_cfg = selection_config(selected_meta["strategy_id"])
    qmin = float(sel_cfg["min_quality"])
    auto_t = float(sel_cfg["auto_threshold"])
    manual_t = float(sel_cfg["manual_threshold"])
    max_auto = int(sel_cfg["max_auto_companies"])
    strat_id = selected_meta["strategy_id"]

    conn = _connect_if_exists()
    if conn is None:
        return {"available": False, "runs": [], "selected": None, "summary": {}, "companies": [], "bias_html": "", "strategies": list_strategies()}

    try:
        fr_meta = conn.execute("SELECT summary_json, bias_html, exclusions_json FROM fast_run WHERE id = ?",
                               (selected_meta["id"],)).fetchone()
        exclusions = json.loads(fr_meta["exclusions_json"]) if fr_meta else []
        saved_summary = json.loads(fr_meta["summary_json"] or "{}") if fr_meta else {}
        bias_html = st.localize_bias_html((fr_meta["bias_html"] or "") if fr_meta else "")

        rows = conn.execute(
            "SELECT * FROM fast_company_result WHERE fast_run_id = ? AND (passed_filter = 1 OR failure_type = 'ENTRY_VETO') "
            "ORDER BY COALESCE(rank, 999999), ticker",
            (selected_meta["id"],),
        ).fetchall()

        # Authoritative per-pair states from `company_strategy_state`
        states_by_cik = {
            s["cik"]: s for s in st.list_states(conn, strategy_id=strat_id)
        }

        # The run's thresholds (an older cut keeps the ones its strategy version applied)
        qmin = float(saved_summary.get("min_quality", qmin))
        auto_t = float(saved_summary.get("auto_threshold", auto_t))
        manual_t = float(saved_summary.get("manual_threshold", manual_t))
        max_auto = int(saved_summary.get("max_auto_companies", max_auto))
        previous = {
            row["cik"]: json.loads(row["pillars_json"])
            for row in conn.execute(
                "SELECT cik, pillars_json FROM fast_company_result WHERE fast_run_id=("
                "SELECT id FROM fast_run WHERE strategy_id=? AND is_control=0 AND data_cutoff<? "
                "ORDER BY data_cutoff DESC, id DESC LIMIT 1)", (strat_id, selected_meta["data_cutoff"])
            )
        }
        companies: List[Dict[str, Any]] = []
        for r in rows:
            qual = r["quality"]
            comb = r["combined"]
            ten_k = (r["ten_k_check"] or "").strip()
            covered = bool(r["covered"])
            pstate = states_by_cik.get(r["cik"])
            veto = r["failure_reasons"] if r["failure_type"] == "ENTRY_VETO" else (pstate or {}).get("entry_veto")
            # The gate the run decided; a later entry veto only closes it
            gate = "blocked" if veto else (r["gate"] or "blocked")

            deep_id = pstate["current_analysis_id"] if pstate else None
            can_rerun = bool(pstate["can_rerun_deep"]) if pstate else False
            in_wl = bool(pstate and pstate["stage"] == "watchlist")
            in_pf = bool(pstate and pstate["stage"] == "portfolio")
            # Single action rule: run DEEP only if eligible and no current DEEP (or rerun explicitly permitted)
            can_send_deep = (gate in ("auto", "manual") and not deep_id) or (bool(deep_id) and can_rerun)

            prior = previous.get(r["cik"], {})
            changes = {k: round(value - prior[k], 2) for k, value in json.loads(r["pillars_json"]).items()
                       if value is not None and prior.get(k) is not None}
            distances = {}
            if comb is not None:
                distances = {"auto": round(comb - auto_t, 2), "manual": round(comb - manual_t, 2)}
            if qual is not None:
                distances["quality"] = round(qual - qmin, 2)
            companies.append({
                "pillar_changes": changes,
                "gate_distances": distances,
                "rank": r["rank"],
                "selected": gate == "auto",
                "gate": gate,
                "cik": r["cik"],
                "covered": covered,
                "ticker": r["ticker"],
                "name": r["name"],
                "quality": qual,
                "quality_before_penalties": r["quality_before_penalties"],
                "penalty_factor": r["penalty_factor"],
                "valuation": r["valuation"],
                "vprof": r["vprof"] if saved_summary.get("vprof_verified") or r["vprof"] != r["valuation"] else None,
                "combined": comb,
                "penalties": fast_penalties_es(r["penalties"] or ""),
                "industry": sector_label(r["industry"]) if r["industry"] else "",
                "business_model": _fast_term(r["business_model"]),
                "life_cycle": _fast_term(r["life_cycle"]),
                "ten_k_check": _fast_term(ten_k),
                "reason": (
                    choose(f"Veto de entrada FAST · {veto}", f"FAST entry veto · {veto}")
                    if veto
                    else fast_reason_es(r["reason"] or "")
                ),
                "deep_id": deep_id,
                "needs_deep_review": bool(pstate.get("needs_deep_review")) if pstate else False,
                "in_watchlist": in_wl,
                "in_portfolio": in_pf,
                "can_send_deep": can_send_deep,
                "stage": pstate["stage"] if pstate else ("fast_candidate" if gate in ("auto", "manual") else "fast_blocked"),
                "stage_label": (
                    pstate["stage_label"]
                    if pstate
                    else (
                        choose("Candidata FAST", "FAST candidate")
                        if gate in ("auto", "manual")
                        else choose("Descartada en FAST", "Filtered out in FAST")
                    )
                ),
                "allowed_action": pstate["allowed_action"] if pstate else ("run_deep" if gate in ("auto", "manual") else "none"),
                "allowed_action_label": (
                    pstate["allowed_action_label"]
                    if pstate
                    else (
                        choose("Analizar DEEP", "Run DEEP")
                        if gate in ("auto", "manual")
                        else choose("Sin acción", "No action")
                    )
                ),
                "allowed_action_url": pstate["allowed_action_url"] if pstate else "",
            })

        funnel: Dict[str, Any] = {
            "scored": sum(1 for r in rows if r["passed_filter"]),
            "selected": sum(1 for c in companies if c["gate"] == "auto"),
            "manual_eligible": sum(1 for c in companies if c["gate"] == "manual"),
            "blocked": sum(1 for c in companies if c["gate"] == "blocked"),
            "auto_threshold": auto_t,
            "manual_threshold": manual_t,
            "min_quality": qmin,
            "max_auto_companies": max_auto,
            "universe": saved_summary.get("universe"),
            "passed_filter": saved_summary.get("mandate_passed"),
        }

        industries = sorted({c["industry"] for c in companies if c["industry"]})
        from src.fetch.sessions import price_age_sessions
        from src.portfolio.config import load as load_pf_cfg

        px_age = price_age_sessions(selected_meta.get("data_cutoff"), date.today().isoformat())
        max_px_age = int(load_pf_cfg()["market"]["max_price_age_sessions"])
        return {
            "available": True,
            "runs": runs,
            "selected": selected_meta,
            "price_age_sessions": px_age,
            "price_stale": px_age is not None and px_age > max_px_age,
            "max_price_age_sessions": max_px_age,
            "summary": funnel,
            "exclusions": exclusions,
            "inflections": [ticker for ticker, _, _, _, spike in exclusions if spike],
            "companies": companies,
            "industries": industries,
            "bias_html": bias_html,
            "strategies": list_strategies(),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DEEP
# ---------------------------------------------------------------------------

def _stub_fast_run(run_dir: str, strategy_id: str, strategy_version: str, cutoff: str) -> Any:
    """Fallback when the original FAST run directory is no longer on disk (e.g. archived/control)."""
    return SimpleNamespace(
        run_dir=Path(run_dir),
        strategy_id=strategy_id or default_strategy_id(),
        strategy_version=strategy_version or "",
        data_cutoff=cutoff or "",
        get=lambda _key: SimpleNamespace(
            quality=None, quality_before_penalties=None, pillars={}, penalties=(),
            valuation=None, combined=None, rank=None, deep_selected=True,
            selection_reason="", classification={}, record={},
        ),
    )


def _fast_for_analysis(conn: sqlite3.Connection, fast_run_id: Optional[int], fallback_cutoff: str) -> Any:
    """Builds a FastRun-compatible view strictly from SQLite (`fast_run` + `fast_company_result`)."""
    if fast_run_id is None:
        return _stub_fast_run("unknown", default_strategy_id(), "", fallback_cutoff)
    row = conn.execute("SELECT * FROM fast_run WHERE id=?", (fast_run_id,)).fetchone()
    if not row:
        return _stub_fast_run("unknown", default_strategy_id(), "", fallback_cutoff)
    by_key: Dict[str, Any] = {}
    for fr in conn.execute("SELECT * FROM fast_company_result WHERE fast_run_id=?", (fast_run_id,)).fetchall():
        pillars = json.loads(fr["pillars_json"] or "{}")
        obj = SimpleNamespace(
            cik=fr["cik"],
            ticker=fr["ticker"],
            name=fr["name"],
            quality=fr["quality"],
            quality_before_penalties=fr["quality_before_penalties"],
            pillars=pillars,
            penalties=(),
            valuation=fr["valuation"],
            combined=fr["combined"],
            rank=fr["rank"],
            deep_selected=bool(fr["selected"]),
            gate=fr["gate"],
            selection_reason=fr["reason"] or "",
            classification={"industry": fr["industry"], "business_model": fr["business_model"], "life_cycle_adjusted": fr["life_cycle"]},
            record={"ten_k_check": {"status": fr["ten_k_check"]}},
        )
        by_key[fr["cik"]] = obj
        by_key[fr["ticker"].upper()] = obj

    def _get(k: Any) -> Any:
        key = str(k or "")
        return by_key.get(key) or by_key.get(key.upper()) or SimpleNamespace(
            quality=None, quality_before_penalties=None, pillars={}, penalties=(),
            valuation=None, combined=None, rank=None, deep_selected=True,
            selection_reason="", classification={}, record={},
        )

    return SimpleNamespace(
        run_dir=resolve_path(row["run_dir"]) if row["run_dir"] else Path("sqlite"),
        strategy_id=row["strategy_id"] or default_strategy_id(),
        strategy_version=row["strategy_version"] or "",
        data_cutoff=row["data_cutoff"] or fallback_cutoff,
        get=_get,
    )


def _latest_tech_by_pair() -> Dict[Tuple[str, str], Dict[str, Any]]:
    conn = _connect_if_exists()
    if not conn:
        return {}
    try:
        rows = conn.execute(
            "SELECT * FROM technical_plan ORDER BY cutoff ASC, id ASC"
        ).fetchall()
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            out[(str(d["ticker"]).upper(), str(d.get("strategy_id") or ""))] = d
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def list_deep_analyses(strategy_filter: Optional[str] = None, latest_only: bool = True) -> Dict[str, Any]:
    from src.deep.current import current_analyses, in_progress_analyses

    conn = _connect_if_exists()
    if not conn:
        return {"available": False, "rows": [], "strategies": [], "in_progress": [], "queue": pending_llm_queue()}
    try:
        if latest_only:
            all_cur = current_analyses(conn)
            strategies = sorted({r["strategy_id"] for r in all_cur if r["strategy_id"]})
            selected_rows = [r for r in all_cur if not strategy_filter or r["strategy_id"] == strategy_filter]
            cur_done_map = {(str(r["cik"]), str(r["strategy_id"] or "")): r for r in all_cur}
        else:
            all_done = conn.execute(
                "SELECT a.id, a.cik, a.fast_run_id, a.cutoff, a.mode, "
                "COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) AS facts_as_of, a.price, a.deep_config_version, "
                "c.ticker, c.name, c.industry, "
                "a.strategy_id, "
                "f.strategy_version, f.run_dir "
                "FROM analysis a "
                "JOIN company c ON c.cik=a.cik "
                "LEFT JOIN fast_run f ON f.id=a.fast_run_id "
                "WHERE a.stage='done' ORDER BY a.id DESC"
            ).fetchall()
            strategies = sorted({r["strategy_id"] for r in all_done if r["strategy_id"]})
            selected_rows = [r for r in all_done if not strategy_filter or r["strategy_id"] == strategy_filter]
            cur_done_map = {(str(r["cik"]), str(r["strategy_id"] or "")): r for r in current_analyses(conn)}

        in_prog = in_progress_analyses(conn)

        tech_map = _latest_tech_by_pair()
        fast_cache: Dict[int, Any] = {}
        loaded_batch = R._load_batch(conn, [int(r["id"]) for r in selected_rows])
        entries: List[Dict[str, Any]] = []

        for r in selected_rows:
            frid = r["fast_run_id"]
            if frid not in fast_cache:
                fast_cache[frid] = _fast_for_analysis(conn, frid, r["cutoff"])
            fast = fast_cache[frid]
            prof = strategy_profile(r["strategy_id"]) if r["strategy_id"] else default_profile()
            d = loaded_batch.get(int(r["id"])) or R._load(conn, r["id"], profile=prof)
            ans = R.answers(d, fast, prof)
            text = {k: (nr["text"] or "") for k, nr in d["narrative"].items()}
            num = d["res"].get("numbers") or {}
            comp = num.get("comparison") or {}
            mos = num.get("margin_of_safety") or {}
            w_ret = num.get("weighted_return")
            pol = num.get("policy") or {}
            rate = float(pol.get("discount_rate") or prof["scenarios"]["discount_rate"])
            w_col = R.return_color(w_ret, rate)
            rev = d.get("review")
            strengths = d.get("strengths") or []
            s_met = sum(1 for x in strengths if x["met"])

            q_colors = [
                (col if q.get("colored", True) else None)
                for q, (col, _, _) in zip(prof["questions"], ans)
            ]

            tk_u = str(r["ticker"]).upper()
            tech = tech_map.get((tk_u, r["strategy_id"] or "")) or tech_map.get((tk_u, ""))
            entries.append({
                "id": r["id"],
                "cik": r["cik"],
                "ticker": r["ticker"],
                "name": r["name"],
                "industry": r["industry"] or "",
                "strategy_id": r["strategy_id"] or "",
                "strategy_label": strategy_label(r["strategy_id"]),
                "strategy_version": r["strategy_version"] or "",
                "cutoff": r["cutoff"],
                "facts_as_of": r["facts_as_of"],
                "mode": r["mode"] or "llm",
                "mode_label": deep_llm.mode_label(r["mode"]),
                "price": r["price"],
                "weighted_return": w_ret,
                "weighted_return_color": w_col,
                "weighted_value": comp.get("weighted_value"),
                "weighted_change": comp.get("weighted_change"),
                "mos_weighted": mos.get("weighted"),
                "mos_no_growth": mos.get("no_growth"),
                "risk_level": risk_level_label(d["risk_level"]),
                "risk_level_code": d["risk_level"],
                "risk_color": HR._risk_color(d["risk_level"]),
                "risk_detail": R._risk_detail(d, prof),
                "critical_reds": d.get("critical_reds", 0),
                "strengths_met": s_met,
                "strengths_total": len(strengths),
                "headline": R._headline_of(d, text),
                "q_colors": q_colors,
                "review_state": rev["thesis_state"] if rev else None,
                "review_state_color": HR._state_color(rev["thesis_state"]) if rev else "none",
                "alert_level": rev["alert_level"] if rev else None,
                "alert_label": rev["alert_label"] if rev else None,
                "alert_color": HR._alert_color(rev["alert_level"]) if rev else "none",
                "review_price": rev["price"] if rev else None,
                "review_return": rev["implied_return"] if rev else None,
                "review_cutoff": rev["cutoff"] if rev else None,
                "has_technical": bool(tech),
                "tech_status": tech["plan_status"] if tech else None,
                "tech_status_es": (
                    TR.status_label(tech["plan_status"])
                    if (tech and tech["plan_status"])
                    else (tech["plan_status"] if tech else None)
                ),
            })

        entries.sort(key=lambda e: -(e["weighted_return"] if e["weighted_return"] is not None else -999.0))
        for idx, e in enumerate(entries, start=1):
            e["display_rank"] = idx

        live_in_prog = [dict(x) for x in in_prog if not _superseded_unfinished(conn, x, _cur_map=cur_done_map)]

        return {
            "available": True,
            "rows": entries,
            "strategies": strategies,
            "strategy_filter": strategy_filter or "",
            "in_progress": live_in_prog,
            "queue": pending_llm_queue(),
        }
    finally:
        conn.close()


def _deep_explanation(conn, d: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Provenance, ceiling drivers, plausibility revisions and permission of one sheet (never breaks the page)."""
    from src.deep import explain as EX

    try:
        return EX.explanation(conn, d)
    except Exception:
        logging.getLogger(__name__).exception("DEEP explanation failed for analysis %s", d["a"]["id"])
        return None


def load_deep_company_view(analysis_id: int) -> Optional[Dict[str, Any]]:
    conn = _connect_if_exists()
    if not conn:
        return None
    try:
        row = conn.execute(
            "SELECT a.id, a.cik, a.fast_run_id, a.cutoff, a.mode, "
            "COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) AS facts_as_of, "
            "a.strategy_id "
            "FROM analysis a WHERE a.id=?",
            (analysis_id,),
        ).fetchone()
        if not row:
            return None

        fast = _fast_for_analysis(conn, row["fast_run_id"], row["cutoff"])
        prof = strategy_profile(row["strategy_id"]) if row["strategy_id"] else default_profile()
        d = R._load(conn, analysis_id, profile=prof)
        ans = R.answers(d, fast, prof)
        text = {k: (nr["text"] or "") for k, nr in d["narrative"].items()}

        a = d["a"]
        num = d["res"].get("numbers") or {}
        comp = num.get("comparison") or {}
        mos = num.get("margin_of_safety") or {}
        w_ret = num.get("weighted_return")
        pol = num.get("policy") or {}
        rate = float(pol.get("discount_rate") or prof["scenarios"]["discount_rate"])
        w_col = R.return_color(w_ret, rate)

        # 10 questions (summary cards + full detail HTML reusing html_report formatters)
        intro_txt = R._intro_of(d, text) or (ans[0][1] if ans else "")
        questions_view = []
        for i, (q, (color, short, lines)) in enumerate(zip(prof["questions"], ans), start=1):
            colored = q.get("colored", True)
            q_body = intro_txt if i == 1 else text.get(f"q{i}", short)
            full_lines = list(lines) + R.extra_detail_lines(q, d, include_scenario_table=False)
            questions_view.append({
                "num": i,
                "title": i18n.pick(q, "title"),
                "color": color if colored else None,
                "body_html": HR._inline(q_body),
                "short_html": HR._inline(short),
                "detail_html": HR._lines_to_html(full_lines),
            })

        # Structured chart payloads for Apache ECharts + Scenarios tab detail
        scenarios_chart = _build_deep_scenarios_chart(d)
        sensitivity_chart = _build_deep_sensitivity_chart(d)
        projection_chart = _build_deep_projection_chart(d)
        scenarios_detail = _build_deep_scenarios_detail(d)

        # Extra details: one-offs & evidence
        offs = d["res"].get("one_offs") or {}
        one_offs_html = ""
        if offs.get("items") or offs.get("sensitivity"):
            off_lines = [
                choose(
                    f"- {it['concept']}: {F.usd(it.get('cash', it['amount']), 0, True)} pagados en caja, al margen ({it['months']} meses a {it['end']}, "
                    f"[{it['form']}]({it['url']})) — «{it['quote']}»",
                    f"- {it['concept']}: {F.usd(it.get('cash', it['amount']), 0, True)} paid in cash, to margin ({it['months']} months ended {it['end']}, "
                    f"[{it['form']}]({it['url']})) — “{it['quote']}”",
                )
                for it in offs.get("items") or []
            ] + [
                choose(
                    f"- {it['concept']}: {F.usd(it['amount'], 0, True)} sin pago en caja comprobado ({it['cash_basis']}): ajuste cero, solo sensibilidad "
                    f"([{it['form']}]({it['url']})) — «{it['quote']}»",
                    f"- {it['concept']}: {F.usd(it['amount'], 0, True)} without proven cash payment: zero adjustment, sensitivity only "
                    f"([{it['form']}]({it['url']})) — “{it['quote']}”",
                )
                for it in offs.get("sensitivity") or []
            ]
            one_offs_html = HR._lines_to_html(off_lines)
        evidence_html = HR._evidence_items_html(conn, d)
        scenario_table_html = HR._scenario_table_html(d, include_price_row=False, include_footnotes=False)

        # Reviews history
        reviews = []
        for rv in conn.execute("SELECT * FROM review WHERE analysis_id=? ORDER BY id DESC", (analysis_id,)).fetchall():
            pd = json.loads(rv["path_detail"]) if rv["path_detail"] else {}
            reviews.append({
                "id": rv["id"],
                "cutoff": rv["cutoff"],
                "reviewed_at": rv["reviewed_at"],
                "mode": rv["mode"] if "mode" in rv.keys() else ("llm" if rv["llm_key"] else "mechanical"),
                "mode_label": deep_llm.mode_label(rv["mode"] if "mode" in rv.keys() else ("llm" if rv["llm_key"] else "mechanical")),
                "needs_llm_review": bool(rv["needs_llm_review"]) if "needs_llm_review" in rv.keys() else False,
                "reason": rv["reason"],
                "thesis_state": rv["thesis_state"],
                "state_color": HR._state_color(rv["thesis_state"]),
                "alert_level": rv["alert_level"],
                "alert_label": rv["alert_label"],
                "alert_cause": rv["alert_cause"],
                "alert_color": HR._alert_color(rv["alert_level"]),
                "price": rv["price"],
                "price_as_of": rv["price_as_of"] or rv["cutoff"],
                "implied_return": rv["implied_return"],
                "path_note": pd.get("note", choose("sin dato", "no data")),
                "text_html": HR._inline(rv["text"]) if rv["text"] else "",
            })

        # Check matching technical plan for (ticker, strategy_id)
        tech_map = _latest_tech_by_pair()
        tech = tech_map.get((str(a["ticker"]).upper(), fast.strategy_id or "")) or tech_map.get((str(a["ticker"]).upper(), ""))

        # Other analyses for the same ticker (history selector)
        siblings = conn.execute(
            "SELECT a.id, a.cutoff, a.mode, a.strategy_id "
            "FROM analysis a "
            "WHERE a.cik=? AND a.stage='done' ORDER BY a.id DESC",
            (a["cik"],),
        ).fetchall()

        st = d.get("strengths") or []
        s_met = sum(1 for x in st if x["met"])
        amode = row["mode"] or "llm"
        is_mech = amode == "mechanical"
        basic_data = d["res"].get("basic") if is_mech else None
        if basic_data is not None:
            basic_data = {**basic_data, "analysis_id": analysis_id, "cutoff": a["cutoff"], "facts_as_of": row["facts_as_of"]}
            if basic_data.get("mechanical_valuation") and num.get("source"):
                basic_data["mechanical_valuation"]["source"] = num["source"]

        from src.deep.current import pending_llm_triggers, superseded_llm_analysis
        superseded_llm = superseded_llm_analysis(conn, row)
        pending_llm = pending_llm_triggers(conn, a["cik"], fast.strategy_id)

        # Differential reconciliation against previous DEEP of same (cik, strategy_id) (LLM only)
        reconciliation = None
        if not is_mech:
            try:
                from src.deep import reconcile as REC

                reconciliation = REC.load_reconciliation(conn, analysis_id)
            except Exception:
                reconciliation = None

        from src import state as state_mod
        pair_state = state_mod.get_pair_state(conn, a["cik"], fast.strategy_id)

        return {
            "id": analysis_id,
            "pair_state": pair_state,
            "mode": amode,
            "mode_label": deep_llm.mode_label(amode),
            "is_mechanical": is_mech,
            "facts_as_of": row["facts_as_of"],
            "basic": basic_data,
            "superseded_llm": dict(superseded_llm) if superseded_llm else None,
            "pending_llm_triggers": pending_llm,
            "ticker": a["ticker"],
            "name": a["name"],
            "cik": a["cik"],
            "industry": a["industry"] or "",
            "cutoff": a["cutoff"],
            "price": a["price"],
            "config_version": a["deep_config_version"],
            "strategy_id": fast.strategy_id,
            "strategy_version": fast.strategy_version,
            "fast_cutoff": fast.data_cutoff,
            "fast_rank": d["sel"]["rank"] if d["sel"] else None,
            "rank": d["rank"],
            "warnings": [w.lstrip("> ") for w in R._invalid(d)],
            "explain": _deep_explanation(conn, d),
            "headline_html": HR._inline(R._headline_of(d, text)),
            "weighted_return": w_ret,
            "weighted_return_color": w_col,
            "weighted_value": comp.get("weighted_value"),
            "weighted_change": comp.get("weighted_change"),
            "mos": mos,
            "show_mos": "margin_of_safety" in (prof.get("primary_metrics") or []),
            "risk_label": i18n.pick(prof.get("framing") or {}, "danger_short_label", default=choose("Riesgo principal", "Main risk")),
            "risk_level": risk_level_label(d["risk_level"]),
            "risk_level_code": d["risk_level"],
            "risk_color": HR._risk_color(d["risk_level"]),
            "risk_detail": R._risk_detail(d, prof),
            "strengths": st,
            "strengths_met": s_met,
            "strengths_color": "green" if s_met >= 3 else "amber" if s_met >= 2 else "red",
            "questions": questions_view,
            "scenario_table_html": scenario_table_html,
            "scenarios_detail": scenarios_detail,
            "one_offs_html": one_offs_html,
            "evidence_html": evidence_html,
            "reviews": reviews,
            "latest_review": reviews[0] if reviews else None,
            "reconciliation": reconciliation,
            "charts": {
                "scenarios": scenarios_chart,
                "sensitivity": sensitivity_chart,
                "projection": projection_chart,
            },
            "tech": tech,
            "tech_status_es": (
                TR.status_label(tech["plan_status"])
                if (tech and tech["plan_status"])
                else (tech["plan_status"] if tech else None)
            ),
            "siblings": [dict(s) for s in siblings],
        }
    finally:
        conn.close()


_SCEN_EN = {
    "price": "What the price implies",
    "bear": "Bear",
    "base": "Base",
    "bull": "Bull",
}

_VAR_EN = {
    "revenue_growth": "years 1–5 growth",
    "year1_growth": "year 1 growth",
    "half_life_years": "deceleration half-life",
    "fcf_margin": "year 5 margin",
    "margin_terminal": "terminal margin (year 10)",
    "discount_rate": "discount rate",
    "terminal_growth": "terminal growth",
}


def _scen_label(k: str) -> str:
    if i18n.active_lang() == "en":
        return _SCEN_EN.get(k, R.SCEN.get(k, k))
    return R.SCEN.get(k, k)


def _var_label(k: str) -> str:
    if i18n.active_lang() == "en":
        return _VAR_EN.get(k, R.VAR.get(k, k))
    return R.VAR.get(k, k)


def _build_deep_scenarios_chart(d: Dict[str, Any]) -> Dict[str, Any]:
    price = d["a"]["price"]
    num = d["res"].get("numbers") or {}
    prof = d.get("profile") or {}
    items = []
    for k, color in (("bear", "#dc2626"), ("base", "#2563eb"), ("bull", "#16a34a")):
        s = d["scen"].get(k)
        if s:
            items.append({
                "label": _scen_label(k),
                "low": round(s["value_low"], 2),
                "mid": round(s["value_mid"], 2),
                "high": round(s["value_high"], 2),
                "color": color,
            })
    comp = num.get("comparison") or {}
    if comp.get("weighted_value"):
        w = round(comp["weighted_value"], 2)
        items.append({"label": choose("Ponderado", "Weighted"), "low": w, "mid": w, "high": w, "color": "#0ea5e9"})
    if (prof.get("scenarios") or {}).get("show_no_growth_bar", True):
        ngv = d["sig"].get("no_growth_value_per_share")
        if ngv and ngv["value"] is not None:
            v = round(ngv["value"], 2)
            items.append({"label": choose("Sin crec.", "No growth"), "low": v, "mid": v, "high": v, "color": "#d97706"})
    return {"price": round(price, 2) if price else None, "items": items}


def _build_deep_sensitivity_chart(d: Dict[str, Any]) -> Dict[str, Any]:
    sens = (d["res"].get("numbers") or {}).get("sensitivity") or []
    if not sens:
        return {"mid": None, "items": []}
    drivers = set(load_deep_cfg()["valuation"]["sensitivity_drivers"])
    mid = round(sens[0]["mid"], 2)
    items = []
    for s in sens:
        items.append({
            "label": _var_label(s["variable"]),
            "down": round(s["down"], 2),
            "up": round(s["up"], 2),
            "effect_pct": round(s["effect"] * 100, 1),
            "is_driver": s["variable"] in drivers,
        })
    return {"mid": mid, "items": items}


def _build_deep_projection_chart(d: Dict[str, Any]) -> Dict[str, Any]:
    years: List[str] = []
    series: Dict[str, List[Optional[float]]] = {}
    fcf_series: Dict[str, List[Optional[float]]] = {}
    margin_series: Dict[str, List[Optional[float]]] = {}
    for k in ("bear", "base", "bull"):
        rows = [dict(r) for r in (d["proj"].get(k) or [])]
        if rows and not years:
            years = [choose(f"Año {r['year']}", f"Year {r['year']}") for r in rows]
        if rows:
            series[k] = [round(r["revenue"] / 1e6, 1) if r.get("revenue") is not None else None for r in rows]
            fcf_series[k] = [round(r["cash_flow"] / 1e6, 1) if r.get("cash_flow") is not None else None for r in rows]
            margin_series[k] = [round(float(r["fcf_margin"]) * 100, 1) if r.get("fcf_margin") is not None else None for r in rows]
    return {"years": years, "revenue_m": series, "fcf_m": fcf_series, "fcf_margin_pct": margin_series}


def _build_deep_scenarios_detail(d: Dict[str, Any]) -> Dict[str, Any]:
    """Structured quantitative breakdown for the Vista 360° «Escenarios» tab & `/deep/<id>`."""
    num = d["res"].get("numbers") or {}
    sc_map = num.get("scenarios") or {}
    pol = num.get("policy") or {}
    comp = num.get("comparison") or {}
    mos = num.get("margin_of_safety") or {}
    base_num = num.get("base") or {}
    scen_rows = d.get("scen") or {}
    proj = d.get("proj") or {}
    gt = d["res"].get("growth_triangulation") or {}

    base_sc = dict(scen_rows["base"]) if "base" in scen_rows and scen_rows["base"] is not None else {}
    max_acceptable = maximum_acceptable_price(base_sc.get("value_low"), comp.get("weighted_value"))
    ngv_raw = (d.get("sig") or {}).get("no_growth_value_per_share")
    ngv_sig = dict(ngv_raw) if ngv_raw is not None else {}
    no_growth_val = ngv_sig.get("value") if ngv_sig.get("value") is not None else base_num.get("no_growth_value")

    rev_by_rate: List[Dict[str, Any]] = []
    for rk, gv in sorted((num.get("reverse_by_rate") or {}).items(), key=lambda kv: float(kv[0])):
        rev_by_rate.append({"rate": float(rk), "growth": gv})

    # Annual A1..A5 curve across scenarios (bear / base / bull)
    annual_curve: List[Dict[str, Any]] = []
    max_yrs = max((len(proj.get(k) or []) for k in ("bear", "base", "bull")), default=0)
    for idx in range(max_yrs):
        row_out: Dict[str, Any] = {"year": idx + 1, "period_end": None, "scenarios": {}}
        for k in ("bear", "base", "bull"):
            rows_k = proj.get(k) or []
            if idx < len(rows_k):
                rk = dict(rows_k[idx])
                if row_out["period_end"] is None and rk.get("period_end"):
                    row_out["period_end"] = rk["period_end"]
                row_out["scenarios"][k] = {
                    "revenue_m": round(rk["revenue"] / 1e6, 1) if rk.get("revenue") is not None else None,
                    "growth": rk.get("growth"),
                    "fcf_margin": rk.get("fcf_margin"),
                    "cash_flow_m": round(rk["cash_flow"] / 1e6, 1) if rk.get("cash_flow") is not None else None,
                    "eps": rk.get("eps"),
                }
        annual_curve.append(row_out)

    terminal_margins: Dict[str, Any] = {}
    for k in ("bear", "base", "bull"):
        sk = sc_map.get(k) or {}
        if sk.get("margin_terminal") is not None or sk.get("terminal_growth") is not None:
            terminal_margins[k] = {
                "label": _scen_label(k),
                "fcf_margin_y5": sk.get("fcf_margin"),
                "margin_terminal": sk.get("margin_terminal"),
                "terminal_growth": sk.get("terminal_growth"),
                "half_life_years": sk.get("half_life_years"),
            }

    # Growth & margin pathways contrast (purely from stored growth_triangulation, omitting legacy top_down)
    growth_ways: List[Dict[str, Any]] = []
    bu = gt.get("bottom_up") or {}
    if bu.get("y1") is not None or bu.get("y2") is not None or bu.get("cagr_2y") is not None:
        bu_llm = bu.get("llm") or {}
        bu_py = bu.get("python") or {}
        segs = (bu_py.get("segments_sop") or {}).get("segments") or []
        note = (
            choose(f"{len(segs)} segmentos analizados", f"{len(segs)} segments analyzed")
            if segs
            else (bu_py.get("run_rate_detail") or choose("segmentos y ritmo reciente", "segments & recent run-rate"))
        )
        if bu_llm.get("confidence"):
            conf_en = i18n.t(
                f"labels.confidence.{str(bu_llm['confidence']).lower()}",
                lang="en",
                default=str(bu_llm["confidence"]),
            ).lower()
            note += choose(f" · confianza {bu_llm['confidence']}", f" · confidence {conf_en}")
        growth_ways.append({
            "key": "bottom_up",
            "label": choose("Vía 1 · Abajo-arriba (segmentos y pedidos)", "Path 1 · Bottom-up (segments & orders)"),
            "y1": bu.get("y1"),
            "y2_cagr": bu.get("cagr_2y"),
            "cagr_5y": None,
            "range_5y": None,
            "margin_ref": None,
            "note": note,
        })

    cal = gt.get("calibrated_model") or {}
    if cal:
        m_proj = cal.get("margin_projection") or {}
        m_p50 = cal.get("margin_5y_p50") if cal.get("margin_5y_p50") is not None else m_proj.get("margin_p50")
        m_p25 = cal.get("margin_5y_p25") if cal.get("margin_5y_p25") is not None else m_proj.get("margin_p25")
        m_p75 = cal.get("margin_5y_p75") if cal.get("margin_5y_p75") is not None else m_proj.get("margin_p75")
        arch = cal.get("archetype_label") or cal.get("archetype") or ""
        hl = cal.get("half_life_years")
        bits = [
            b
            for b in (
                arch,
                choose(f"semivida {F.num(hl, 1)} a", f"half-life {F.num(hl, 1)}y") if hl else "",
            )
            if b
        ]
        growth_ways.append({
            "key": "calibrated",
            "label": choose("Vía 2 · Modelo general calibrado (sin LLM)", "Path 2 · Calibrated general model (no LLM)"),
            "y1": (cal.get("path_a1_a5") or [None])[0],
            "y2_cagr": cal.get("cagr_2y"),
            "cagr_5y": cal.get("cagr_5y_p50"),
            "range_5y": (cal.get("cagr_5y_p25"), cal.get("cagr_5y_p75")),
            "margin_ref": m_p50,
            "margin_range": (m_p25, m_p75) if (m_p25 is not None and m_p75 is not None) else None,
            "note": " · ".join(bits) or choose("modelo empírico por arquetipo y escala", "empirical model by archetype & scale"),
        })

    hist = gt.get("historical") or {}
    if hist and (hist.get("cagr_5y_p50") is not None or hist.get("y2_p50") is not None):
        k_n = hist.get("k")
        growth_ways.append({
            "key": "historical",
            "label": choose("Vía 3 · Análogos históricos", "Path 3 · Historical analogs"),
            "y1": hist.get("y1_p50"),
            "y2_cagr": hist.get("y2_p50"),
            "cagr_5y": hist.get("cagr_5y_p50"),
            "range_5y": (hist.get("cagr_5y_p25"), hist.get("cagr_5y_p75")),
            "margin_ref": None,
            "note": (
                choose(f"{k_n} comparables históricos similares", f"{k_n} similar historical peers")
                if k_n
                else choose("comparables históricos", "historical peers")
            ),
        })

    base_num_sc = sc_map.get("base") or {}
    if base_num_sc.get("revenue_growth") is not None:
        bear_g = (sc_map.get("bear") or {}).get("revenue_growth")
        bull_g = (sc_map.get("bull") or {}).get("revenue_growth")
        bear_m = (sc_map.get("bear") or {}).get("fcf_margin")
        bull_m = (sc_map.get("bull") or {}).get("fcf_margin")
        growth_ways.append({
            "key": "deep_base",
            "label": choose("Escenario Normal DEEP (adoptado)", "DEEP Base case (adopted)"),
            "y1": base_num_sc.get("year1_growth"),
            "y2_cagr": None,
            "cagr_5y": base_num_sc.get("revenue_growth"),
            "range_5y": (bear_g, bull_g) if (bear_g is not None and bull_g is not None) else None,
            "margin_ref": base_num_sc.get("fcf_margin"),
            "margin_range": (bear_m, bull_m) if (bear_m is not None and bull_m is not None) else None,
            "note": (
                choose(
                    f"crec. terminal {F.pct(base_num_sc['terminal_growth'])}",
                    f"terminal growth {F.pct(base_num_sc['terminal_growth'])}",
                )
                if base_num_sc.get("terminal_growth") is not None
                else choose("escenario central valorado", "central valued scenario")
            ),
            "is_adopted": True,
        })

    return {
        "has_scenarios": bool(sc_map),
        "summary": {
            "price_cutoff": d["a"]["price"],
            "cutoff": d["a"]["cutoff"],
            "weighted_value": comp.get("weighted_value"),
            "weighted_change": comp.get("weighted_change"),
            "weighted_return": num.get("weighted_return"),
            "max_acceptable_price": max_acceptable,
            "mos_weighted": mos.get("weighted"),
            "mos_no_growth": mos.get("no_growth"),
            "no_growth_value": no_growth_val,
            "discount_rate": pol.get("discount_rate"),
            "terminal_growth": pol.get("terminal_growth"),
            "probability_basis": num.get("probability_basis"),
            "reverse_by_rate": rev_by_rate,
            "base_revenue_usd": base_num.get("revenue"),
            "base_margin_fcf_sbc": base_num.get("margin"),
            "base_as_of": base_num.get("as_of"),
        },
        "annual_curve": annual_curve,
        "terminal_margins": terminal_margins,
        "growth_ways": growth_ways,
        "discrepancy": {
            "pts_2y": gt.get("discrepancy_2y_pts"),
            "pts_5y": gt.get("discrepancy_5y_pts"),
            "pts_legacy": gt.get("discrepancy_pts"),
            "high": bool(gt.get("high_discrepancy")),
        },
    }


# ---------------------------------------------------------------------------
# Technical (100 % from SQLite `technical_plan` + `company_strategy_state`)
# ---------------------------------------------------------------------------

def list_technical_plans() -> List[Dict[str, Any]]:
    """Lists latest technical plan per `(cik, strategy_id)` strictly from SQLite."""
    conn = _connect_if_exists()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT tp.*, c.name AS company_name "
            "FROM technical_plan tp LEFT JOIN company c ON c.cik = tp.cik "
            "WHERE tp.cutoff<=? ORDER BY tp.cutoff DESC, tp.id DESC", (date.today().isoformat(),)
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    latest_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in rows:
        pair = (str(r["cik"]), str(r["strategy_id"] or ""))
        if pair in latest_by_pair:
            continue
        plan = json.loads(r["plan_json"]) if r["plan_json"] else {}
        prof = json.loads(r["profile_json"]) if r["profile_json"] else {}
        align = plan.get("price_valuation_alignment") or {}
        fc = plan.get("fundamental_context") or {}
        latest_by_pair[pair] = {
            "id": int(r["id"]),
            "cik": r["cik"],
            "ticker": str(r["ticker"]).upper(),
            "strategy_id": str(r["strategy_id"] or ""),
            "company_name": plan.get("company_name") or r["company_name"] or r["ticker"],
            "cutoff": r["cutoff"],
            "analysis_id": r["analysis_id"],
            "price": r["price"] if r["price"] is not None else align.get("current_price"),
            "max_price": r["max_acceptable_price"] if r["max_acceptable_price"] is not None else align.get("maximum_acceptable_price"),
            "distance_to_max_pct": align.get("distance_to_max_pct"),
            "align_status": align.get("status"),
            "align_es": TR.align_label(align.get("status")) if align.get("status") else "",
            "plan_status": r["plan_status"],
            "plan_status_es": TR.status_label(r["plan_status"]) if r["plan_status"] else "",
            "regime": r["regime"] or (prof.get("regime") or {}).get("value"),
            "regime_es": TR.regime_label(r["regime"]) if r["regime"] else "",
            "reliability": r["technical_reliability"],
            "thesis_state": r["thesis_state"] or fc.get("thesis_state"),
            "alert_level": r["alert_level"] if r["alert_level"] is not None else fc.get("alert_level"),
            "beta": (prof.get("market_sensitivity") or {}).get("beta_2y_weekly"),
            "allow_average_down": bool(r["allow_average_down"]),
            "allow_pyramiding": bool(r["allow_pyramiding"]),
        }

    order_priority = {
        "ENTER_INITIAL": 1,
        "ENTER_PARTIAL": 2,
        "WAIT_FOR_PULLBACK": 3,
        "WAIT_FOR_BREAKOUT": 4,
        "MONITOR_ONLY": 5,
        "PAUSE_FOR_EVENT": 6,
        "NO_VALID_ENTRY": 7,
        "REQUIRE_FUNDAMENTAL_REVIEW": 8,
    }
    out = list(latest_by_pair.values())
    out.sort(key=lambda r: (order_priority.get(r["plan_status"], 99), r["ticker"], r.get("strategy_id", "")))
    return out


def _status_badge_color(plan_status: Optional[str]) -> str:
    if plan_status in ("ENTER_INITIAL", "ENTER_PARTIAL"):
        return "green"
    if plan_status in ("WAIT_FOR_PULLBACK", "WAIT_FOR_BREAKOUT", "MONITOR_ONLY", "PAUSE_FOR_EVENT"):
        return "amber"
    if plan_status in ("REQUIRE_FUNDAMENTAL_REVIEW", "NO_VALID_ENTRY"):
        return "red"
    return "none"


def load_technical_chart_data(ticker: str, cutoff: Optional[str] = None, bars: int = 380) -> Dict[str, Any]:
    from src.technical.fetch import fetch_daily_ohlcv

    df, _, _, _ = fetch_daily_ohlcv(ticker, cutoff or date.today().isoformat(), online=False)
    from src.technical.profile import chart_rows
    from src.technical.config import load

    if df.empty:
        return _technical_chart([])
    for key, window in zip(("sma20", "sma50", "sma200"), ("sma_short", "sma_medium", "sma_long")):
        df[key] = df.close.rolling(load()["indicators"]["trend"][window]).mean()
    return _technical_chart(chart_rows(df, bars))


def _technical_chart(rows: list) -> Dict[str, Any]:
    chart = {key: [] for key in ("candles", "volume", "sma20", "sma50", "sma200")}
    for dt, o, h, low, close, volume, *averages in rows:
        chart["candles"].append({"time": dt, "open": o, "high": h, "low": low, "close": close})
        color = "rgba(22,163,74,0.35)" if close >= o else "rgba(220,38,38,0.35)"
        chart["volume"].append({"time": dt, "value": volume, "color": color})
        for key, value in zip(("sma20", "sma50", "sma200"), averages):
            if value is not None:
                chart[key].append({"time": dt, "value": value})
    return chart


def _profile_chart(ticker, profile, cutoff):
    if "chart_rows" in profile:
        return _technical_chart(profile["chart_rows"])
    return load_technical_chart_data(ticker, cutoff=profile.get("market_data_as_of") or cutoff)


def _localize_tech_text(text: Any) -> str:
    """Translates stored Spanish technical contradictions/invalidation phrases when UI is in English."""
    s = str(text or "")
    if not s or i18n.active_lang() != "en":
        return s
    replacements = [
        ("Tendencia alcista en precio pero fuerza relativa débil frente al S&P 500", "Price in uptrend but weak relative strength vs S&P 500"),
        ("Tendencia bajista activa aunque con sobreventa a corto plazo", "Active downtrend though oversold in the short term"),
        ("Expansión fuerte de volatilidad con estructura poco clara", "Strong volatility expansion with unclear structure"),
        ("Zona técnica rota recientemente (", "Recently broken technical zone ("),
        ("Cierre semanal por debajo de ", "Weekly close below "),
        ("(pérdida del soporte ", "(loss of support "),
        (" con margen de ", " with buffer of "),
    ]
    for es_s, en_s in replacements:
        s = s.replace(es_s, en_s)
    s = re.sub(r" el (\d{4}-\d{2}-\d{2})\)", r" on \1)", s)
    s = re.sub(r"(\d+(?:\.\d+)?) \$", r"$\1", s)
    s = re.sub(r"(\d+),(\d+) ATR", r"\1.\2 ATR", s)
    return s


def _build_technical_panel_payload(
    ticker: str,
    cutoff: Optional[str],
    profile: Dict[str, Any],
    plan: Dict[str, Any],
    explain: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Shared payload builder for `partials/technical_panel.html` (used by `/technical` and `/company/{ticker}`)."""
    if i18n.active_lang() == "en":
        profile = dict(profile)
        if profile.get("contradictions"):
            profile["contradictions"] = [_localize_tech_text(c) for c in profile["contradictions"]]
        plan = dict(plan)
        for wk in ("warnings", "material_warnings"):
            if plan.get(wk):
                plan[wk] = [_localize_tech_text(w) for w in plan[wk]]
        if isinstance(plan.get("technical_invalidation"), dict):
            inv_c = dict(plan["technical_invalidation"])
            for k in ("text", "detail", "rule", "condition"):
                if inv_c.get(k):
                    inv_c[k] = _localize_tech_text(inv_c[k])
            plan["technical_invalidation"] = inv_c
    chart = _profile_chart(ticker, profile, cutoff)
    align = plan["price_valuation_alignment"]
    inv = plan.get("technical_invalidation") or {}
    price_lines: List[Dict[str, Any]] = []
    if align.get("maximum_acceptable_price") is not None:
        price_lines.append({
            "price": align["maximum_acceptable_price"],
            "title": choose("Máx. aceptable DEEP", "DEEP max acceptable"),
            "color": "#dc2626",
            "style": "dashed",
            "width": 2,
        })
    if align.get("effective_ceiling") is not None and align["effective_ceiling"] < align["maximum_acceptable_price"]:
        price_lines.append({
            "price": align["effective_ceiling"], "title": choose("Límite personal", "Personal limit"),
            "color": "#b45309", "style": "dashed", "width": 2,
        })
    att = align.get("attractive_range") or {}
    if att.get("high") is not None:
        price_lines.append({
            "price": att["high"],
            "title": choose("Rango atractivo (techo)", "Attractive range (high)"),
            "color": "#16a34a",
            "style": "dotted",
            "width": 2,
        })
    if att.get("low") is not None:
        price_lines.append({
            "price": att["low"],
            "title": choose("Rango atractivo (suelo)", "Attractive range (low)"),
            "color": "#15803d",
            "style": "dotted",
            "width": 1,
        })
    if inv.get("level") is not None:
        price_lines.append({
            "price": inv["level"],
            "title": choose("Invalidación técnica", "Technical invalidation"),
            "color": "#ea580c",
            "style": "dashed",
            "width": 1,
        })
    for idx, z in enumerate((profile.get("nearest_support_zones") or [])[:2], start=1):
        if z.get("center") is not None:
            price_lines.append({
                "price": z["center"],
                "title": choose(f"Soporte {idx}", f"Support {idx}"),
                "color": "#0284c7",
                "style": "sparse",
                "width": 1,
            })
    chart["price_lines"] = price_lines

    labels = {
        "plan_status": TR.status_label(plan["plan_status"]) if plan.get("plan_status") else "",
        "plan_color": _status_badge_color(plan["plan_status"]),
        "align": TR.align_label(align["status"]) if align.get("status") else "",
        "regime": TR.regime_label(profile["regime"]["value"]) if (profile.get("regime") or {}).get("value") else "",
        "extension": TR.ext_label(profile["extension"]["extension_status"]) if (profile.get("extension") or {}).get("extension_status") else "",
    }
    return {
        "available": True,
        "profile": profile,
        "plan": plan,
        "explain": explain,
        "chart": chart,
        "labels": labels,
        "today_iso": date.today().isoformat(),
    }


def load_technical_view(ticker: Optional[str] = None, strategy_id: Optional[str] = None) -> Dict[str, Any]:
    """Loads technical plans from SQLite + lists every DEEP-finished pair eligible for Technical (point 29)."""
    from src import state as st

    from src.labels import normalize_strategy_id

    strategy_id = normalize_strategy_id(strategy_id, allow_external=False) if strategy_id else None
    plans = list_technical_plans()
    for p in plans:
        p["status_color"] = _status_badge_color(p["plan_status"])

    # Every (cik, strategy_id) with finished DEEP — so user can launch Technical for any DEEP company
    eligible_pairs: List[Dict[str, Any]] = []
    pending_pairs: List[Dict[str, Any]] = []
    conn = _connect_if_exists()
    try:
        if conn is not None:
            eligible_pairs = [pair for pair in st.list_states(conn, with_deep_only=True) if pair["can_run_technical"]]
            vetos = st.fast_entry_vetos_map(conn, date.today().isoformat())
            plans = [p for p in plans if (str(p["cik"]), str(p["strategy_id"] or "")) not in vetos]
            pending_pairs = [
                e for e in eligible_pairs
                if not e["current_technical_plan_id"] or e["freshness"]["technical_expired"]
            ]

        selected = None
        if ticker and strategy_id:
            selected = next(
                (p for p in plans if p["ticker"].upper() == ticker.upper() and (p.get("strategy_id") or "") == strategy_id),
                None,
            )
        if selected is None and ticker and not strategy_id:
            selected = next((p for p in plans if p["ticker"].upper() == ticker.upper()), None)
        if selected is None and plans and not ticker:
            selected = plans[0]

        requested_pending = None
        if selected is None and ticker:
            requested_pending = next(
                (
                    e for e in eligible_pairs
                    if e["ticker"].upper() == ticker.upper()
                    and (not strategy_id or e["strategy_id"] == strategy_id)
                ),
                None,
            )

        if not selected or conn is None:
            return {
                "available": False,
                "plans": plans,
                "eligible_pairs": eligible_pairs,
                "pending_pairs": pending_pairs,
                "requested_pending": requested_pending,
                "requested_ticker": ticker.upper() if ticker else None,
                "requested_strategy": strategy_id,
                "selected": None,
                "bundle": None,
                "chart": {},
                "labels": {},
            }

        row = conn.execute("SELECT profile_json, plan_json, explain_json FROM technical_plan WHERE id = ?", (selected["id"],)).fetchone()
        if row is None or not row["plan_json"] or not row["profile_json"]:
            return {
                "available": False,
                "plans": plans,
                "eligible_pairs": eligible_pairs,
                "pending_pairs": pending_pairs,
                "requested_pending": requested_pending,
                "requested_ticker": ticker.upper() if ticker else None,
                "requested_strategy": strategy_id,
                "selected": None,
                "bundle": None,
                "chart": {},
                "labels": {},
            }
        from src.portfolio.allocator import recompute_live_technical_plan
        from src.portfolio.market import tracked_quotes

        today = date.today().isoformat()
        all_tickers = sorted({p["ticker"] for p in plans if p.get("ticker")})
        mkt_batch = tracked_quotes(conn, all_tickers, today, online=False) if all_tickers else {}
        pf_by_cik: Dict[str, Dict[str, Any]] = {}
        wl_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
        try:
            pf_view, wl_view, _ = _load_portfolio_and_watchlist(as_of=today)
            for pos_item in (pf_view.get("open_positions") or []):
                pf_by_cik[pos_item["cik"]] = pos_item
            for wl_item in (wl_view.get("active") or []):
                wl_by_pair[(wl_item["cik"], wl_item["strategy_id"])] = wl_item
        except Exception:
            pass

        def _live_for_plan(plan_meta: Dict[str, Any]) -> Dict[str, Any]:
            tk_p = plan_meta["ticker"]
            df_p = mkt_batch.get(tk_p)
            px_p = float(df_p["close"].iloc[-1]) if df_p is not None and not df_p.empty else None
            pf_m = pf_by_cik.get(plan_meta["cik"])
            if pf_m is not None:
                pw = pf_m.get("weight")
                tw = pf_m.get("effective_target_weight")
            else:
                wl_m = wl_by_pair.get((plan_meta["cik"], plan_meta["strategy_id"]))
                pw = None
                tw = wl_m.get("effective_target_weight") if wl_m is not None else None
            return recompute_live_technical_plan(
                conn,
                plan_meta["cik"],
                plan_meta["strategy_id"],
                today,
                current_price_usd=px_p,
                price_date=str(df_p["date"].iloc[-1]) if px_p is not None else None,
                portfolio_weight=pw,
                target_position_weight=tw,
            )

        selected_live_res: Optional[Dict[str, Any]] = None
        for p in plans:
            lv = _live_for_plan(p)
            live_plan = lv.get("plan") or {}
            status = live_plan.get("plan_status", "MONITOR_ONLY")
            p["plan_status"] = status
            p["status_color"] = _status_badge_color(status)
            p["plan_status_es"] = TR.status_label(status)
            if p["id"] == selected["id"]:
                selected_live_res = lv

        live = selected_live_res if selected_live_res is not None else _live_for_plan(selected)
        plan = live["plan"] if live["available"] else json.loads(row["plan_json"])
        profile = live["profile"] if live["available"] else json.loads(row["profile_json"])
        if not live["available"]:
            # Retain the historical chart, but never reactivate obsolete entry permissions.
            plan.update(plan_status="MONITOR_ONLY", allow_average_down=False, allow_pyramiding=False,
                        tranches=[], pyramiding_plan={"allowed": False, "status": "BLOCKED", "gates": {}},
                        required_reviews=[live["reason"]],
                        scenarios=[], material_warnings=[], exit_monitoring_plan=None)
        explain = live.get("explain")
        payload = _build_technical_panel_payload(
            selected["ticker"], selected["cutoff"], profile, plan, explain=explain
        )
        # Keep selected badge synchronized with recomputed live plan_status
        selected_live = dict(selected)
        selected_live["plan_status"] = plan.get("plan_status") or selected.get("plan_status")
        selected_live["status_color"] = _status_badge_color(selected_live["plan_status"])
        selected_live["plan_status_es"] = TR.status_label(selected_live["plan_status"]) if selected_live.get("plan_status") else ""
        return {
            **payload,
            "plans": plans,
            "eligible_pairs": eligible_pairs,
            "pending_pairs": pending_pairs,
            "requested_pending": requested_pending,
            "requested_ticker": ticker.upper() if ticker else None,
            "requested_strategy": strategy_id,
            "selected": selected_live,
            "bundle": {"profile": profile, "plan": plan, "llm_commentary": explain},
        }
    finally:
        if conn is not None:
            conn.close()


# ---------------------------------------------------------------------------
# Portfolio, Watchlist, Minimalist Dashboard & Settings (Data Quality Health)
# ---------------------------------------------------------------------------

def _load_portfolio_and_watchlist(as_of: Optional[str] = None) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[str]]:
    """Loads Portfolio + Watchlist deterministically from SQLite + local caches (zero network on page load)."""
    from src.portfolio.config import load as load_pf_cfg
    from src.portfolio.market import fetch_eurusd, tracked_quotes
    from src.portfolio.metrics import evaluate_portfolio, evaluate_watchlist, latest_fast_quality_map

    cut = as_of or date.today().isoformat()
    cfg = load_pf_cfg()
    conn = _connect_if_exists()
    if conn is None:
        empty_pf = {
            "as_of": cut, "fx_eurusd": None,
            "summary": {
                "open_count": 0, "closed_count": 0, "total_value_usd": 0.0, "total_value_eur": 0.0,
                "cash_eur": 0.0, "capital_eur": 0.0, "cash_weight": None,
                "cost_basis_usd": 0.0, "cost_basis_eur": 0.0, "unrealized_usd": 0.0, "unrealized_eur": 0.0,
                "realized_usd": 0.0, "realized_eur": 0.0, "dividends_net_usd": 0.0, "dividends_net_eur": 0.0,
                "total_pl_usd": 0.0, "total_pl_eur": 0.0, "stock_effect_eur": 0.0, "fx_effect_eur": 0.0,
                "total_return_usd": None, "total_return_eur": None, "twr_usd": None, "twr_eur": None,
                "spy_twr_usd": None, "spy_twr_eur": None, "excess_vs_spy_eur": None, "excess_vs_spy_usd": None,
                "mwr_usd": None, "mwr_eur": None, "span_days": 0, "mwr_short_period": False,
                "weighted_expected_return": None, "deep_coverage_weight": 0.0, "without_deep_weight": 0.0,
                "weighted_beta": None, "beta_coverage_weight": 0.0, "proposed_dividends_count": 0,
            },
            "open_positions": [], "closed_positions": [], "trades": [],
            "proposed_dividends": [], "confirmed_dividends": [],
            "by_strategy": [], "by_sector_ff12": [], "by_sector_ff48": [],
            "correlation": {"tickers": [], "matrix": {}, "alerts": []},
            "twr_series": [], "alerts": [],
        }
        empty_wl = {"as_of": cut, "active": [], "archived": [], "alerts": []}
        return empty_pf, empty_wl, None

    try:
        rows = conn.execute(
            "SELECT ticker FROM portfolio_position UNION SELECT ticker FROM watchlist_item"
        ).fetchall()
        bench = cfg["market"]["benchmark_symbol"]
        symbols = sorted({str(r["ticker"]).upper() for r in rows if r["ticker"]} | {bench})
        mkt = tracked_quotes(conn, symbols, cut, online=False, cfg=cfg)
        fx_df = fetch_eurusd(cut, online=False, cfg=cfg)
        fq = latest_fast_quality_map(conn)
        pf = evaluate_portfolio(conn, mkt, fx_df, mkt.get(bench), cut, fast_quality=fq, cfg=cfg)
        wl = evaluate_watchlist(conn, mkt, fx_df, cut, fast_quality=fq, cfg=cfg)
        snap_row = conn.execute("SELECT MAX(as_of) AS last_as_of FROM portfolio_snapshot").fetchone()
        last_update = snap_row["last_as_of"] if snap_row and snap_row["last_as_of"] else None
        return pf, wl, last_update
    finally:
        conn.close()


def load_watchlist_view() -> Dict[str, Any]:
    from src import state as st
    from src.portfolio.config import load as load_pf_cfg

    pf, wl, last_update = _load_portfolio_and_watchlist()
    macro = load_macro_view(years=1)
    cfg = load_pf_cfg()
    eligible_options: List[Dict[str, Any]] = []
    conn = _connect_if_exists()
    if conn is not None:
        try:
            active_keys = {(w["cik"], w["strategy_id"]) for w in (wl.get("active") or [])}
            open_pf_keys = {(p["cik"], p["strategy_id"]) for p in (pf.get("open_positions") or [])}
            excluded_keys = active_keys | open_pf_keys
            eligible_options = [
                e for e in st.list_watchlist_eligible_pairs(conn)
                if (e["cik"], e["strategy_id"]) not in excluded_keys
            ]
        finally:
            conn.close()
    return {
        "watchlist": wl,
        "macro": macro,
        "last_update": last_update,
        "eligible_options": eligible_options,
        "strategy_choices": strategy_choices(include_external=False),
    }


def load_portfolio_view() -> Dict[str, Any]:
    from src import state as st
    from src.portfolio import journal as pf_journal
    from src.portfolio.config import load as load_pf_cfg
    from src.portfolio.metrics import build_opportunity_cost_points

    pf, wl, last_update = _load_portfolio_and_watchlist()
    opp = build_opportunity_cost_points(pf, wl)
    cfg = load_pf_cfg()
    for tr in pf.get("trades") or []:
        tr["exit_reason_label"] = pf_journal.exit_reason_label(tr.get("exit_reason"), cfg) if tr.get("exit_reason") else ""
    for cp in pf.get("closed_positions") or []:
        cp["close_reason_label"] = pf_journal.exit_reason_label(cp.get("close_reason"), cfg) if cp.get("close_reason") else "—"

    open_pos = pf.get("open_positions") or []
    studied_positions = [p for p in open_pos if p.get("strategy_id") not in ("EXTERNAL", "UNASSIGNED", "")]
    external_positions = [p for p in open_pos if p.get("strategy_id") in ("EXTERNAL", "UNASSIGNED", "")]

    investable_options: List[Dict[str, Any]] = []
    conn = _connect_if_exists()
    if conn is not None:
        try:
            investable_options = st.list_investable_pairs(conn)
        finally:
            conn.close()

    return {
        "portfolio": pf,
        "studied_positions": studied_positions,
        "external_positions": external_positions,
        "investable_options": investable_options,
        "watchlist": wl,
        "opportunity_cost": opp,
        "last_update": last_update,
        "config": cfg,
        "strategy_choices": strategy_choices(include_external=True),
        "exit_reasons": pf_journal.exit_reasons(cfg),
        "default_target_weight_pct": round(float(cfg["new_money"]["default_target_position_weight"]) * 100.0, 1),
        "default_commission_eur": float((cfg.get("trades") or {}).get("default_commission_eur", 0.0)),
    }


# ---------------------------------------------------------------------------
# Phase 5: Investment Journal, New Money Assistant & 360° Company View
# ---------------------------------------------------------------------------

def load_journal_view(ticker_filter: Optional[str] = None, strategy_filter: Optional[str] = None) -> Dict[str, Any]:
    """Loads the automatic Investment Journal: lessons by exit reason/strategy, closed post-sale
    evaluation vs S&P 500, frozen buy snapshots and dated personal notes."""
    from src.portfolio import journal as pf_journal
    from src.portfolio.config import load as load_pf_cfg
    from src.portfolio.market import tracked_quotes

    today_iso = date.today().isoformat()
    cfg = load_pf_cfg()
    pf, _, last_update = _load_portfolio_and_watchlist(as_of=today_iso)
    conn = _connect_if_exists()
    if conn is None:
        return {
            "available": False,
            "closed_eval": {"positions": [], "by_reason": [], "by_strategy": [], "totals": {"count": 0}},
            "snapshots": [],
            "notes": [],
            "open_positions": [],
            "exit_reasons": pf_journal.exit_reasons(cfg),
            "note_tags": pf_journal.note_tags(cfg),
            "strategy_choices": strategy_choices(include_external=True),
            "ticker_filter": "",
            "strategy_filter": "",
            "last_update": None,
        }

    try:
        bench = cfg["market"]["benchmark_symbol"]
        closed_tks = [cp["ticker"] for cp in pf.get("closed_positions") or []]
        sold_tks = [str(r[0]).upper() for r in conn.execute(
            "SELECT DISTINCT ticker FROM portfolio_trade WHERE trade_type='SELL' AND voided_at IS NULL").fetchall()]
        mkt = tracked_quotes(conn, sorted(set(closed_tks) | set(sold_tks) | {bench}), today_iso, online=False, cfg=cfg)
        closed_eval = pf_journal.evaluate_closed_positions(conn, pf, mkt, mkt.get(bench), today_iso, cfg=cfg)
        sales_eval = pf_journal.evaluate_sales(conn, mkt, mkt.get(bench), today_iso, cfg=cfg)

        raw_f = (ticker_filter or "").strip()
        tk_low = raw_f.lower()
        st_f = (strategy_filter or "").strip()

        # Map ticker -> company name so search accepts either ticker or partial company name
        name_rows = conn.execute("SELECT ticker, name FROM company WHERE ticker IS NOT NULL").fetchall()
        ticker_names: Dict[str, str] = {}
        for nr in name_rows:
            t_up = str(nr["ticker"]).upper()
            if t_up and nr["name"]:
                ticker_names[t_up] = str(nr["name"])

        def _matches_query(ticker_val: str, extra_name: str = "") -> bool:
            if not tk_low:
                return True
            t_up = (ticker_val or "").upper()
            if tk_low in t_up.lower():
                return True
            nm = (extra_name or ticker_names.get(t_up) or "").lower()
            return bool(nm and tk_low in nm)

        if tk_low or st_f:
            closed_eval["positions"] = [
                p for p in closed_eval["positions"]
                if _matches_query(p["ticker"], p.get("name") or "") and (not st_f or p["strategy_id"] == st_f)
            ]

        snap_rows = conn.execute(
            "SELECT s.*, t.shares, t.commission_usd, t.notes AS trade_notes, t.voided_at "
            "FROM journal_trade_snapshot s JOIN portfolio_trade t ON t.id=s.trade_id "
            "WHERE t.voided_at IS NULL ORDER BY s.trade_date DESC, s.id DESC LIMIT 100"
        ).fetchall()
        snapshots: List[Dict[str, Any]] = []
        for sr in snap_rows:
            d = pf_journal._hydrate_snapshot(dict(sr))
            if tk_low and not _matches_query(d["ticker"]):
                continue
            if st_f and d["strategy_id"] != st_f:
                continue
            d["strategy_label"] = _reg_strategy_label(d["strategy_id"], conn=conn)
            snapshots.append(d)

        notes = pf_journal.list_notes(conn)
        if tk_low:
            notes = [n for n in notes if _matches_query(n["ticker"])]
        if st_f:
            notes = [n for n in notes if not n["strategy_id"] or n["strategy_id"] == st_f]

        # Known tickers for filter & quick-note datalist
        known_rows = conn.execute(
            "SELECT ticker FROM portfolio_position UNION SELECT ticker FROM watchlist_item "
            "UNION SELECT ticker FROM journal_note WHERE archived_at IS NULL "
            "UNION SELECT DISTINCT c.ticker FROM analysis a JOIN company c ON c.cik=a.cik WHERE a.stage='done'"
        ).fetchall()
        known_tickers = sorted({str(r["ticker"]).upper() for r in known_rows if r["ticker"]})
        resolved_ticker = raw_f.upper() if raw_f.upper() in known_tickers else (search_company_token(raw_f) or "" if raw_f else "")

        if tk_low or st_f:
            sales_eval["sales"] = [s for s in sales_eval["sales"]
                                   if _matches_query(s["ticker"]) and (not st_f or s["strategy_id"] == st_f)]
        return {
            "available": True,
            "closed_eval": closed_eval,
            "sales_eval": sales_eval,
            "snapshots": snapshots,
            "notes": notes,
            "open_positions": pf.get("open_positions") or [],
            "known_tickers": known_tickers,
            "exit_reasons": pf_journal.exit_reasons(cfg),
            "note_tags": pf_journal.note_tags(cfg),
            "strategy_choices": strategy_choices(include_external=True, include_inactive=True, conn=conn),
            "ticker_filter": raw_f,
            "resolved_ticker": resolved_ticker,
            "strategy_filter": st_f,
            "last_update": last_update,
        }
    finally:
        conn.close()


def load_allocate_view(
    amount: float = 0.0,
    currency: str = "EUR",
    strategy_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Loads the deterministic New Money Assistant crossing Macro, Portfolio, Watchlist, DEEP & Technical."""
    from src.portfolio import allocator as pf_alloc
    from src.portfolio.config import load as load_pf_cfg
    from src.portfolio.market import tracked_quotes

    today_iso = date.today().isoformat()
    cfg = load_pf_cfg()
    pf, wl, last_update = _load_portfolio_and_watchlist(as_of=today_iso)
    macro_view = load_macro_view(years=1)
    macro_snap = macro_view.get("complete_snap") if macro_view.get("available") else None

    conn = _connect_if_exists()
    if conn is None:
        return {
            "available": False,
            "result": None,
            "last_update": None,
            "strategy_choices": strategy_choices(include_external=False),
        }
    try:
        bench = cfg["market"]["benchmark_symbol"]
        syms = {bench}
        for p in pf.get("open_positions") or []:
            syms.add(p["ticker"].upper())
        for w in wl.get("active") or []:
            syms.add(w["ticker"].upper())
        mkt = tracked_quotes(conn, sorted(syms), today_iso, online=False, cfg=cfg)
        res = pf_alloc.evaluate_new_money(
            conn=conn,
            amount=amount,
            currency=currency,
            portfolio_view=pf,
            watchlist_view=wl,
            market_data=mkt,
            macro_snap=macro_snap,
            as_of=today_iso,
            strategy_filter=strategy_filter or None,
            cfg=cfg,
        )
    except ValueError as exc:
        return {
            "available": False,
            "message": str(exc),
            "result": None,
            "last_update": last_update,
            "strategy_choices": strategy_choices(include_external=False),
        }
    else:
        return {
            "available": True,
            "result": res,
            "last_update": last_update,
            "strategy_choices": strategy_choices(include_external=False),
        }
    finally:
        conn.close()


def load_company_360_view(
    ticker_or_cik: str,
    strategy_id: Optional[str] = None,
    analysis_id: Optional[int] = None,
    active_tab: str = "resumen",
) -> Optional[Dict[str, Any]]:
    """Unified 360° Company View across 5 internal tabs:
    1. Resumen y mi posición · 2. DEEP (10 preguntas) · 3. Técnico y plan de entrada ·
    4. Novedades, SEC e Insiders · 5. Diario e Hitos.
    Strictly multi-strategy safe under `(cik, strategy_id)`."""
    from src.monitoring.calendar import list_calendar_events
    from src.portfolio import allocator as pf_alloc
    from src.portfolio import journal as pf_journal
    from src.portfolio.config import load as load_pf_cfg
    from src.portfolio.market import fetch_eurusd, tracked_quotes, latest_close, resolve_us_company
    from src.portfolio.metrics import deep_snapshot_for_pair, evaluate_portfolio, evaluate_watchlist, latest_fast_quality_map
    from src.portfolio.store import normalize_strategy_id

    today_iso = date.today().isoformat()
    cfg = load_pf_cfg()
    conn = _connect_if_exists()
    if conn is None:
        return None

    try:
        try:
            comp = resolve_us_company(conn, ticker_or_cik)
        except ValueError:
            return None

        cik = comp["cik"]
        ticker = comp["ticker"].upper()

        # Gather all strategies where this company exists (Portfolio, Watchlist, DEEP, Technical)
        open_pos_row = conn.execute(
            "SELECT * FROM portfolio_position WHERE cik=? AND status='open' ORDER BY id DESC LIMIT 1",
            (cik,),
        ).fetchone()
        pf_strat = open_pos_row["strategy_id"] if open_pos_row else None

        wl_rows = [
            dict(r) for r in conn.execute(
                "SELECT * FROM watchlist_item WHERE cik=? ORDER BY (status='active') DESC, strategy_id",
                (cik,),
            ).fetchall()
        ]
        deep_rows = [
            dict(r) for r in conn.execute(
                "SELECT a.id, a.cutoff, a.price, a.mode, "
                "COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) AS facts_as_of, "
                "a.strategy_id "
                "FROM analysis a "
                "WHERE a.cik=? AND a.stage='done' ORDER BY a.id DESC",
                (cik,),
            ).fetchall()
        ]
        tp_rows = [
            dict(r) for r in conn.execute(
                "SELECT DISTINCT strategy_id FROM technical_plan WHERE cik=? AND strategy_id != ''",
                (cik,),
            ).fetchall()
        ]

        strat_set: List[str] = []
        for s in (
            ([pf_strat] if pf_strat else [])
            + [r["strategy_id"] for r in wl_rows if r.get("status") == "active"]
            + [r["strategy_id"] for r in deep_rows if r.get("strategy_id")]
            + [r["strategy_id"] for r in tp_rows if r.get("strategy_id")]
        ):
            if s and s not in strat_set:
                strat_set.append(s)

        # Resolve selected strategy cleanly
        sel_strat = normalize_strategy_id(strategy_id) if strategy_id else ""
        if analysis_id:
            ar_match = next((r for r in deep_rows if int(r["id"]) == int(analysis_id)), None)
            if ar_match and ar_match["strategy_id"] and not sel_strat:
                sel_strat = ar_match["strategy_id"]
        if not sel_strat or (strat_set and sel_strat not in strat_set):
            if pf_strat:
                sel_strat = pf_strat
            elif strat_set:
                sel_strat = strat_set[0]
            else:
                sel_strat = "UNASSIGNED"

        available_strategies = []
        for sid in strat_set:
            has_d = any(r["strategy_id"] == sid for r in deep_rows)
            in_wl = any(r["strategy_id"] == sid and r["status"] == "active" for r in wl_rows)
            available_strategies.append({
                "strategy_id": sid,
                "label": _reg_strategy_label(sid, conn=conn),
                "is_selected": sid == sel_strat,
                "is_portfolio_strategy": sid == pf_strat,
                "has_deep": has_d,
                "in_watchlist": in_wl,
            })

        # Evaluate full portfolio + watchlist (needed for accurate real weight, correlation & closed post-sale)
        bench = cfg["market"]["benchmark_symbol"]
        all_tks_rows = conn.execute(
            "SELECT ticker FROM portfolio_position UNION SELECT ticker FROM watchlist_item"
        ).fetchall()
        syms = sorted({str(r["ticker"]).upper() for r in all_tks_rows if r["ticker"]} | {ticker, bench})
        mkt = tracked_quotes(conn, syms, today_iso, online=False, cfg=cfg)
        fx_df = fetch_eurusd(today_iso, online=False, cfg=cfg)
        fq = latest_fast_quality_map(conn)
        pf = evaluate_portfolio(conn, mkt, fx_df, mkt.get(bench), today_iso, fast_quality=fq, cfg=cfg)
        wl = evaluate_watchlist(conn, mkt, fx_df, today_iso, fast_quality=fq, cfg=cfg)

        open_position = next((p for p in pf["open_positions"] if p["cik"] == cik), None)
        wl_for_strat = next((w for w in wl["active"] if w["cik"] == cik and w["strategy_id"] == sel_strat), None)
        wl_any = [w for w in wl["active"] if w["cik"] == cik]

        cur_px, px_date = latest_close(mkt.get(ticker), cutoff=today_iso)
        if cur_px is None and open_position:
            cur_px = open_position.get("price_usd")
            px_date = open_position.get("price_date")

        # DEEP analysis for selected strategy (prevalence rule by default; allow picking older version)
        from src.deep.current import current_analysis as _current_analysis

        strat_analyses = [r for r in deep_rows if r["strategy_id"] == sel_strat]
        sel_aid = None
        if analysis_id and any(int(r["id"]) == int(analysis_id) for r in strat_analyses):
            sel_aid = int(analysis_id)
        else:
            cur_a = _current_analysis(conn, cik, sel_strat) if sel_strat != "UNASSIGNED" else None
            if cur_a is not None:
                sel_aid = int(cur_a["id"])
            elif strat_analyses:
                sel_aid = int(strat_analyses[0]["id"])

        deep_view = load_deep_company_view(sel_aid) if sel_aid else None
        deep_live = deep_snapshot_for_pair(conn, cik, sel_strat, cur_px, today_iso)

        # Live Technical plan adjusted to REAL portfolio weight & user's target position weight
        default_tw = float(cfg["new_money"]["default_target_position_weight"])
        if open_position is not None:
            real_weight = float(open_position["weight"])
            eff_target_w = float(open_position["effective_target_weight"])
            is_custom_tw = bool(open_position["is_custom_target_weight"])
            fill_pct = float(open_position["position_fill_pct"])
        elif wl_for_strat is not None:
            real_weight = 0.0
            eff_target_w = float(wl_for_strat["effective_target_weight"])
            is_custom_tw = bool(wl_for_strat["is_custom_target_weight"])
            fill_pct = 0.0
        else:
            real_weight = 0.0
            eff_target_w = default_tw
            is_custom_tw = False
            fill_pct = 0.0

        live_tech_raw = pf_alloc.recompute_live_technical_plan(
            conn=conn,
            cik=cik,
            strategy_id=sel_strat,
            as_of=today_iso,
            current_price_usd=cur_px,
            portfolio_weight=real_weight,
            target_position_weight=eff_target_w,
            price_date=px_date,
        )
        if live_tech_raw["available"]:
            tech_panel = _build_technical_panel_payload(
                ticker=ticker,
                cutoff=today_iso,
                profile=live_tech_raw["profile"],
                plan=live_tech_raw["plan"],
                explain=live_tech_raw.get("explain"),
            )
            tech_panel["plan_cutoff"] = live_tech_raw["plan_cutoff"]
            tech_panel["analysis_id"] = live_tech_raw["analysis_id"]
        else:
            tech_panel = {"available": False, "reason": live_tech_raw.get("reason", choose("Sin plan técnico", "No technical plan"))}

            if active_tab == "tecnico":
                previous = conn.execute(
                    "SELECT cutoff, profile_json FROM technical_plan WHERE cik=? AND strategy_id=? AND cutoff<=? "
                    "ORDER BY cutoff DESC, id DESC LIMIT 1", (cik, sel_strat, today_iso),
                ).fetchone()
                if previous:
                    historical = json.loads(previous["profile_json"] or "{}")
                    tech_panel["chart"] = _profile_chart(ticker, historical, previous["cutoff"])
                    tech_panel["plan_cutoff"] = previous["cutoff"]

        # Monitoring events, Finnhub context news & upcoming calendar for this company
        from src.monitoring.triggers import localize_event
        mon_rows = [
            localize_event(dict(r)) for r in conn.execute(
                "SELECT * FROM monitoring_event WHERE cik=? ORDER BY recommends_deep DESC, event_date DESC, id DESC LIMIT 60",
                (cik,),
            ).fetchall()
        ]
        from src.monitoring.triggers import event_applies

        def _is_trigger(e: Dict[str, Any]) -> bool:
            return bool(e["recommends_deep"] or e.get("severity") == "trigger")

        def _for_strategy(e: Dict[str, Any]) -> bool:
            # The alerts of the selected strategy: another strategy's alert, or a shared one this
            # strategy already reviewed, is not pending here.
            return not sel_strat or event_applies(e, sel_strat)

        open_rows = [e for e in mon_rows if e["status"] in ("unread", "read")]
        pending_triggers = [e for e in open_rows if _is_trigger(e) and _for_strategy(e)]
        context_events = [e for e in open_rows if not _is_trigger(e)]
        history_events = [
            e for e in mon_rows
            if e["status"] in ("resolved", "dismissed")
            or (sel_strat and e["status"] in ("unread", "read") and _is_trigger(e) and not e["strategy_id"]
                and not event_applies(e, sel_strat))
        ][:20]
        _status_lbl = {"resolved": choose("resuelto", "resolved"), "dismissed": choose("descartado", "dismissed")}
        for e in history_events:
            e["status_label"] = _status_lbl.get(e["status"]) or choose("revisado en esta estrategia", "reviewed for this strategy")

        from src.monitoring.news import is_relevant_company_news

        raw_news_rows = [
            dict(r) for r in conn.execute(
                "SELECT * FROM company_news WHERE cik=? ORDER BY published_at DESC, id DESC LIMIT 40",
                (cik,),
            ).fetchall()
        ]
        news_rows = []
        for nr in raw_news_rows:
            if is_relevant_company_news(nr.get("headline", ""), nr.get("summary", ""), ticker, comp.get("name")):
                nr["headline"] = html.unescape(str(nr.get("headline") or ""))
                nr["summary"] = html.unescape(str(nr.get("summary") or ""))
                news_rows.append(nr)
                if len(news_rows) >= 5:
                    break
        cal_end = (date.fromisoformat(today_iso) + timedelta(days=180)).isoformat()
        cal_rows = [
            dict(r) for r in conn.execute(
                "SELECT * FROM calendar_event WHERE cik=? AND event_date >= ? AND event_date <= ? ORDER BY event_date ASC",
                (cik, today_iso, cal_end),
            ).fetchall()
        ]
        for cr in cal_rows:
            _localize_cal_row(cr)
            cr["strategy_label"] = strategy_label(cr["strategy_id"]) if cr["event_type"] == "milestone" and cr.get("strategy_id") else ""

        # Milestones traffic light & unified Day-1 timeline (excluding legacy notes) & closed positions
        milestones = pf_journal.load_company_milestones(conn, sel_aid)
        timeline = [
            ev for ev in pf_journal.build_company_timeline(conn, cik, strategy_id=None, cfg=cfg)
            if not ev.get("note_id")
        ]
        closed_eval_all = pf_journal.evaluate_closed_positions(conn, pf, mkt, mkt.get(bench), today_iso, cfg=cfg)
        company_closed = [p for p in closed_eval_all["positions"] if p["cik"] == cik]

        from src import state as st
        pair_state = st.get_pair_state(conn, cik, sel_strat, as_of=today_iso) if sel_strat not in ("UNASSIGNED", "EXTERNAL", "") else None
        tracking_data = _build_company_tracking(
            conn, cik, sel_strat, sel_aid, pair_state,
            stock_df=mkt.get(ticker), cur_price=cur_px, as_of=today_iso, tech_panel=tech_panel,
            ticker=ticker,
        )

        valid_tabs = ("resumen", "deep", "escenarios", "tecnico", "seguimiento", "novedades")
        tab = active_tab if active_tab in valid_tabs else "resumen"

        return {
            "company": comp,
            "ticker": ticker,
            "cik": cik,
            "active_tab": tab,
            "today_iso": today_iso,
            "fx_eurusd": pf["fx_eurusd"],
            "price_usd": round(cur_px, 2) if cur_px is not None else None,
            "price_date": px_date,
            "selected_strategy": sel_strat,
            "selected_strategy_label": strategy_label(sel_strat),
            "available_strategies": available_strategies,
            "portfolio_strategy": pf_strat,
            "pair_state": pair_state,
            "tracking": tracking_data,
            "open_position": open_position,
            "watchlist_item": wl_for_strat,
            "watchlist_all": wl_any,
            "position_sizing": {
                "portfolio_weight": real_weight,
                "target_weight": eff_target_w,
                "is_custom_target_weight": is_custom_tw,
                "default_target_weight": default_tw,
                "fill_pct": fill_pct,
            },
            "deep_live": deep_live,
            "deep_view": deep_view,
            "strat_analyses": strat_analyses,
            "selected_analysis_id": sel_aid,
            "tech_panel": tech_panel,
            "pending_triggers": pending_triggers,
            "pending_llm_triggers": (deep_view.get("pending_llm_triggers") if deep_view else []),
            "needs_llm_review": bool(deep_live.get("needs_llm_review")),
            "context_events": context_events,
            "history_events": history_events,
            "news": news_rows,
            "calendar": cal_rows,
            "milestones": milestones,
            "timeline": timeline,
            "company_closed": company_closed,
            "exit_reasons": pf_journal.exit_reasons(cfg),
            "note_tags": pf_journal.note_tags(cfg),
            "strategy_choices": strategy_choices(include_external=True, include_inactive=True, conn=conn),
        }
    finally:
        conn.close()


def _strategy_full_cfg(strategy_id: str) -> Optional[Dict[str, Any]]:
    """Loads the full strategy JSON config from config/strategies/*.json by strategy_id."""
    if not strategy_id:
        return None
    from src.strategy_registry import get_strategy
    spec = get_strategy(strategy_id, include_inactive=True)
    if spec is None or not spec.config_path.is_file():
        return None
    try:
        return json.loads(spec.config_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _build_company_tracking(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    analysis_id: Optional[int],
    pair_state: Optional[Dict[str, Any]],
    stock_df: Any = None,
    cur_price: Optional[float] = None,
    as_of: Optional[str] = None,
    tech_panel: Optional[Dict[str, Any]] = None,
    ticker: Optional[str] = None,
) -> Dict[str, Any]:
    """Centralized data for Tab 3 «Seguimiento» (3 structured blocks):
    - Block A: Active strategy exit criteria from config/strategies/*.json vs live FAST/overextension readings.
    - Block B: Company-specific DEEP invalidation rules (with cross-group tags) & confirmation milestones.
    - Block C: Thesis reviews history & FAST score trajectory (process timeline moved to Diario).
    """
    from src.monitoring.config import load as load_mon_cfg
    from src.monitoring.triggers import evaluate_overextension_state

    is_studied = bool(strategy_id and strategy_id not in ("EXTERNAL", "UNASSIGNED"))
    today_iso = (as_of or date.today().isoformat())[:10]

    # Load cross-group invalidation mapping from config/deep.json
    deep_cfg = load_deep_cfg()
    cross_groups = (deep_cfg.get("tracking") or {}).get("invalidation_cross_groups") or {}
    dem_metrics = set(cross_groups.get("demand") or cross_groups.get("demanda") or ("revenue_yoy", "revenue_ttm_yoy", "gross_profit_yoy", "forward_book_yoy"))
    prof_metrics = set(cross_groups.get("profitability_cash") or cross_groups.get("rentabilidad_caja") or ("gross_margin", "operating_margin", "fcf_after_sbc_margin_ttm"))

    def _inv_group(metric: Optional[str]) -> Tuple[str, str]:
        m = str(metric or "").strip()
        if m in dem_metrics or m.startswith("segment:"):
            return "demand", choose("Demanda", "Demand")
        if m in prof_metrics:
            return "profitability_cash", choose("Rentabilidad y caja", "Profitability & cash")
        return "balance_other", choose("Balance / otros", "Balance sheet / other")

    # 1. Company-specific DEEP rules: ONLY invalidation + confirm (drop bear/base/bull scenario descriptors)
    invalidation_rules: List[Dict[str, Any]] = []
    confirm_rules: List[Dict[str, Any]] = []
    triggered_groups: set = set()
    if analysis_id:
        for r in conn.execute(
            "SELECT r.id, r.kind, r.metric, r.operator, r.threshold, r.description, r.deadline, r.source, "
            "(SELECT rc.status FROM rule_check rc WHERE rc.rule_id = r.id ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS last_status, "
            "(SELECT rc.cutoff FROM rule_check rc WHERE rc.rule_id = r.id ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS last_checked, "
            "(SELECT rc.last_values FROM rule_check rc WHERE rc.rule_id = r.id ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS last_values "
            "FROM rule r WHERE r.analysis_id = ? AND r.kind IN ('invalidation', 'confirm') ORDER BY r.kind, r.id",
            (analysis_id,),
        ).fetchall():
            st_raw = str(r["last_status"] or "PENDING").upper()
            if r["kind"] == "invalidation":
                is_trig = st_raw in ("TRIGGERED", "BROKEN", "MISSED")
                color = "red" if is_trig else ("green" if st_raw in ("OK", "MET", "CONFIRMED") else "none")
                st_es = {
                    "TRIGGERED": choose("Rota", "Broken"),
                    "BROKEN": choose("Rota", "Broken"),
                    "MISSED": choose("Rota", "Broken"),
                    "OK": choose("Sin activar", "Not triggered"),
                    "MET": choose("Sin activar", "Not triggered"),
                    "CONFIRMED": choose("Sin activar", "Not triggered"),
                    "PENDING": choose("En vigilancia", "Watching"),
                }.get(st_raw, st_raw)
                g_key, g_lbl = _inv_group(r["metric"])
                if is_trig:
                    triggered_groups.add(g_key)
                invalidation_rules.append({
                    "id": r["id"],
                    "kind": "invalidation",
                    "metric": r["metric"],
                    "group_key": g_key,
                    "group_label": g_lbl,
                    "description": r["description"],
                    "status": st_es,
                    "status_color": color,
                    "triggered": is_trig,
                    "last_checked": r["last_checked"],
                })
            else:
                color = "red" if st_raw in ("TRIGGERED", "MISSED", "BROKEN") else ("green" if st_raw == "MET" else "amber")
                st_es = {
                    "MISSED": choose("Incumplido", "Missed"),
                    "TRIGGERED": choose("Incumplido", "Missed"),
                    "BROKEN": choose("Incumplido", "Missed"),
                    "MET": choose("Cumplido", "Met"),
                    "PENDING": choose("Pendiente", "Pending"),
                }.get(st_raw, st_raw)
                confirm_rules.append({
                    "id": r["id"],
                    "kind": "confirm",
                    "description": r["description"],
                    "deadline": r["deadline"],
                    "status": st_es,
                    "status_color": color,
                    "last_checked": r["last_checked"],
                })

    cross_confirmed = ("demand" in triggered_groups) and ("profitability_cash" in triggered_groups)

    # 2. FAST runs history for this (cik, strategy_id)
    from src.monitoring.triggers import load_fast_history_for_exit

    fast_history = load_fast_history_for_exit(conn, cik, strategy_id, today_iso) if is_studied else []

    # 3. Block A: Strategy exit criteria (shared config-driven evaluators with `monitoring/triggers.py`)
    exit_criteria: List[Dict[str, Any]] = []
    strat_cfg = _strategy_full_cfg(strategy_id) if is_studied else None
    latest_fast = fast_history[0] if fast_history else None
    watch_margins = ((load_mon_cfg().get("triggers") or {}).get("exit_watch_margins") or {})
    ticker_sym = (ticker or (pair_state or {}).get("ticker") or cik).upper()
    if strat_cfg:
        from src.monitoring.triggers import (
            compute_live_agile_metrics,
            entry_quality_for_target,
            evaluate_deterioration_state,
        )

        pos_open_row = conn.execute(
            "SELECT opened_at FROM portfolio_position WHERE cik=? AND strategy_id=? AND status='open' LIMIT 1",
            (cik, strategy_id),
        ).fetchone()
        opened_at = pos_open_row["opened_at"] if pos_open_row else None
        entry_q = entry_quality_for_target(conn, cik, strategy_id, opened_at, today_iso)
        em = strat_cfg.get("exit_monitoring") or {}
        agile_m = None
        if (em.get("agile_deterioration") or {}).get("enabled"):
            agile_m = compute_live_agile_metrics(cik, today_iso, opened_at)

        det = evaluate_deterioration_state(
            strat_cfg, fast_history, entry_quality=entry_q, agile_metrics=agile_m, watch_margins=watch_margins,
            entry_date=opened_at,
        )
        if det["applicable"]:
            det_title = (
                choose("Deterioro o pérdida de atractivo (FAST)", "Deterioration or loss of attractiveness (FAST)")
                if det["mode"] == "combined_below"
                else choose("Deterioro fundamental (estrategia)", "Fundamental deterioration (strategy)")
            )
            det_note = det["reason"] or (
                choose(f"Último corte FAST: {latest_fast['data_cutoff']}", f"Latest FAST run: {latest_fast['data_cutoff']}")
                if latest_fast
                else choose("Sin cortes FAST registrados todavía.", "No FAST runs recorded yet.")
            )
            exit_criteria.append({
                "key": "deterioration",
                "title": det_title,
                "rule_label": det["rule_label"],
                "current_text": det["current_text"],
                "status_label": det["label"],
                "color": det["color"],
                "note": det_note,
            })

        if em.get("overextension_vprof_below") is not None:
            vprof = latest_fast.get("vprof") if latest_fast else None
            ov = evaluate_overextension_state(ticker_sym, strategy_id, vprof, stock_df, today_iso, strat_cfg,
                                              conn=conn, cik=cik)
            if ov["applicable"]:
                sma_info = ov["sma_info"]
                te_info = ov["te_info"]
                sma_wks = ov["sma_weeks"]
                vprof_th = ov["vprof_threshold"]
                exit_plan = ((tech_panel or {}).get("plan") or {}).get("exit_monitoring_plan") if (tech_panel or {}).get("available") else None
                struct_sup = (te_info or {}).get("structural_support_level")
                if struct_sup is None and exit_plan:
                    struct_sup = exit_plan.get("structural_support_level")
                step1_w = (te_info or {}).get("step1_sma_weeks") or (exit_plan.get("step1_sma_weeks") if exit_plan else None)
                step1_lvl = (te_info or {}).get("step1_sma_level") or (exit_plan.get("step1_sma_level") if exit_plan else None)
                below_sma = bool(sma_info and sma_info.get("below_sma"))

                parts_cur: List[str] = []
                parts_cur.append(f"vProf {F.num(float(vprof), 1)}" if vprof is not None else "vProf —")
                if ov.get("cross_date"):
                    parts_cur.append(choose("Cruce", "Crossing") + f" {ov['cross_date']}")
                if ov.get("suggested_fraction") is not None:
                    parts_cur.append(choose("Sugerido", "Suggested") + f" {ov['suggested_fraction']:.0%}")
                if ov.get("executed_fraction"):
                    parts_cur.append(choose("Ejecutado", "Executed") + f" {ov['executed_fraction']:.1%}")
                if step1_w and step1_lvl is not None:
                    parts_cur.append(
                        choose(
                            f"SMA {int(step1_w)}s {F.price(float(step1_lvl))}",
                            f"{int(step1_w)}w SMA {F.price(float(step1_lvl))}",
                        )
                    )
                if sma_info:
                    rel_s = choose("bajo", "below") if below_sma else choose("sobre", "above")
                    parts_cur.append(
                        choose(
                            f"precio {rel_s} SMA {sma_wks}s ({F.price(sma_info['sma'])})",
                            f"price {rel_s} {sma_wks}w SMA ({F.price(sma_info['sma'])})",
                        )
                    )
                elif struct_sup is not None:
                    parts_cur.append(
                        choose(
                            f"soporte estruc. {F.price(float(struct_sup))}",
                            f"struct. support {F.price(float(struct_sup))}",
                        )
                    )
                exit_criteria.append({
                    "key": "overextension",
                    "title": choose("Sobreextensión", "Overextension"),
                    "rule_label": f"vProf < {vprof_th:g}" + (
                        choose(f" + SMA semanal {sma_wks}", f" + {sma_wks}w SMA") if sma_wks else ""),
                    "current_text": " · ".join(parts_cur),
                    "status_label": ov["label"],
                    "color": ov["color"],
                    "exit_steps": ov["exit_steps"],
                    "exit_split": ov["exit_split"],
                    "exit_split_reason": ov["exit_split_reason"],
                    "recommends_technical": ov["recommends_technical"],
                    "note": (
                        choose(
                            f"Reparto sugerido: {ov['exit_split_reason']}.",
                            f"Suggested split: {ov['exit_split_reason']}.",
                        )
                        if ov.get("exit_split_reason")
                        else ov.get("reason") or ""
                    ),
                })

    # 4. Thesis reviews history
    reviews: List[Dict[str, Any]] = []
    if analysis_id:
        for rv in conn.execute(
            "SELECT id, cutoff, reviewed_at, thesis_state, alert_level, alert_label, alert_cause, "
            "price, implied_return, reason, mode FROM review WHERE analysis_id = ? ORDER BY cutoff DESC, id DESC LIMIT 15",
            (analysis_id,),
        ).fetchall():
            reviews.append(dict(rv))

    return {
        "pair_state": pair_state,
        "exit_criteria": exit_criteria,
        "invalidation_rules": invalidation_rules,
        "confirm_rules": confirm_rules,
        "cross_confirmed": cross_confirmed,
        "triggered_groups": sorted(triggered_groups),
        "fast_history": fast_history[:12],
        "reviews": reviews,
        "latest_review": reviews[0] if reviews else None,
    }


def load_deep_diff_view(new_analysis_id: int, prev_analysis_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Loads differential view comparing `new_analysis_id` against `prev_analysis_id` (or its immediate predecessor)."""
    from src.deep import reconcile as REC

    conn = _connect_if_exists()
    if conn is None:
        return None
    try:
        cur = conn.execute(
            "SELECT a.id, a.cik, a.cutoff, a.mode, c.ticker, c.name, "
            "a.strategy_id "
            "FROM analysis a JOIN company c ON c.cik=a.cik "
            "WHERE a.id=? AND a.stage='done'",
            (new_analysis_id,),
        ).fetchone()
        if not cur:
            return None
        sid = cur["strategy_id"]
        siblings = conn.execute(
            "SELECT a.id, a.cutoff, a.mode, a.strategy_id "
            "FROM analysis a "
            "WHERE a.cik=? AND a.strategy_id=? "
            "AND a.stage='done' AND a.mode='llm' ORDER BY a.id DESC",
            (cur["cik"], sid),
        ).fetchall()

        pid = prev_analysis_id or REC.previous_analysis_id(conn, cur["cik"], sid, new_analysis_id)
        if not pid:
            return {
                "available": False,
                "ticker": cur["ticker"],
                "name": cur["name"],
                "strategy_id": sid,
                "new_id": new_analysis_id,
                "new_cutoff": cur["cutoff"],
                "siblings": [dict(s) for s in siblings],
                "reconciliation": None,
            }
        rec = REC.load_reconciliation(conn, new_analysis_id)
        if rec is None or rec["prev_analysis_id"] != pid:
            diff = REC.compute_diff(conn, pid, new_analysis_id)
            rec = {
                "id": None,
                "prev_analysis_id": pid,
                "new_analysis_id": new_analysis_id,
                "cutoff": cur["cutoff"],
                "status": "python_only",
                "llm_key": None,
                "diff": diff,
                "summary": None,
                "updated_at": None,
            }
        return {
            "available": True,
            "ticker": cur["ticker"],
            "name": cur["name"],
            "strategy_id": sid,
            "new_id": new_analysis_id,
            "prev_id": pid,
            "siblings": [dict(s) for s in siblings],
            "reconciliation": rec,
            "needs_llm": REC.needs_llm_reconciliation(rec.get("diff")),
        }
    finally:
        conn.close()


_CAL_COLORS = {
    "earnings": "#2563eb",
    "ex_dividend": "#166534",
    "dividend_pay": "#0f766e",
    "milestone": "#8c5608",
}

_CAL_KIND_ES = {
    "earnings": "Resultados",
    "ex_dividend": "Ex-dividendo",
    "dividend_pay": "Pago dividendo",
    "milestone": "Hito DEEP",
}

_CAL_KIND_EN = {
    "earnings": "Earnings",
    "ex_dividend": "Ex-dividend",
    "dividend_pay": "Dividend pay",
    "milestone": "DEEP milestone",
}

_CAL_SHORT_ES = {
    "earnings": "Resultados",
    "ex_dividend": "Ex-div.",
    "dividend_pay": "Pago div.",
    "milestone": "Hito DEEP",
}

_CAL_SHORT_EN = {
    "earnings": "Earnings",
    "ex_dividend": "Ex-div.",
    "dividend_pay": "Div. pay",
    "milestone": "DEEP milestone",
}


def _cal_kind(event_type: str, default: Optional[str] = None) -> str:
    table = _CAL_KIND_EN if i18n.active_lang() == "en" else _CAL_KIND_ES
    return table.get(event_type, event_type if default is None else default)


def _cal_short(event_type: str, default: Optional[str] = None) -> str:
    table = _CAL_SHORT_EN if i18n.active_lang() == "en" else _CAL_SHORT_ES
    return table.get(event_type, event_type if default is None else default)


def _localize_cal_text(text: str) -> str:
    """Translates standard Spanish calendar strings stored in SQLite when viewing in English."""
    if not text or i18n.active_lang() != "en":
        return text or ""
    t = str(text)
    repls = (
        (": resultados trimestrales", ": quarterly earnings"),
        (": fecha ex-dividendo", ": ex-dividend date"),
        (": pago de dividendo", ": dividend payment"),
        (": hito DEEP", ": DEEP milestone"),
        ("$/acc.", "/sh."),
        ("Fecha estimada por Yahoo Finance.", "Estimated date from Yahoo Finance."),
        ("Fecha confirmada por Yahoo Finance.", "Confirmed date from Yahoo Finance."),
        ("Fecha estimada por calendario.", "Estimated calendar date."),
        ("Fecha ex-dividendo anunciada (", "Announced ex-dividend date ("),
        ("fuente Yahoo Finance", "source: Yahoo Finance"),
        ("Pago de dividendo estimado (", "Estimated dividend payment ("),
    )
    for es_s, en_s in repls:
        if es_s in t:
            t = t.replace(es_s, en_s)
    return t


def _localize_cal_row(cr: Dict[str, Any]) -> Dict[str, Any]:
    cr["kind_es"] = _cal_kind(cr["event_type"])
    cr["status_es"] = choose("Confirmada", "Confirmed") if cr.get("status") == "confirmed" else choose("Estimada", "Estimated")
    if cr.get("title"):
        cr["title"] = _localize_cal_text(cr["title"])
    if cr.get("detail"):
        cr["detail"] = _localize_cal_text(cr["detail"])
    return cr


def search_company_token(query: str) -> Optional[str]:
    """Resolves a free-text search (ticker, CIK, or partial company name) into a valid US ticker/CIK."""
    raw = str(query or "").strip()
    if not raw:
        return None
    up = raw.upper()
    conn = _connect_if_exists()
    if conn is not None:
        try:
            # 1. Exact ticker or exact/zero-padded CIK in SQLite
            row = conn.execute(
                "SELECT ticker, cik FROM company WHERE UPPER(ticker)=? OR cik=? LIMIT 1",
                (up, up.zfill(10) if up.isdigit() else up),
            ).fetchone()
            if row:
                return (row["ticker"] or row["cik"]).upper()
            # 2. Partial company name match in SQLite (prefer companies with DEEP/portfolio/watchlist)
            like = f"%{raw.lower()}%"
            name_row = conn.execute(
                "SELECT c.ticker, c.cik FROM company c "
                "LEFT JOIN portfolio_position p ON p.cik = c.cik AND p.status = 'open' "
                "LEFT JOIN watchlist_item w ON w.cik = c.cik AND w.status = 'active' "
                "WHERE LOWER(c.name) LIKE ? OR LOWER(c.ticker) LIKE ? "
                "ORDER BY (p.id IS NOT NULL) DESC, (w.id IS NOT NULL) DESC, LENGTH(c.name) ASC LIMIT 1",
                (like, like),
            ).fetchone()
            if name_row:
                return (name_row["ticker"] or name_row["cik"]).upper()
            # 3. Fallback to US SEC universe resolver (handles valid US tickers not yet imported)
            from src.portfolio.market import resolve_us_company

            try:
                comp = resolve_us_company(conn, up)
                return (comp.get("ticker") or comp.get("cik") or up).upper()
            except Exception:
                return None
        finally:
            conn.close()
    return None


def calendar_events_for_fullcalendar(
    start_iso: str,
    end_iso: str,
    scope: str = "all",
    event_type: str = "all",
) -> List[Dict[str, Any]]:
    from src.monitoring.calendar import list_calendar_events

    conn = _connect_if_exists()
    if conn is None:
        return []
    try:
        rows = list_calendar_events(conn, start_iso[:10], end_iso[:10], scope=scope, event_type=event_type)
        fc = []
        for r in rows:
            col = _CAL_COLORS.get(r["event_type"], "#475569")
            est = r["status"] != "confirmed"
            prefix = "~ " if est else ""
            short_kind = _cal_short(r["event_type"], r["title"])
            strategy = strategy_label(r["strategy_id"]) if r["strategy_id"] else ""
            caption = f"{short_kind} · {strategy} · {r['detail'] or r['title']}" if strategy else short_kind
            fc.append({
                "id": str(r["id"]),
                "title": f"{prefix}{r['ticker']} · {caption}",
                "start": r["event_date"],
                "allDay": True,
                "url": r["url"],
                "backgroundColor": col,
                "borderColor": col,
                "classNames": ["fc-ev-estimated"] if est else [],
                "extendedProps": {
                    "ticker": r["ticker"],
                    "strategy_label": strategy,
                    "full_title": r["title"],
                    "kind_es": _cal_kind(r["event_type"]),
                    "event_type": r["event_type"],
                    "status": r["status"],
                    "status_es": choose("Confirmada", "Confirmed") if r["status"] == "confirmed" else choose("Estimada", "Estimated"),
                    "source": r["source"],
                    "time_hint": r["time_hint"],
                    "detail": r["detail"],
                    "in_portfolio": r["in_portfolio"],
                    "in_watchlist": r["in_watchlist"],
                },
            })
        return fc
    finally:
        conn.close()


def _load_weekly_summary(conn: sqlite3.Connection, today_iso: str) -> Dict[str, Any]:
    from src.monitoring.config import load as load_mon_cfg
    from src.monitoring.triggers import get_last_weekly_review, tracked_targets

    default_days = int(load_mon_cfg()["weekly_summary"]["default_days"])
    last_mark = get_last_weekly_review(conn)
    has_ts = bool(last_mark and "T" in str(last_mark))
    since_iso = last_mark[:10] if last_mark else (date.fromisoformat(today_iso) - timedelta(days=default_days)).isoformat()
    since_ts = str(last_mark) if has_ts else f"{since_iso}T00:00:00+00:00"
    if last_mark:
        mark_disp = f"{last_mark[:10]} {last_mark[11:16]} UTC" if has_ts and len(last_mark) >= 16 else since_iso
        label = choose(f"Desde tu última revisión ({mark_disp})", f"Since your last review ({mark_disp})")
    else:
        label = choose(f"Últimos {default_days} días (desde {since_iso})", f"Last {default_days} days (since {since_iso})")

    from src.monitoring.triggers import localize_event
    rows = [localize_event(dict(r)) for r in conn.execute(
        "SELECT * FROM monitoring_event ORDER BY recommends_deep DESC, event_date DESC, id DESC"
    ).fetchall()]
    ev_list = []
    resolved = []
    for r in rows:
        d = dict(r)
        d["strategy_label"] = strategy_label(d.get("strategy_id")) if d.get("strategy_id") else ""
        det_at = str(d.get("detected_at") or "")
        dec_at = str(d.get("decided_at") or "")
        ev_dt = str(d.get("event_date") or "")

        if has_ts:
            is_new_active = (det_at > since_ts) if det_at else (ev_dt > since_iso)
            is_in_period_closed = (dec_at > since_ts) if dec_at else is_new_active
        else:
            is_new_active = (ev_dt >= since_iso) or (det_at[:10] >= since_iso)
            is_in_period_closed = is_new_active or (dec_at[:10] >= since_iso)

        if d["status"] in ("resolved", "dismissed"):
            if is_in_period_closed:
                resolved.append(d)
        elif is_new_active:
            ev_list.append(d)

    triggers = [e for e in ev_list if e["recommends_deep"] and e["status"] in ("unread", "read")]
    context = [e for e in ev_list if not e["recommends_deep"] and e["status"] in ("unread", "read")]

    tracked = tracked_targets(conn)
    active_ciks = {e["cik"] for e in triggers + context}
    quiet = []
    seen_q = set()
    for t in tracked:
        if t["cik"] not in active_ciks and t["cik"] not in seen_q:
            seen_q.add(t["cik"])
            quiet.append({"cik": t["cik"], "ticker": t["ticker"], "name": t["name"],
                          "in_portfolio": t["in_portfolio"], "in_watchlist": t["in_watchlist"]})

    news_count = conn.execute(
        "SELECT COUNT(*) FROM company_news WHERE published_at >= ?",
        (since_iso,),
    ).fetchone()[0]
    return {
        "since_iso": since_iso,
        "last_reviewed_at": last_mark,
        "label": label,
        "triggers": triggers,
        "context": context,
        "resolved": resolved,
        "quiet_companies": quiet,
        "news_count": news_count,
        "tracked_count": len({t["cik"] for t in tracked}),
    }


def load_news_calendar_view(
    scope: str = "all",
    event_type: str = "all",
    agenda_days: int = 30,
    show_resolved: bool = False,
) -> Dict[str, Any]:
    """Unified view for `/news`: FullCalendar + 15/30/60d agenda + SEC/Insiders tray + weekly summary + grouped news."""
    from src.monitoring.calendar import list_calendar_events
    from src.monitoring.config import load as load_mon_cfg
    from src.monitoring.news import grouped_recent_news
    from src.monitoring.triggers import tracked_targets

    today_iso = date.today().isoformat()
    today_d = date.fromisoformat(today_iso)
    cfg = load_mon_cfg()
    conn = _connect_if_exists()
    if conn is None:
        return {
            "available": False,
            "today_iso": today_iso,
            "scope": scope,
            "event_type": event_type,
            "agenda_days": agenda_days,
            "agenda": [],
            "fc_events": [],
            "triggers": [],
            "context_events": [],
            "resolved_events": [],
            "quiet_companies": [],
            "news_groups": [],
            "weekly": None,
            "tracked_count": 0,
        }
    try:
        windows = [int(d) for d in _calendar_cfg()["agenda_windows_days"]]
        win_days = agenda_days if agenda_days in windows else windows[len(windows) // 2]
        agenda_end = (today_d + timedelta(days=win_days)).isoformat()
        agenda_raw = list_calendar_events(conn, today_iso, agenda_end, scope=scope, event_type=event_type)
        for ev in agenda_raw:
            _localize_cal_row(ev)
            ev["strategy_label"] = strategy_label(ev["strategy_id"]) if ev["strategy_id"] else ""

        fc_start = (today_d - timedelta(days=30)).isoformat()
        fc_end = (today_d + timedelta(days=180)).isoformat()
        fc_events = calendar_events_for_fullcalendar(fc_start, fc_end, scope=scope, event_type=event_type)

        ev_rows = conn.execute(
            "SELECT * FROM monitoring_event ORDER BY recommends_deep DESC, event_date DESC, id DESC LIMIT 200"
        ).fetchall()
        from src.monitoring.triggers import localize_event
        all_evs = [localize_event(dict(r)) for r in ev_rows]
        triggers = [
            e for e in all_evs
            if (e["recommends_deep"] or e.get("severity") == "trigger") and e["status"] in ("unread", "read")
        ]
        context_events = [
            e for e in all_evs
            if not (e["recommends_deep"] or e.get("severity") == "trigger") and e["status"] in ("unread", "read")
        ]
        resolved_events = [e for e in all_evs if e["status"] in ("resolved", "dismissed")][:40] if show_resolved else []

        tracked = tracked_targets(conn)
        busy_ciks = {e["cik"] for e in triggers + context_events}
        quiet_companies = []
        seen_q = set()
        for t in tracked:
            if t["cik"] not in busy_ciks and t["cik"] not in seen_q:
                seen_q.add(t["cik"])
                quiet_companies.append(t)

        news_groups = grouped_recent_news(conn, as_of=today_iso, days=int(cfg["news"]["display_days"]))
        weekly = _load_weekly_summary(conn, today_iso)
        return {
            "available": True,
            "today_iso": today_iso,
            "scope": scope,
            "event_type": event_type,
            "agenda_days": win_days,
            "agenda_windows": windows,
            "agenda": agenda_raw,
            "fc_events": fc_events,
            "triggers": triggers,
            "context_events": context_events,
            "resolved_events": resolved_events,
            "show_resolved": show_resolved,
            "quiet_companies": quiet_companies,
            "news_groups": news_groups,
            "weekly": weekly,
            "tracked_count": len({t["cik"] for t in tracked}),
        }
    finally:
        conn.close()


def _calendar_cfg() -> Dict[str, Any]:
    from src.monitoring.config import load as load_monitoring_cfg

    return load_monitoring_cfg()["calendar"]


def _home_mini_calendar(conn: Optional[sqlite3.Connection], today_iso: str) -> Dict[str, Any]:
    """Builds a compact current-month calendar grid (Mon..Sun) with event dots for the Home page."""
    import calendar as _cal

    td = date.fromisoformat(today_iso)
    year, month = td.year, td.month
    first_day = date(year, month, 1)
    last_dom = _cal.monthrange(year, month)[1]
    last_day = date(year, month, last_dom)

    events_by_day: Dict[str, List[Dict[str, Any]]] = {}
    if conn is not None:
        try:
            from src.monitoring.calendar import list_calendar_events

            for ev in list_calendar_events(conn, first_day.isoformat(), last_day.isoformat(), scope="all", event_type="all"):
                dkey = str(ev["event_date"])[:10]
                et = str(ev.get("event_type") or "")
                dot_cls = (
                    "is-earnings" if et == "earnings"
                    else ("is-div" if et in ("ex_dividend", "dividend_pay") else "is-milestone")
                )
                events_by_day.setdefault(dkey, []).append({
                    "ticker": ev["ticker"],
                    "kind": _cal_kind(et),
                    "dot": dot_cls,
                    "title": _localize_cal_text(ev.get("title") or ""),
                    "url": ev.get("url") or "/journal?tab=calendario",
                })
        except sqlite3.OperationalError:
            pass

    cal_obj = _cal.Calendar(firstweekday=0)  # Monday
    weeks: List[List[Dict[str, Any]]] = []
    for wk in cal_obj.monthdatescalendar(year, month):
        row = []
        for d in wk:
            iso = d.isoformat()
            day_evs = events_by_day.get(iso, [])
            dots = []
            for de in day_evs:
                if de["dot"] not in dots:
                    dots.append(de["dot"])
            tip = " · ".join(f"{de['ticker']} ({de['kind']})" for de in day_evs[:4])
            row.append({
                "day": d.day,
                "iso": iso,
                "in_month": d.month == month,
                "is_today": d == td,
                "events": day_evs,
                "dots": dots[:3],
                "tip": tip,
            })
        weeks.append(row)

    month_names_es = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre")
    month_names_en = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
    month_label = f"{(month_names_en if i18n.active_lang() == 'en' else month_names_es)[month - 1]} {year}"
    weekdays = ("M", "T", "W", "T", "F", "S", "S") if i18n.active_lang() == "en" else ("L", "M", "X", "J", "V", "S", "D")
    return {
        "month_label": month_label,
        "weekdays": weekdays,
        "weeks": weeks,
        "month_event_count": sum(len(v) for v in events_by_day.values()),
    }


def _upcoming_15_days(conn: Optional[sqlite3.Connection], today_iso: str) -> List[Dict[str, Any]]:
    """Upcoming days for Homepage (`calendar.upcoming_home_days`): reads unified `calendar_event` first,
    falling back to DEEP milestones."""
    if conn is None:
        return []
    horizon = (date.fromisoformat(today_iso) + timedelta(days=int(_calendar_cfg()["upcoming_home_days"]))).isoformat()
    try:
        from src.monitoring.calendar import list_calendar_events

        cal_rows = list_calendar_events(conn, today_iso, horizon, scope="all", event_type="all")
        if cal_rows:
            return [
                {
                    "date": r["event_date"],
                    "ticker": r["ticker"],
                    "kind": _cal_kind(r["event_type"]),
                    "event_type": r["event_type"],
                    "status": r["status"],
                    "status_es": choose("Confirmada", "Confirmed") if r["status"] == "confirmed" else choose("Estimada", "Estimated"),
                    "title": _localize_cal_text(r["title"]),
                    "detail": _localize_cal_text(r["detail"]),
                    "url": r["url"],
                }
                for r in cal_rows[:12]
            ]
    except sqlite3.OperationalError:
        pass

    # Fallback when `calendar_event` has not been synced yet
    events: List[Dict[str, Any]] = []
    try:
        from src.deep.current import current_analyses as _current_analyses
        cur_ids = [int(a["id"]) for a in _current_analyses(conn)]
        if cur_ids:
            marks = ",".join("?" for _ in cur_ids)
            ms = conn.execute(
                "SELECT r.deadline, r.description, c.ticker, "
                "a.strategy_id, a.id AS analysis_id "
                "FROM rule r JOIN analysis a ON a.id=r.analysis_id JOIN company c ON c.cik=a.cik "
                f"WHERE r.kind='confirm' AND r.deadline IS NOT NULL AND r.deadline >= ? AND r.deadline <= ? "
                f"AND a.id IN ({marks}) "
                "ORDER BY r.deadline ASC",
                (today_iso, horizon, *cur_ids),
            ).fetchall()
        else:
            ms = []
        for r in ms:
            events.append({
                "date": r["deadline"][:10],
                "ticker": r["ticker"],
                "kind": choose("Hito DEEP", "DEEP milestone"),
                "event_type": "milestone",
                "status": "confirmed",
                "status_es": choose("Confirmada", "Confirmed"),
                "title": F.clean_text(r["description"]),
                "url": f"/deep/{r['analysis_id']}",
            })

    except sqlite3.OperationalError:
        pass
    events.sort(key=lambda e: (e["date"], e["ticker"]))
    return events[:12]


def load_user_settings_view() -> Dict[str, Any]:
    """The user's adjustable settings grouped for the Ajustes form, with values written as typed."""
    from src import user_settings

    def shown(kind: str, v: Any) -> str:
        if v is None:
            return ""
        if kind == "pct":
            return F.num(v * 100, 1).removesuffix(",0").removesuffix(".0")
        if kind == "tranches":
            return " / ".join(F.num(x * 100, 1).removesuffix(",0").removesuffix(".0") for x in v)
        if kind == "strategy_weights":
            if isinstance(v, dict):
                return " / ".join(
                    F.num(float(v.get(k, 0.0)) * 100, 1).removesuffix(",0").removesuffix(".0")
                    for k in valid_strategy_ids()
                )
            return str(v)
        if kind == "money":
            return F.num(v, 2).removesuffix(",00").removesuffix(".00")
        if kind == "days":
            return str(int(v))
        return str(v)

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in user_settings.rows():
        unit = {"pct": "%", "money": "€", "days": choose("días", "days"), "strategy_weights": "%"}.get(r["kind"], "")
        if r["key"].endswith("_usd"):
            unit = "$"
        groups.setdefault(r["group"], []).append({
            **r, "shown": shown(r["kind"], r["value"]), "default_shown": shown(r["kind"], r["default"]),
            "unit": unit,
        })
    return {"groups": groups, "any_overridden": any(r["overridden"] for g in groups.values() for r in g)}


def load_settings_health_view() -> Dict[str, Any]:
    """Loads `federales health` reports and pending/recent LLM proposals for Settings · Data Quality."""
    from src.financials import health
    from src.financials.config import load_config

    conn = _connect_if_exists()
    cfg = health.config()
    labels = {r["id"]: i18n.pick(r, "label") for r in cfg["categories"]}
    from src.monitoring.maintenance import last_maintenance
    fd = load_config()
    concepts = sorted(load_config().concepts.keys())
    no_model_why = health.no_model()

    if conn is None:
        return {
            "available": False,
            "runs": [],
            "pending_proposals": [],
            "decided_proposals": [],
            "concepts": concepts,
            "financial_data_version": fd.version,
            "splits": health.splits_report(),
            "maintenance": last_maintenance(),
            "no_model_why": no_model_why,
            "category_labels": labels,
        }

    try:
        rows = conn.execute(
            "SELECT run_dir, strategy_id, cutoff, review, recorded_at FROM data_quality_run "
            "ORDER BY cutoff DESC, recorded_at DESC"
        ).fetchall()
        seen_strats = set()
        reports: List[Dict[str, Any]] = []
        for r in rows:
            sid = r["strategy_id"]
            if sid in seen_strats:
                continue
            seen_strats.add(sid)
            try:
                rep = health.report(conn, r["run_dir"])
            except Exception:
                continue
            raw_rev = (r["review"] or "").strip()
            if raw_rev == "done":
                rev_es, rev_color = choose("hecha", "done"), "green"
            elif raw_rev == "waiting":
                rev_es, rev_color = choose("esperando a la skill", "waiting for skill"), "amber"
            elif raw_rev.startswith("skipped"):
                rev_es, rev_color = choose("omitida sin modelo", "skipped (no model)"), "none"
            elif rep["review_due"]:
                rev_es, rev_color = choose("pendiente de revisar", "review due"), "amber"
            else:
                rev_es, rev_color = choose("no hace falta", "not needed"), "green"

            cat_rows = []
            for k in sorted(set(rep["categories"]) | set(rep["categories_before"]), key=lambda x: -rep["categories"].get(x, 0)):
                cat_rows.append({
                    "id": k,
                    "label": labels.get(k, k),
                    "now": rep["categories"].get(k, 0),
                    "before": rep["categories_before"].get(k, 0),
                })

            reports.append({
                "run_dir": r["run_dir"],
                "run_name": Path(r["run_dir"]).name,
                "strategy_id": sid,
                "cutoff": r["cutoff"],
                "previous_cutoff": rep["previous_cutoff"],
                "companies": rep["companies"],
                "categories": cat_rows,
                "regressions": rep["regressions"],
                "regressions_count": len({c["cik"] for c in rep["regressions"]}),
                "review_due": rep["review_due"],
                "review_reasons": rep["review_reasons"],
                "review_status_es": rev_es,
                "review_color": rev_color,
                "review_raw": raw_rev,
            })

        pending = health.proposals(conn, status="pending")
        all_props = health.proposals(conn, status=None)
        decided = [p for p in all_props if p["status"] != "pending"][:15]
        for p in pending + decided:
            p["category_label"] = labels.get(p["category"], p["category"])

        return {
            "available": True,
            "runs": reports,
            "pending_proposals": pending,
            "decided_proposals": decided,
            "concepts": concepts,
            "financial_data_version": fd.version,
            "splits": health.splits_report(),
            "maintenance": last_maintenance(),
            "no_model_why": no_model_why,
            "category_labels": labels,
        }
    finally:
        conn.close()


# Label of each home inbox item: only objective triggers and thesis alerts say «Revisar DEEP».
_ATTENTION_PILL = {
    "concentration_position": "Peso de la posición",
    "concentration_sector": "Peso del sector",
    "above_ceiling": "Sobre el techo DEEP",
    "correlation": "Correlación",
    "corporate_action_notice": "Evento corporativo",
    "deep_alert": "Alerta de tesis",
    "watchlist_price": "Precio",
}

_ATTENTION_PILL_EN = {
    "concentration_position": "Position weight",
    "concentration_sector": "Sector weight",
    "above_ceiling": "Above DEEP ceiling",
    "correlation": "Correlation",
    "corporate_action_notice": "Corporate action",
    "deep_alert": "Thesis alert",
    "watchlist_price": "Price",
}


def _attention_pill(kind: Optional[str]) -> str:
    if i18n.active_lang() == "en":
        return _ATTENTION_PILL_EN.get(kind or "", "Attention")
    return _ATTENTION_PILL.get(kind or "", "Atención")


def _first_steps(last_update: Optional[str], deep_count: int, wl_count: int, trades: int) -> Dict[str, Any]:
    """Checklist for a new installation; each step is ticked from the real state of data/."""
    from src import user_settings

    ua = os.getenv("SEC_USER_AGENT", "").strip()
    saved = user_settings.stored()
    steps = [
        {
            "label": choose(
                "Escribe tu identificación para la SEC (SEC_USER_AGENT en el fichero .env)",
                "Set your SEC identification (SEC_USER_AGENT in the .env file)",
            ),
            "done": bool(ua) and "example" not in ua and "ejemplo" not in ua,
            "url": None,
        },
        {
            "label": choose(
                "Revisa tus Ajustes: liquidez disponible y modo de análisis (con o sin LLM)",
                "Review your Settings: available cash and analysis mode (with or without LLM)",
            ),
            "done": bool(saved),
            "url": "/settings",
        },
        {
            "label": choose(
                "Pulsa «Actualizar» para traer precios, Macro, avisos y calendario",
                "Click “Update” to fetch prices, Macro, alerts, and calendar",
            ),
            "done": bool(last_update),
            "url": None,
        },
        {
            "label": choose(
                "Lanza el filtro FAST de una estrategia",
                "Run a strategy's FAST screening",
            ),
            "done": bool(list_fast_runs()),
            "url": "/fast",
        },
        {
            "label": choose(
                "Analiza con DEEP alguna empresa seleccionada",
                "Run DEEP research on a selected company",
            ),
            "done": deep_count > 0,
            "url": "/deep",
        },
        {
            "label": choose(
                "Añade empresas a la Watchlist o registra tu primera operación",
                "Add companies to your Watchlist or log your first trade",
            ),
            "done": wl_count > 0 or trades > 0,
            "url": "/watchlist",
        },
    ]
    done = sum(s["done"] for s in steps)
    return {"steps": steps, "done": done, "total": len(steps), "complete": done == len(steps)}


def _discover() -> List[Dict[str, Any]]:
    """Latest FAST run per strategy via one targeted SQL aggregation (avoids hydrating ~1,500 rows)."""
    conn = _connect_if_exists()
    if conn is None:
        return []
    today = date.today()
    out: List[Dict[str, Any]] = []
    try:
        runs = conn.execute(
            "SELECT f.id, f.run_dir, f.run_name, f.strategy_id, f.data_cutoff "
            "FROM fast_run f "
            "WHERE f.is_control = 0 AND EXISTS (SELECT 1 FROM fast_company_result fr WHERE fr.fast_run_id = f.id) "
            "ORDER BY f.is_latest DESC, f.data_cutoff DESC, (f.strategy_id = ?) DESC, f.id DESC",
            (default_strategy_id(),),
        ).fetchall()
        latest_by_sid: List[sqlite3.Row] = []
        seen = set()
        for r in runs:
            sid = str(r["strategy_id"] or "")
            if sid and sid not in seen:
                seen.add(sid)
                latest_by_sid.append(r)
        if not latest_by_sid:
            return []
        run_ids = [int(r["id"]) for r in latest_by_sid]
        marks = ",".join("?" for _ in run_ids)
        counts_map: Dict[int, Dict[str, int]] = {rid: {"auto": 0, "manual": 0, "scored": 0} for rid in run_ids}
        agg_rows = conn.execute(
            f"SELECT fast_run_id, gate, failure_type, passed_filter, COUNT(*) AS cnt "
            f"FROM fast_company_result WHERE fast_run_id IN ({marks}) "
            "GROUP BY fast_run_id, gate, failure_type, passed_filter",
            tuple(run_ids),
        ).fetchall()
        for ar in agg_rows:
            bucket = counts_map[int(ar["fast_run_id"])]
            cnt = int(ar["cnt"] or 0)
            if ar["passed_filter"]:
                bucket["scored"] += cnt
            if ar["failure_type"] != "ENTRY_VETO":
                if ar["gate"] == "auto":
                    bucket["auto"] += cnt
                elif ar["gate"] == "manual":
                    bucket["manual"] += cnt
        for r in latest_by_sid:
            rid = int(r["id"])
            sid = str(r["strategy_id"])
            rname = r["run_name"] or Path(str(r["run_dir"] or "")).name or f"run_{rid}"
            sel_cfg = selection_config(sid)
            max_auto = int(sel_cfg["max_auto_companies"])
            raw_auto = counts_map[rid]["auto"]
            eff_auto = min(raw_auto, max_auto)
            eff_manual = counts_map[rid]["manual"] + max(0, raw_auto - max_auto)
            try:
                age = (today - date.fromisoformat(str(r["data_cutoff"])[:10])).days
            except ValueError:
                age = None
            out.append({
                "name": rname,
                "strategy_id": sid,
                "label": strategy_label(sid),
                "cutoff": str(r["data_cutoff"] or ""),
                "age_days": age,
                "auto": eff_auto,
                "manual": eff_manual,
                "scored": counts_map[rid]["scored"],
                "auto_threshold": sel_cfg.get("auto_threshold"),
                "manual_threshold": sel_cfg.get("manual_threshold"),
            })
        return out
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _superseded_unfinished(conn, a, *, _cur_map: Optional[Dict[Tuple[str, str], Any]] = None) -> bool:
    """An unfinished analysis older than the finished one in force (same or newer facts) is an abandoned run:
    hidden in Inicio and DEEP (retention cleans it). A newer rerun stays visible so it can be continued or cancelled."""
    if _cur_map is not None:
        cur_done = _cur_map.get((str(a["cik"]), str(a["strategy_id"] or "")))
    else:
        from src.deep.current import current_analysis
        cur_done = current_analysis(conn, a["cik"], a["strategy_id"])
    return (
        cur_done is not None
        and int(a["id"]) < int(cur_done["id"])
        and (cur_done["facts_as_of"] or cur_done["cutoff"]) >= (a["facts_as_of"] or a["cutoff"])
    )


def _deep_progress() -> Dict[str, Any]:
    """Analyses genuinely in progress (ignoring stale abandoned runs superseded by a done run),
    plus the most recently finished DEEP analyses (last 7 days, newest first)."""
    from src.deep.current import current_analyses, in_progress_analyses

    conn = _connect_if_exists()
    try:
        todo_raw = in_progress_analyses(conn) if conn else []
        cur_map = (
            {(str(r["cik"]), str(r["strategy_id"] or "")): r for r in current_analyses(conn)}
            if (conn and todo_raw) else {}
        )
        llm_on = deep_llm.is_llm_enabled(conn)
        active_items: List[Dict[str, Any]] = []
        paused_items: List[Dict[str, Any]] = []
        unfinished_items: List[Dict[str, Any]] = []
        failed_items: List[Dict[str, Any]] = []
        for a in todo_raw:
            if _superseded_unfinished(conn, a, _cur_map=cur_map):
                continue
            item = {
                "id": a["id"],
                "ticker": a["ticker"] or a["cik"],
                "strategy_id": a["strategy_id"],
                "strategy_label": strategy_label(a["strategy_id"]),
                "label": f"{a['ticker'] or a['cik']} ({strategy_label(a['strategy_id'])})",
            }
            if a.get("failure"):
                failed_items.append(item)
            elif a.get("paused_needs_llm"):
                paused_items.append(item)
            elif a.get("running"):
                active_items.append(item)
            else:
                unfinished_items.append(item)

        ready_to_read: List[Dict[str, Any]] = []
        if conn is not None:
            from src.monitoring.triggers import get_read_deep_ids

            read_ids = get_read_deep_ids(conn)
            since_iso = (date.today() - timedelta(days=7)).isoformat()
            recent_rows = conn.execute(
                "SELECT a.id, a.cik, c.ticker, a.strategy_id, a.cutoff, a.updated_at "
                "FROM analysis a JOIN company c ON c.cik = a.cik "
                "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
                "WHERE a.stage = 'done' AND COALESCE(f.is_control, 0) = 0 "
                "AND SUBSTR(COALESCE(a.updated_at, a.cutoff), 1, 10) >= ? "
                "ORDER BY COALESCE(a.updated_at, a.cutoff) DESC, a.id DESC LIMIT 12",
                (since_iso,),
            ).fetchall()
            seen_pairs = set()
            for rr in recent_rows:
                aid = int(rr["id"])
                pair = (rr["cik"], rr["strategy_id"])
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                if aid in read_ids:
                    continue
                ready_to_read.append({
                    "id": aid,
                    "ticker": (rr["ticker"] or rr["cik"]).upper(),
                    "strategy_id": rr["strategy_id"],
                    "strategy_label": strategy_label(rr["strategy_id"]),
                    "updated_date": str(rr["updated_at"] or rr["cutoff"])[:10],
                })
                if len(ready_to_read) >= 3:
                    break
    finally:
        if conn:
            conn.close()
    return {
        "in_progress": [x["label"] for x in active_items],
        "in_progress_items": active_items,
        "paused_in_progress": [x["label"] for x in paused_items],
        "unfinished": [x["label"] for x in unfinished_items],
        "failed": [x["label"] for x in failed_items],
        "ready_to_read": ready_to_read,
        "llm_enabled": llm_on,
        "answered": deep_llm.answered(),
        "waiting": deep_llm.pending(),
    }


def load_dashboard_summary() -> Dict[str, Any]:
    """Minimalist 4-block homepage payload: (1) Macro 1-line strip + full Update button,
    (2) 3-tier 'Requiere tu atención' inbox + weekly summary, (3) Compact Portfolio pulse,
    (4) Real Upcoming 15 days from unified calendar."""
    today_iso = date.today().isoformat()
    macro = load_macro_view(years=1)
    pf, wl, last_update = _load_portfolio_and_watchlist(as_of=today_iso)

    needs_review: List[Dict[str, Any]] = []
    context_items: List[Dict[str, Any]] = []

    m = macro.get("complete_snap") if macro.get("available") else None
    tac = (m or {}).get("tactical") or {}
    if tac.get("alert_level"):
        context_items.append({
            "kind": "macro_alert",
            "severity": "red" if tac["alert_level"] >= 3 else "amber",
            "title": choose(
                f"Aviso Macro «{tac['alert_label']}» (nivel {tac['alert_level']} de 3): volatilidad elevada en mercado",
                f"Macro Alert “{tac['alert_label']}” (level {tac['alert_level']} of 3): elevated market volatility",
            ),
            "detail": tac.get("note", ""),
            "url": "/watchlist",
            "cta": choose("Abrir Watchlist", "Open Watchlist"),
        })

    # Proposed dividends waiting 1-click confirmation
    if pf["proposed_dividends"]:
        n_div = len(pf["proposed_dividends"])
        tks = ", ".join(sorted({d["ticker"] for d in pf["proposed_dividends"]})[:5])
        context_items.append({
            "kind": "proposed_dividends",
            "severity": "green",
            "title": choose(
                f"{n_div} dividendo(s) propuesto(s) para confirmar en 1 clic",
                f"{n_div} proposed dividend(s) ready for 1-click confirmation",
            ),
            "detail": choose(
                f"Empresas: {tks}. Retención 15 % precalculada y editable.",
                f"Companies: {tks}. Pre-calculated 15% withholding, editable.",
            ),
            "url": "/portfolio#dividendos",
            "cta": choose("Confirmar dividendos", "Confirm dividends"),
        })

    # Objective monitoring events (Phase 4 triggers & context) + closed recommended tasks catalog
    conn = _connect_if_exists()
    upcoming: List[Dict[str, Any]] = []
    home_calendar: Dict[str, Any] = _home_mini_calendar(None, today_iso)
    weekly: Optional[Dict[str, Any]] = None
    quiet_companies: List[Dict[str, Any]] = []
    recent_news_groups: List[Dict[str, Any]] = []
    recommended_tasks: List[Dict[str, Any]] = []
    try:
        if conn is not None:
            from src import state as st
            from src.deep.current import current_analysis, resolvable_without_llm_types

            recommended_tasks = st.recommended_tasks(conn, as_of=today_iso)
            upcoming = _upcoming_15_days(conn, today_iso)
            home_calendar = _home_mini_calendar(conn, today_iso)
            try:
                from src.monitoring.news import grouped_recent_news
                from src.monitoring.triggers import tracked_targets

                from src.monitoring.triggers import localize_event

                # Home shows only companies followed now (open position or active Watchlist); the others keep
                # their alerts in the company page and reappear here when followed again.
                followed = {t["cik"] for t in tracked_targets(conn)}
                mon_rows = [localize_event(dict(r)) for r in conn.execute(
                    "SELECT * FROM monitoring_event WHERE status IN ('unread', 'read') "
                    "ORDER BY recommends_deep DESC, event_date DESC, id DESC LIMIT 200"
                ).fetchall() if r["cik"] in followed][:60]
                numeric_ev = set(resolvable_without_llm_types())
                llm_on_dash = deep_llm.is_llm_enabled(conn)
                from src.monitoring.triggers import pending_strategies

                for mr in mon_rows:
                    # Guard (point 11): NEVER recommend "Revisar DEEP" if the pair has no finished DEEP!
                    # A shared company event opens the analysis of a strategy that has not reviewed it yet.
                    ev_sid = (pending_strategies(dict(mr)) or [None])[0]
                    cur_a = current_analysis(conn, mr["cik"], ev_sid) if mr["recommends_deep"] else None
                    rec_deep = bool(mr["recommends_deep"] and cur_a is not None)
                    needs_llm_ev = bool(rec_deep and mr["event_type"] not in numeric_ev and not llm_on_dash)
                    dest_url = f"/deep/{cur_a['id']}" if rec_deep and cur_a else (mr["url"] or "/journal?tab=noticias")
                    item = {
                        "event_id": mr["id"],
                        "kind": mr["event_type"],
                        "ticker": mr["ticker"],
                        "strategy_id": mr["strategy_id"] or (ev_sid if rec_deep else ""),
                        "event_date": mr["event_date"],
                        "status": mr["status"],
                        "severity": "red" if rec_deep else ("green" if mr["severity"] == "positive" else "amber"),
                        "title": mr["title"],
                        "detail": mr["detail"],
                        "url": dest_url,
                        "cta": (
                            choose(f"Revisar DEEP de {mr['ticker']}", f"Review DEEP for {mr['ticker']}")
                            if rec_deep
                            else (
                                choose("Ver fuente", "View source")
                                if (dest_url or "").startswith("http")
                                else choose("Ver detalle", "View details")
                            )
                        ),
                        "recommends_deep": rec_deep,
                        "needs_llm_review": needs_llm_ev,
                    }
                    if rec_deep:
                        needs_review.append(item)
                    else:
                        context_items.append(item)

                recent_news_groups = grouped_recent_news(conn, as_of=today_iso, max_per_company=3)
                weekly = _load_weekly_summary(conn, today_iso)
                busy = {e.get("ticker") for e in needs_review + context_items if e.get("ticker")}
                seen_q = set()
                for t in tracked_targets(conn):
                    if t["ticker"] not in busy and t["ticker"] not in seen_q:
                        seen_q.add(t["ticker"])
                        quiet_companies.append(t)
            except sqlite3.OperationalError:
                pass

            try:
                n_prop = conn.execute("SELECT COUNT(*) FROM data_quality_proposal WHERE status='pending'").fetchone()[0]
                if n_prop > 0:
                    context_items.append({
                        "kind": "data_quality_proposals",
                        "severity": "amber",
                        "title": choose(
                            f"{n_prop} propuesta(s) de calidad de datos pendientes de revisar",
                            f"{n_prop} data quality proposal(s) pending review",
                        ),
                        "detail": choose(
                            "Etiquetas XBRL sugeridas por `honey_money health` listas para aceptar, ajustar o rechazar.",
                            "XBRL tags suggested by `honey_money health` ready to accept, adjust, or reject.",
                        ),
                        "url": "/settings",
                        "cta": choose("Ir a Ajustes", "Go to Settings"),
                    })
            except sqlite3.OperationalError:
                pass
    finally:
        if conn is not None:
            conn.close()

    # Portfolio & Watchlist alerts: severe ones to needs_review, opportunities/info to context_items
    for al in pf["alerts"] + wl["alerts"]:
        entry = {**al, "cta": choose("Ver detalle", "View details"), "pill": _attention_pill(al.get("kind"))}
        if al.get("severity") == "red" or al.get("kind") == "deep_alert":
            needs_review.append(entry)
        else:
            context_items.append(entry)

    # Also surface any finished DEEP company with alert >= 2 not already listed
    seen_deep_alerts = {(a.get("ticker"), a.get("kind")) for a in needs_review}
    deep = list_deep_analyses(latest_only=True)
    for r in deep.get("rows") or []:
        if r.get("alert_level") is not None and r["alert_level"] >= 2 and (r["ticker"], "deep_alert") not in seen_deep_alerts:
            rev_word_en = thesis_state_word(r["review_state"], lang="en") if r.get("review_state") else ""
            needs_review.append({
                "kind": "deep_alert",
                "severity": "red" if r["alert_level"] >= 3 else "amber",
                "ticker": r["ticker"],
                "strategy_id": r["strategy_id"],
                "recommends_deep": True,
                "title": choose(
                    f"{r['ticker']} (DEEP) — Alerta nivel {r['alert_level']} ({r['alert_label']})",
                    f"{r['ticker']} (DEEP) — Level {r['alert_level']} alert ({r['alert_label']})",
                ),
                "detail": choose(
                    f"Estrategia {strategy_label(r['strategy_id'])} · estado de tesis: {r['review_state']}.",
                    f"Strategy {strategy_label(r['strategy_id'])} · thesis state: {rev_word_en or r['review_state']}.",
                ),
                "url": f"/company/{r['ticker']}?strategy={r['strategy_id']}&tab=deep",
                "cta": choose("Abrir 360°", "Open 360°"),
            })

    sev_ord = {"red": 0, "amber": 1, "green": 2, "none": 3}
    needs_review.sort(key=lambda x: (sev_ord.get(x.get("severity", "none"), 9), x.get("title", "")))
    context_items.sort(key=lambda x: (sev_ord.get(x.get("severity", "none"), 9), x.get("title", "")))
    attention = needs_review + context_items

    from src.monitoring.maintenance import fast_refresh_recommendation

    fast_refresh = {"recommended": False, "reasons": [], "strategies": []}
    conn_fr = _connect_if_exists()
    if conn_fr is not None:
        try:
            fast_refresh = fast_refresh_recommendation(conn_fr, as_of=today_iso)
        finally:
            conn_fr.close()

    return {
        "macro": macro,
        "last_review_run": macro.get("last_review_run"),
        "last_update": last_update,
        "fast_refresh": fast_refresh,
        "recommended_tasks": recommended_tasks,
        "attention": attention,
        "needs_review": needs_review,
        "context_items": context_items,
        "quiet_companies": quiet_companies,
        "recent_news_groups": recent_news_groups,
        "weekly": weekly,
        "portfolio": pf["summary"],
        "portfolio_slices": [
            {"name": p["ticker"], "value": round(float(p.get("market_value_eur") or 0), 2), "strategy": p.get("strategy_label") or ""}
            for p in (pf.get("open_positions") or [])
            if float(p.get("market_value_eur") or 0) > 0
        ],
        "portfolio_by_strategy": pf.get("by_strategy") or [],
        "watchlist_count": len(wl["active"]),
        "deep_count": len(deep.get("rows") or []),
        "upcoming_15d": upcoming,
        "home_calendar": home_calendar,
        "upcoming_days": int(_calendar_cfg()["upcoming_home_days"]),
        "queue": pending_llm_queue(),
        "first_steps": _first_steps(last_update, len(deep.get("rows") or []), len(wl["active"]), len(pf.get("trades") or [])),
        "discover": _discover(),
        "deep_progress": _deep_progress(),
    }
