"""Deterministic New Money Assistant & live technical-plan evaluator.

Crosses Macro (`src/macro/`), Portfolio (`src/portfolio/`), Watchlist, DEEP (`data/federales.db`)
and Technical (`src/technical/`) with zero LLM calls and strict non-advice language:
- Never invents an 'optimal cash %'; explicitly reminds the user that holding cash is always valid.
- Orders eligible candidates strictly by expected annual return adjusted to today's price.
- Respects both user-chosen target position weight and advisory concentration/sector/correlation limits.
- Handles edge cases transparently: empty portfolio, single active strategy, all candidates above ceiling,
  and multi-strategy companies (`(CIK, strategy_id)`).
"""
from __future__ import annotations

from datetime import date
import json
import math
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src import i18n
from src.deep import fmt
from src.labels import strategy_label
from src.portfolio.config import load as load_portfolio_cfg
from src.portfolio.market import sector_label
from src.portfolio.metrics import weekly_returns
from src.technical import bridge as tech_bridge
from src.technical import config as tech_cfg
from src.technical import planner as tech_planner
from src.technical import report as tech_report


# ---------------------------------------------------------------------------
# Live technical plan recomputation (shared by 360° View & New Money Assistant)
# ---------------------------------------------------------------------------

def recompute_live_technical_plan(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    as_of: str,
    current_price_usd: Optional[float] = None,
    portfolio_weight: Optional[float] = None,
    target_position_weight: Optional[float] = None,
    macro_contract: Optional[Dict[str, Any]] = None,
    price_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Rebuilds `build_position_plan` in milliseconds from stored `technical_plan.profile_json`
    + fresh DEEP context + live Macro contract + real portfolio weight & user target weight."""
    if not strategy_id or strategy_id in ("UNASSIGNED", "EXTERNAL"):
        return {"available": False, "plan": None, "profile": None, "reason": i18n.choose("Sin estrategia DEEP asignada", "No DEEP strategy assigned")}
    from src.state import fast_entry_veto

    veto = fast_entry_veto(conn, cik, strategy_id, as_of)
    if veto:
        return {"available": False, "plan": None, "profile": None, "reason": i18n.choose(f"Veto de entrada FAST: {veto}", f"FAST entry veto: {veto}")}

    from src.deep.current import current_analysis
    arow = current_analysis(conn, cik, strategy_id, cutoff=as_of, exclude_controls=True)
    if arow is None:
        return {"available": False, "plan": None, "profile": None, "reason": i18n.choose("Sin análisis DEEP finalizado", "No completed DEEP analysis")}
    tp = conn.execute(
        "SELECT * FROM technical_plan WHERE cik=? AND strategy_id=? AND analysis_id=? AND cutoff<=? "
        "ORDER BY cutoff DESC, id DESC LIMIT 1",
        (cik, strategy_id, arow["id"], as_of),
    ).fetchone()
    if tp is None or not tp["profile_json"]:
        return {"available": False, "plan": None, "profile": None, "reason": i18n.choose(
            "Falta un plan para el DEEP vigente", "No technical plan for the current DEEP analysis")}

    tcfg = tech_cfg.load()
    profile = json.loads(tp["profile_json"])
    if not profile.get("current_price"):
        return {"available": False, "plan": None, "profile": None, "reason": i18n.choose(
            "Falta el perfil técnico", "Missing technical profile")}
    if current_price_usd is not None and current_price_usd > 0:
        if not price_date or (profile.get("market_data_as_of") or "") <= price_date <= as_of:
            profile["current_price"]["close"] = float(current_price_usd)
            profile["current_price"]["as_of"] = price_date or as_of

    try:
        deep_ctx = tech_bridge.load_deep_context(conn, int(arow["id"]), as_of, cfg=tcfg)
    except ValueError as exc:
        return {"available": False, "plan": None, "profile": None, "reason": str(exc)}
    from src.portfolio.store import splits_for_cik
    from src.portfolio.market import split_factor_between

    if split_factor_between(splits_for_cik(conn, cik), tp["cutoff"], as_of) != 1:
        return {"available": False, "plan": None, "profile": None, "reason": i18n.choose(
            "Recalcula Técnico tras el desdoblamiento.", "Refresh Technical after the split.")}
    mc = macro_contract if macro_contract is not None else tech_bridge.load_macro_contract(as_of, online=False, conn=conn)

    plan = tech_planner.build_position_plan(
        deep_ctx=deep_ctx,
        profile=profile,
        macro_contract=mc,
        current_position_pct=0.0,
        cfg=tcfg,
        portfolio_weight=portfolio_weight,
        target_position_weight=target_position_weight,
    )
    explain = None
    if tp["explain_json"] and tp["plan_json"] and plan == json.loads(tp["plan_json"]):
        explain = json.loads(tp["explain_json"])
    return {
        "available": True,
        "plan": plan,
        "profile": profile,
        "explain": explain,
        "plan_cutoff": tp["cutoff"],
        "analysis_id": int(arow["id"]),
        "analysis_mode": deep_ctx.get("analysis_mode", "llm"),
        "plan_status_es": tech_report.status_label(plan["plan_status"]),
    }


# ---------------------------------------------------------------------------
# Correlation vs current open positions
# ---------------------------------------------------------------------------

def _correlated_open_positions(
    candidate_ticker: str,
    open_tickers: List[str],
    market_data: Dict[str, pd.DataFrame],
    as_of: str,
    weeks: int,
    min_obs: int,
    amber_thr: float,
    red_thr: float,
) -> List[Dict[str, Any]]:
    tk_u = candidate_ticker.upper()
    s_cand = weekly_returns(market_data.get(tk_u), as_of, weeks=weeks)
    if len(s_cand) < min_obs:
        return []
    hits: List[Dict[str, Any]] = []
    for ot in sorted({t.upper() for t in open_tickers if t and t.upper() != tk_u}):
        s_o = weekly_returns(market_data.get(ot), as_of, weeks=weeks)
        aligned = pd.concat([s_cand, s_o], axis=1, join="inner").dropna()
        if len(aligned) < min_obs:
            continue
        val = float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1]))
        if math.isfinite(val) and val >= amber_thr:
            hits.append({
                "ticker": ot,
                "correlation": round(val, 2),
                "level": "red" if val >= red_thr else "amber",
                "observations": int(len(aligned)),
            })
    hits.sort(key=lambda x: (-x["correlation"], x["ticker"]))
    return hits


def _capital_after(shares_eur: float, cash_eur: float, amount_eur: float) -> float:
    """Total capital after investing `amount_eur`: it comes out of the declared cash; only what
    exceeds the cash is new money that makes the capital grow."""
    return shares_eur + max(cash_eur, amount_eur)


def _max_amount_for_target_weight(current_val_eur: float, shares_eur: float, cash_eur: float,
                                  target_weight: float) -> Optional[float]:
    """Max additional EUR `x` such that `(current_val + x) / capital_after(x) <= target_weight`."""
    if shares_eur + cash_eur <= 1e-6 or not (0.0 < target_weight < 1.0):
        return None
    x = target_weight * (shares_eur + cash_eur) - current_val_eur      # paid from the cash
    if x > cash_eur:                                                    # part of it is new money
        x = (target_weight * shares_eur - current_val_eur) / (1.0 - target_weight)
    return math.floor(max(0.0, x) * 100 + 1e-9) / 100


# ---------------------------------------------------------------------------
# Main New Money Assistant evaluator
# ---------------------------------------------------------------------------

def evaluate_new_money(
    conn: sqlite3.Connection,
    amount: float,
    currency: str,
    portfolio_view: Dict[str, Any],
    watchlist_view: Dict[str, Any],
    market_data: Dict[str, pd.DataFrame],
    macro_snap: Optional[Dict[str, Any]] = None,
    as_of: Optional[str] = None,
    strategy_filter: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluates how a new capital contribution fits across Portfolio add-ons and Watchlist entries."""
    c = cfg or load_portfolio_cfg()
    rcfg = c["risk"]
    nmcfg = c.get("new_money") or {}
    tcfg = tech_cfg.load()
    cut = (as_of or date.today().isoformat())[:10]

    ccy = str(currency or "EUR").strip().upper()
    if ccy not in ("EUR", "USD"):
        ccy = "EUR"
    amt = float(amount) if (amount is not None and math.isfinite(float(amount)) and float(amount) > 0) else 0.0
    fx = float(portfolio_view.get("fx_eurusd") or 0.0)
    if fx <= 0:
        raise ValueError(i18n.choose(
            "Falta el tipo de cambio EUR/USD: pulsa «Actualizar» para descargarlo antes de repartir dinero nuevo.",
            "Missing EUR/USD exchange rate: click «Update» to download it before allocating new money.",
        ))
    amount_eur = round(amt if ccy == "EUR" else amt / fx, 2)
    amount_usd = round(amt * fx if ccy == "EUR" else amt, 2)

    # 1. Macro context block (honest, never prescribes an optimal cash %)
    from src.state import freshness_config
    freshness = freshness_config()
    m = macro_snap or {}
    if m.get("cutoff"):
        age = (date.fromisoformat(cut) - date.fromisoformat(m["cutoff"])).days
        if not 0 <= age <= freshness["macro_max_days"]:
            m = {}
    if not m.get("technical_contract"):
        m = {**m, "technical_contract": tech_bridge.load_macro_contract(cut, online=False, conn=conn)}
    tac = m.get("tactical") or {}
    cred = m.get("credit") or {}
    rates = m.get("rates") or {}
    alloc_m = m.get("allocation") or {}
    macro_contract = m.get("technical_contract") or {
        "vix": (tac.get("vix") or {}).get("value"),
        "vix_state": tac.get("vix_state", "normal"),
        "vix_backwardation": bool(tac.get("vix_backwardation")),
        "spy_above_sma200": tac.get("spy_above_sma200"),
        "spy_drawdown_52w": tac.get("spy_drawdown_52w"),
        "credit_state": cred.get("state", "normal"),
        "hy_sharp_widening": bool(cred.get("sharp_widening")),
        "alert_level": int(tac.get("alert_level") or 0),
        "alert_label": tac.get("alert_label"),
        "stressed_tranches": False,
    }
    alert_level = int(macro_contract.get("alert_level") or 0)
    alert_label = macro_contract.get("alert_label")
    vix_state = str(macro_contract.get("vix_state") or "normal")
    spy_state = str(tac.get("spy_state") or "normal")
    from src import user_settings
    is_macro_stressed = (bool(macro_contract.get("stressed_tranches"))
                         and user_settings.value("macro_auto_prudent_tranches") == "on")
    is_macro_complacent = bool(vix_state == "complacencia" and spy_state == "alcista")

    default_tranches = list(tcfg["planning"]["default_tranches_pct"])
    stressed_tranches = list(tcfg["planning"]["stressed_tranches_pct"])
    active_tranche_scheme = stressed_tranches if is_macro_stressed else default_tranches
    scheme_txt = " / ".join(fmt.num(w * 100, 1).removesuffix(",0").removesuffix(".0") for w in active_tranche_scheme) + i18n.choose(" %", "%")

    macro_warnings: List[str] = []
    if is_macro_stressed:
        macro_warnings.append(i18n.choose(
            f"Aviso Macro «{alert_label}»: posible volatilidad o caídas adicionales. Las entradas usan los tramos "
            f"prudentes ({scheme_txt}) para reservar liquidez ante soportes más profundos.",
            f"Macro alert «{alert_label}»: heightened volatility or further drawdowns possible. Entries use prudent "
            f"tranches ({scheme_txt}) to keep cash ready for deeper support levels.",
        ))
    elif alert_level:
        macro_warnings.append(i18n.choose(
            f"Aviso Macro «{alert_label}»: conviene revisar la Watchlist; los tramos de entrada siguen siendo los habituales.",
            f"Macro alert «{alert_label}»: good time to review the Watchlist; standard entry tranches remain active.",
        ))
    elif is_macro_complacent:
        macro_warnings.append(i18n.choose(
            "Mercado en complacencia (VIX bajo y S&P 500 alcista): mayor riesgo de pagar múltiplos exigentes; "
            "conviene respetar estrictamente el margen de seguridad y evitar perseguir precios extendidos.",
            "Complacent market (low VIX and rising S&P 500): higher risk of paying rich multiples; "
            "stick strictly to your margin of safety and avoid chasing extended prices.",
        ))
    if rates.get("level") == "altos":
        macro_warnings.append(i18n.choose(
            "Tipos reales altos: exigen mayor disciplina de valoración y favorecen negocios con caja presente y poca deuda.",
            "High real yields: demand stricter valuation discipline and favor cash-generative businesses with low debt.",
        ))

    macro_block = {
        "available": bool(m),
        "cutoff": m.get("cutoff"),
        "vix": (tac.get("vix") or {}).get("value"),
        "vix_state": vix_state,
        "spy_state": spy_state,
        "spy_drawdown_52w": tac.get("spy_drawdown_52w"),
        "credit_state": cred.get("state", "sin_dato"),
        "hy_oas": (cred.get("hy_oas") or {}).get("value"),
        "us10y": (rates.get("us10y") or {}).get("value"),
        "us10y_real": (rates.get("us10y_real") or {}).get("value"),
        "alert_level": alert_level,
        "alert_label": alert_label,
        "is_stressed": is_macro_stressed,
        "is_complacent": is_macro_complacent,
        "tranche_scheme_pct": active_tranche_scheme,
        "tranche_scheme_label": scheme_txt + (i18n.choose(" (prudente)", " (prudent)") if is_macro_stressed else i18n.choose(" (habitual)", " (standard)")),
        "tactical_note": tac.get("note") or i18n.choose(
            "Sin corte Macro cargado; ejecuta «Actualizar» para refrescar el clima de mercado.",
            "No Macro snapshot loaded yet; click «Update» to refresh market climate.",
        ),
        "warnings": macro_warnings,
        "reasons": list(alloc_m.get("reasons") or []),
        "cash_honesty_note": i18n.choose(
            "Esta herramienta no calcula un «porcentaje óptimo de liquidez». "
            "Mantener liquidez siempre es una opción válida cuando ninguna empresa cumple tus criterios de tesis y margen de seguridad.",
            "This tool does not compute an «optimal cash percentage». "
            "Holding cash is always a valid choice when no company meets your thesis and margin-of-safety criteria.",
        ),
    }

    # 2. Current Portfolio state & strategy bands comparison
    pf_summary = portfolio_view.get("summary") or {}
    cur_total_eur = float(pf_summary.get("total_value_eur") or 0.0)      # shares only
    cash_eur = float(pf_summary.get("cash_eur") or 0.0)
    is_empty_portfolio = cur_total_eur + cash_eur <= 1e-6
    new_total_eur = _capital_after(cur_total_eur, cash_eur, amount_eur)

    open_positions = list(portfolio_view.get("open_positions") or [])
    wl_active = list(watchlist_view.get("active") or [])
    open_by_cik = {p["cik"]: p for p in open_positions}
    open_tickers = [p["ticker"] for p in open_positions]
    sector_val_eur: Dict[str, float] = {}
    for p in open_positions:
        s12 = p.get("industry_ff12") or "Other"
        sector_val_eur[s12] = sector_val_eur.get(s12, 0.0) + float(p.get("market_value_eur") or 0.0)

    # Identify which strategies have any active candidate in Portfolio or Watchlist (with DEEP)
    strats_with_deep = set()
    for p in open_positions:
        if p.get("has_deep") and p.get("strategy_id") and p["strategy_id"] not in ("UNASSIGNED", "EXTERNAL"):
            strats_with_deep.add(p["strategy_id"])
    for w in wl_active:
        if w.get("has_deep") and w.get("strategy_id") and w["strategy_id"] not in ("UNASSIGNED", "EXTERNAL"):
            strats_with_deep.add(w["strategy_id"])

    suggested_weights = dict(alloc_m.get("suggested_weights") or {})
    by_strat_map = {r["strategy_id"]: r for r in (portfolio_view.get("by_strategy") or [])}
    band_dev = float(rcfg["strategy_macro_band_deviation"])
    all_strat_ids = list(dict.fromkeys(list(suggested_weights.keys()) + list(by_strat_map.keys()) + sorted(strats_with_deep)))

    strategy_bands: List[Dict[str, Any]] = []
    macro_fit_by_strat: Dict[str, Dict[str, Any]] = {}
    for sid in all_strat_ids:
        cur = by_strat_map.get(sid) or {"value_eur": 0.0, "weight": 0.0, "count": 0}
        target = suggested_weights.get(sid)
        cur_w = float(cur.get("weight") or 0.0)
        diff = round(cur_w - target, 4) if target is not None else None
        has_cands = sid in strats_with_deep

        if not has_cands and sid not in ("UNASSIGNED", "EXTERNAL"):
            fit_code, fit_label, fit_color = "no_candidates", i18n.choose("Sin candidatas DEEP activas", "No active DEEP candidates"), "none"
        elif is_empty_portfolio or target is None:
            fit_code, fit_label, fit_color = "neutral", i18n.choose("Cartera en construcción", "Portfolio under construction"), "none"
        elif len(strats_with_deep) <= 1:
            fit_code, fit_label, fit_color = "single_strategy", i18n.choose("Única estrategia con candidatas activas", "Only strategy with active candidates"), "blue"
        elif diff is not None and diff <= -band_dev:
            fit_code, fit_label, fit_color = "underweight", i18n.choose(f"Bajo banda Macro ({fmt.num(diff * 100, 0, True)} pts)", f"Below Macro band ({fmt.num(diff * 100, 0, True)} pts)"), "green"
        elif diff is not None and diff >= band_dev:
            fit_code, fit_label, fit_color = "overweight", i18n.choose(f"Sobre banda Macro ({fmt.num(diff * 100, 0, True)} pts)", f"Above Macro band ({fmt.num(diff * 100, 0, True)} pts)"), "amber"
        else:
            fit_code, fit_label, fit_color = "in_band", i18n.choose("En banda Macro", "Within Macro band"), "none"

        row_b = {
            "strategy_id": sid,
            "label": strategy_label(sid, conn=conn),
            "current_value_eur": round(float(cur.get("value_eur") or 0.0), 2),
            "current_weight": round(cur_w, 4),
            "macro_target": round(float(target), 4) if target is not None else None,
            "diff": diff,
            "positions_count": int(cur.get("count") or 0),
            "has_candidates": has_cands,
            "fit_code": fit_code,
            "fit_label": fit_label,
            "fit_color": fit_color,
        }
        strategy_bands.append(row_b)
        macro_fit_by_strat[sid] = row_b

    # 3. Evaluate every candidate from Portfolio (add-on) and Watchlist (new entry)
    w_amber = float(rcfg["position_weight_amber"])
    w_red = float(rcfg["position_weight_red"])
    sec_alert = float(rcfg["sector_weight_alert"])
    default_tw = float(nmcfg["default_target_position_weight"])
    max_alert_ok = int(nmcfg["max_thesis_alert_level"])
    near_full = float(nmcfg["near_full_position_pct"])

    eligible: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []

    from src.deep.current import has_pending_llm_trigger, pending_llm_triggers_map
    from src.portfolio.store import splits_for_ciks

    cand_recs = [p for p in open_positions if p.get("strategy_id") not in ("EXTERNAL", "UNASSIGNED", "")] + list(wl_active)
    cand_aids = [int(r["analysis_id"]) for r in cand_recs if r.get("analysis_id")]
    cand_ciks = [r["cik"] for r in cand_recs if r.get("cik")]
    alloc_bundles = tech_bridge.preload_deep_bundles(conn, cand_aids, cut)
    alloc_splits = splits_for_ciks(conn, cand_ciks)
    alloc_llm_triggers = pending_llm_triggers_map(conn)

    # Track Watchlist multi-strategy tickers (not in Portfolio) to add a transparent reminder
    wl_strats_by_cik: Dict[str, List[str]] = {}
    for w in wl_active:
        if w["cik"] not in open_by_cik and w.get("has_deep"):
            wl_strats_by_cik.setdefault(w["cik"], []).append(w["strategy_id"])

    def _eval_candidate(rec: Dict[str, Any], source: str) -> None:
        cik = rec["cik"]
        tk = rec["ticker"].upper()
        sid = rec.get("strategy_id") or "EXTERNAL"
        if strategy_filter and sid != strategy_filter:
            return

        strat_lbl = strategy_label(sid, conn=conn)
        px = rec.get("price_usd")
        exp_ret = rec.get("expected_return")
        has_deep = bool(rec.get("has_deep"))
        max_p = rec.get("max_acceptable_price")
        eff_ceil = max_p
        if source == "watchlist" and rec.get("target_price") is not None and max_p is not None:
            eff_ceil = min(float(rec["target_price"]), float(max_p))
        elif source == "watchlist" and rec.get("effective_ceiling") is not None:
            eff_ceil = float(rec["effective_ceiling"])

        cur_val_eur = float(rec.get("market_value_eur") or 0.0) if source == "portfolio" else 0.0
        cur_w = float(rec.get("weight") or 0.0) if source == "portfolio" else 0.0
        target_w = float(rec.get("effective_target_weight") or default_tw)
        is_custom_tw = bool(rec.get("is_custom_target_weight"))
        cur_fill = round(cur_w / target_w, 4) if (source == "portfolio" and target_w > 0) else 0.0

        def _reject(reason: str, tech_status: Optional[str] = None) -> None:
            excluded.append({
                "source": source,
                "source_label": "Portfolio" if source == "portfolio" else "Watchlist",
                "cik": cik,
                "ticker": tk,
                "name": rec.get("name", tk),
                "strategy_id": sid,
                "strategy_label": strat_lbl,
                "price_usd": px,
                "max_acceptable_price": eff_ceil,
                "expected_return": exp_ret,
                "thesis_state": rec.get("thesis_state"),
                "alert_level": rec.get("alert_level"),
                "tech_status": tech_status or rec.get("tech_status"),
                "reason": reason,
            })

        # Single-strategy-per-position guard when a Watchlist company is already open under another strategy
        if source == "watchlist" and cik in open_by_cik:
            open_sid = open_by_cik[cik]["strategy_id"]
            if open_sid == sid:
                return  # Already evaluated as a Portfolio add-on
            _reject(i18n.choose(
                f"Ya está abierta en Portfolio bajo {strategy_label(open_sid, conn=conn)} "
                "(una única estrategia asignada por posición para evitar doble conteo).",
                f"Already open in Portfolio under {strategy_label(open_sid, conn=conn)} "
                "(one assigned strategy per position to avoid double counting).",
            ))
            return

        from src.state import fast_entry_veto

        veto = fast_entry_veto(conn, cik, sid, cut)
        if veto:
            _reject(i18n.choose(f"Veto de entrada FAST: {veto}.", f"FAST entry veto: {veto}."))
            return

        if rec.get("entry_blocked"):
            # Same permission as the sheet, Technical and Watchlist: name its cause instead of a generic one.
            _reject(i18n.choose(f"Sin permiso de nueva entrada ni ampliación: {rec.get('entry_block_cause') or 'ficha DEEP bloqueada'}",
                                f"No permission for new entries or add-ons: {rec.get('entry_block_cause') or 'DEEP sheet blocked'}"))
            return

        if not has_deep and rec.get("basic"):
            _reject(i18n.choose(
                "Solo tiene la ficha básica de DEEP sin LLM: sin escenarios no hay techo de precio ni rentabilidad esperada.",
                "Only has the basic no-LLM DEEP sheet: without scenarios there is no price ceiling or expected return.",
            ))
            return
        if not has_deep or max_p is None:
            _reject(i18n.choose("Sin tesis DEEP finalizada para esta estrategia.", "No completed DEEP thesis for this strategy."))
            return
        if exp_ret is None:
            _reject(i18n.choose(
                "Rentabilidad implícita no calculable con el precio actual (fuera de rango, por encima del 100 % "
                "anual o por debajo del crecimiento terminal): suele indicar un dato anómalo de precio o de acciones, "
                "como un split sin aplicar. Revisa los datos antes de decidir.",
                "Implied return cannot be computed at the current price (out of range, above 100%/yr or below terminal growth): "
                "usually indicates an anomalous price or share count (such as an unapplied split). Review the data first.",
            ))
            return

        # A position without cached closes is valued at its last trade price: never a price for new money.
        if px is None or px <= 0 or not rec.get("price_date"):
            _reject(i18n.choose("Sin precio de mercado reciente en caché (pulsa Actualizar).", "No recent cached market price (click Update)."))
            return

        if not 0 <= (
            date.fromisoformat(cut) - date.fromisoformat(rec["price_date"])
        ).days <= freshness["technical_max_days"]:
            _reject(i18n.choose("Precio caducado. Actualiza los datos.", "Stale price. Refresh market data."))
            return

        # Check fresh DEEP context (including pending monitoring triggers & alert cause)
        aid = rec.get("analysis_id")
        deep_ctx = (
            tech_bridge.load_deep_context(
                conn,
                int(aid),
                cut,
                splits=alloc_splits.get(cik, []),
                include_events=False,
                needs_llm_override=has_pending_llm_trigger(alloc_llm_triggers, cik, sid),
                _bundle=alloc_bundles.get(int(aid)),
            )
            if aid else None
        )
        from src.contracts import normalize_alert_cause, normalize_thesis_state

        rev = (deep_ctx or {}).get("review") or {}
        thesis_state = normalize_thesis_state(rev.get("thesis_state") or rec.get("thesis_state"), default="intact") or "intact"
        alert_level = int(rev.get("alert_level") if rev.get("alert_level") is not None else (rec.get("alert_level") or 0))
        alert_cause = normalize_alert_cause(rev.get("alert_cause"), default=str(rev.get("alert_cause") or "").lower()) or ""
        pending_rev = bool(rev.get("pending_deep_review"))
        pending_trigs = list(rev.get("pending_review_triggers") or [])

        if pending_rev:
            t_txt = "; ".join(pending_trigs[:2]) if pending_trigs else i18n.choose("disparador activo", "active trigger")
            _reject(i18n.choose(f"A la espera de revisión DEEP ({t_txt}).", f"Pending DEEP review ({t_txt})."))
            return

        gate = tech_planner.evaluate_thesis_entry_gate(
            thesis_state=thesis_state,
            alert_level=alert_level,
            alert_cause=alert_cause,
            pending_review=pending_rev,
            cfg=tcfg,
        )
        if gate["thesis_alert_blocked"]:
            from src.labels import thesis_state_word
            _reject(i18n.choose(
                f"Tesis en estado «{thesis_state_word(thesis_state)}» (alerta nivel {alert_level}): no cumple criterios de entrada/ampliación.",
                f"Thesis state «{thesis_state_word(thesis_state)}» (alert level {alert_level}): does not meet entry/add-on criteria.",
            ))
            return

        if eff_ceil is not None and px > eff_ceil:
            dist = (px / eff_ceil - 1.0) * 100.0
            _reject(i18n.choose(
                f"Precio actual ({fmt.price(px)}) por encima del techo ({fmt.price(eff_ceil)}, {fmt.num(dist, 1, True)} %).",
                f"Current price ({fmt.price(px)}) above ceiling ({fmt.price(eff_ceil)}, {fmt.num(dist, 1, True)}%).",
            ))
            return

        if source == "portfolio" and not is_empty_portfolio and cur_fill >= near_full:
            _reject(i18n.choose(
                f"Posición ya al {fmt.pct(cur_fill, 0)} de tu peso objetivo ({fmt.pct(target_w)} del capital; peso actual {fmt.pct(cur_w)}).",
                f"Position already at {fmt.pct(cur_fill, 0)} of target weight ({fmt.pct(target_w)} of capital; current weight {fmt.pct(cur_w)}).",
            ))
            return

        # Recompute live technical plan using real portfolio weight & user target position weight
        live_tech = recompute_live_technical_plan(
            conn=conn,
            cik=cik,
            strategy_id=sid,
            as_of=cut,
            current_price_usd=px,
            price_date=rec.get("price_date"),
            portfolio_weight=cur_w if source == "portfolio" else 0.0,
            target_position_weight=target_w,
            macro_contract=macro_contract,
        )
        t_plan = live_tech.get("plan")
        t_status = t_plan["plan_status"] if t_plan else None
        t_status_es = live_tech.get("plan_status_es") if live_tech["available"] else i18n.choose("Sin plan técnico calculado", "No technical plan calculated")

        if t_plan is not None:
            if t_status in ("REQUIRE_FUNDAMENTAL_REVIEW", "NO_VALID_ENTRY", "MONITOR_ONLY"):
                why = "; ".join(t_plan.get("required_reviews") or t_plan.get("material_warnings") or [t_status_es])
                _reject(i18n.choose(f"Plan técnico ({t_status_es}): {why}", f"Technical plan ({t_status_es}): {why}"), tech_status=t_status)
                return
            if source == "portfolio" and t_status == "ENTER_PARTIAL" and not t_plan.get("allow_average_down") and not t_plan.get("allow_pyramiding"):
                _reject(i18n.choose(
                    "El plan técnico no habilita promediación ni piramidación en el estado actual.",
                    "The technical plan does not allow averaging down or pyramiding in the current state.",
                ), tech_status=t_status)
                return

        # Projected weights, limits and risk warnings
        proj_w = round((cur_val_eur + amount_eur) / new_total_eur, 4) if new_total_eur > 0 else 0.0
        proj_fill = round(proj_w / target_w, 4) if target_w > 0 else 0.0
        max_fit_target_eur = _max_amount_for_target_weight(cur_val_eur, cur_total_eur, cash_eur, target_w) if not is_empty_portfolio else None
        max_fit_red_eur = _max_amount_for_target_weight(cur_val_eur, cur_total_eur, cash_eur, w_red) if not is_empty_portfolio else None

        s12 = rec.get("industry_ff12") or "Other"
        cur_sec_eur = sector_val_eur.get(s12, 0.0)
        proj_sec_w = round((cur_sec_eur + amount_eur) / new_total_eur, 4) if new_total_eur > 0 else 0.0

        corr_hits = _correlated_open_positions(
            candidate_ticker=tk,
            open_tickers=open_tickers,
            market_data=market_data,
            as_of=cut,
            weeks=int(rcfg["beta_weeks"]),
            min_obs=int(rcfg["correlation_min_observations"]),
            amber_thr=float(rcfg["correlation_amber"]),
            red_thr=float(rcfg["correlation_red"]),
        )

        risk_warnings: List[Dict[str, str]] = []
        if rec.get("low_reliability") or rec.get("analysis_mode") == "mechanical":
            risk_warnings.append({
                "level": "amber",
                "text": i18n.choose(
                    "Escenarios mecánicos por tasas base (fiabilidad baja): sin lectura de documentos ni tesis LLM.",
                    "Mechanical base-rate scenarios (low reliability): no SEC document reading or LLM thesis.",
                ),
            })
        if alert_level == 1:
            risk_warnings.append({
                "level": "amber",
                "text": i18n.choose(
                    "Alerta de nivel 1. Se aplica el reparto prudente por tramos.",
                    "Level 1 alert. The prudent tranche split applies.",
                ),
            })
        if is_empty_portfolio:
            risk_warnings.append({
                "level": "info",
                "text": i18n.choose(
                    "Cartera inicial en construcción: la primera operación será el 100 % hasta incorporar más empresas.",
                    "Initial portfolio under construction: the first position will be 100% until more companies are added.",
                ),
            })
        else:
            if proj_w > target_w + 1e-4:
                fit_txt = (
                    i18n.choose(
                        f" (encajan hasta {fmt.num(max_fit_target_eur, 0)} € para quedarte en tu objetivo)",
                        f" (up to {i18n.fmt_money_eur(max_fit_target_eur, 0)} fits to stay at your target)",
                    )
                    if max_fit_target_eur is not None else ""
                )
                risk_warnings.append({
                    "level": "amber",
                    "text": i18n.choose(
                        f"Asignar el importe completo llevaría {tk} al {fmt.pct(proj_w)} de tu capital, por encima de tu peso objetivo ({fmt.pct(target_w)}){fit_txt}.",
                        f"Allocating the full amount would take {tk} to {fmt.pct(proj_w)} of your capital, above your target weight ({fmt.pct(target_w)}){fit_txt}.",
                    ),
                })
            if proj_w >= w_red:
                risk_warnings.append({
                    "level": "red",
                    "text": i18n.choose(
                        f"Referencia de diversificación: superaría el umbral orientativo rojo del {fmt.pct(w_red, 0)} por empresa ({fmt.pct(proj_w)}).",
                        f"Diversification guide: would exceed the red {fmt.pct(w_red, 0)} single-company threshold ({fmt.pct(proj_w)}).",
                    ),
                })
            elif proj_w >= w_amber and proj_w <= target_w + 1e-4:
                risk_warnings.append({
                    "level": "amber",
                    "text": i18n.choose(
                        f"Referencia de diversificación: supera el umbral orientativo ámbar del {fmt.pct(w_amber, 0)} ({fmt.pct(proj_w)}).",
                        f"Diversification guide: exceeds the amber {fmt.pct(w_amber, 0)} threshold ({fmt.pct(proj_w)}).",
                    ),
                })
            if proj_sec_w >= sec_alert:
                risk_warnings.append({
                    "level": "amber",
                    "text": i18n.choose(
                        f"Concentración sectorial: el sector {sector_label(s12)} pasaría al {fmt.pct(proj_sec_w)} de tu capital (umbral orientativo {fmt.pct(sec_alert, 0)}).",
                        f"Sector concentration: {sector_label(s12)} would reach {fmt.pct(proj_sec_w)} of your capital (guide threshold {fmt.pct(sec_alert, 0)}).",
                    ),
                })
        if corr_hits:
            pairs_txt = ", ".join(f"{h['ticker']} ({fmt.num(h['correlation'], 2)})" for h in corr_hits[:3])
            worst = "red" if any(h["level"] == "red" for h in corr_hits) else "amber"
            risk_warnings.append({
                "level": worst,
                "text": i18n.choose(
                    f"Alta correlación semanal con posiciones ya en cartera: {pairs_txt}.",
                    f"High weekly correlation with existing portfolio positions: {pairs_txt}.",
                ),
            })

        other_wl_strats = [s for s in (wl_strats_by_cik.get(cik) or []) if s != sid]
        if other_wl_strats:
            names = ", ".join(strategy_label(s, conn=conn) for s in other_wl_strats)
            risk_warnings.append({
                "level": "info",
                "text": i18n.choose(
                    f"También vigilada en {names}: al abrir posición en cartera se asigna una única estrategia.",
                    f"Also tracked in {names}: when opening a portfolio position, only one strategy is assigned.",
                ),
            })

        # Indicative tranche sizing for the entered amount (capped to remaining room if non-empty portfolio)
        if not is_empty_portfolio and max_fit_target_eur is not None:
            suggested_cap_eur = min(amount_eur, max_fit_target_eur)
        else:
            suggested_cap_eur = amount_eur
        suggested_cap_usd = round(suggested_cap_eur * fx, 2)

        is_caution_stock = bool(is_macro_stressed or alert_level == 1 or (t_plan and t_plan.get("stressed_regime")))
        raw_split = stressed_tranches if is_caution_stock else default_tranches

        if t_plan is not None:
            readiness = "ready" if t_status in ("ENTER_INITIAL", "ENTER_PARTIAL") else "wait_technical"
            if readiness == "ready":
                # First tranche fraction relative to remaining capacity
                rem = float(t_plan.get("remaining_capacity_pct") or 1.0)
                t0_alloc = next((float(t["allocation_pct_of_target"]) for t in t_plan["tranches"]
                                 if t["status"] == "AVAILABLE" and t["allocation_pct_of_target"] > 0), 0.0)
                first_frac = min(1.0, (t0_alloc / rem)) if rem > 1e-6 else raw_split[0]
                immediate_eur = round(suggested_cap_eur * first_frac, 2)
                reserve_eur = round(max(0.0, suggested_cap_eur - immediate_eur), 2)
                readiness_label = i18n.choose("Tramo disponible hoy", "Tranche available today")
                readiness_color = "green"
            else:
                immediate_eur = 0.0
                reserve_eur = round(suggested_cap_eur, 2)
                readiness_label = t_status_es
                readiness_color = "amber"
            supports = [
                z for z in ((live_tech.get("profile") or {}).get("nearest_support_zones") or [])
                if float(z["upper_bound"]) <= float(eff_ceil)
            ][:2]
        else:
            readiness = "no_technical"
            readiness_label = live_tech["reason"]
            readiness_color = "none"
            immediate_eur = 0.0
            reserve_eur = round(max(0.0, suggested_cap_eur - immediate_eur), 2)
            supports = []

        est_shares_immediate = math.floor(immediate_eur * fx / px * 100) / 100 if (immediate_eur > 0 and px > 0) else 0.0
        est_shares_total = math.floor(suggested_cap_usd / px * 100) / 100 if (suggested_cap_usd > 0 and px > 0) else 0.0

        eligible.append({
            "source": source,
            "source_label": i18n.choose("Ampliar en Portfolio", "Add to Portfolio") if source == "portfolio" else i18n.choose("Nueva entrada (Watchlist)", "New entry (Watchlist)"),
            "cik": cik,
            "ticker": tk,
            "name": rec.get("name", tk),
            "industry_ff12": s12,
            "strategy_id": sid,
            "strategy_label": strat_lbl,
            "macro_fit": macro_fit_by_strat.get(sid) or {"fit_code": "neutral", "fit_label": "—", "fit_color": "none"},
            "analysis_id": aid,
            "analysis_mode": rec.get("analysis_mode") or "llm",
            "low_reliability": bool(rec.get("low_reliability")),
            "price_usd": round(float(px), 2),
            "max_acceptable_price": round(float(eff_ceil), 2) if eff_ceil is not None else None,
            "distance_to_max_pct": round(float(px) / float(eff_ceil) - 1.0, 4) if (eff_ceil and eff_ceil > 0) else None,
            "expected_return": round(float(exp_ret), 6),
            "expected_return_color": rec.get("expected_return_color"),
            "thesis_state": thesis_state,
            "alert_level": alert_level,
            "risk_level": rec.get("risk_level") or "bajo",
            "current_portfolio_weight": round(cur_w, 4),
            "projected_portfolio_weight": proj_w,
            "target_position_weight": round(target_w, 4),
            "is_custom_target_weight": is_custom_tw,
            "current_fill_pct": cur_fill,
            "projected_fill_pct": proj_fill,
            "max_fit_target_eur": max_fit_target_eur,
            "max_fit_red_eur": max_fit_red_eur,
            "projected_sector_weight": proj_sec_w,
            "correlations": corr_hits,
            "risk_warnings": risk_warnings,
            "has_technical": live_tech["available"],
            "tech_status": t_status,
            "tech_status_es": t_status_es,
            "tech_gate": (t_plan or {}).get("gate"),
            "readiness": readiness,
            "readiness_label": readiness_label,
            "readiness_color": readiness_color,
            "tranche_scheme_pct": raw_split,
            "suggested_cap_eur": round(suggested_cap_eur, 2),
            "suggested_cap_usd": suggested_cap_usd,
            "immediate_tranche_eur": immediate_eur,
            "immediate_tranche_usd": round(immediate_eur * fx, 2),
            "reserve_supports_eur": reserve_eur,
            "est_shares_immediate": est_shares_immediate,
            "est_shares_total": est_shares_total,
            "supports": supports,
            "allow_pyramiding": bool(t_plan.get("allow_pyramiding")) if t_plan else False,
            "allow_average_down": bool(t_plan.get("allow_average_down")) if t_plan else False,
        })

    for p in open_positions:
        _eval_candidate(p, "portfolio")
    for w in wl_active:
        _eval_candidate(w, "watchlist")

    # Strict ordering by expected annual return adjusted to today's price (approved by user)
    eligible.sort(key=lambda x: (-x["expected_return"], x["ticker"], x["strategy_id"]))
    excluded.sort(key=lambda x: (-(x["expected_return"] if x["expected_return"] is not None else -999.0), x["ticker"]))

    ready_now = [e for e in eligible if e["readiness"] == "ready"]
    return {
        "as_of": cut,
        "input": {
            "amount": round(amt, 2),
            "currency": ccy,
            "amount_eur": amount_eur,
            "amount_usd": amount_usd,
            "fx_eurusd": round(fx, 4),
            "strategy_filter": strategy_filter or "",
        },
        "portfolio_context": {
            "is_empty": is_empty_portfolio,
            "current_total_eur": round(cur_total_eur, 2),
            "cash_eur": round(cash_eur, 2),
            "current_capital_eur": round(cur_total_eur + cash_eur, 2),
            "projected_total_eur": round(new_total_eur, 2),
            "open_count": len(open_positions),
            "watchlist_count": len(wl_active),
            "single_active_strategy_mode": len(strats_with_deep) <= 1,
            "active_strategies": sorted(strats_with_deep),
        },
        "macro": macro_block,
        "strategy_bands": strategy_bands,
        "eligible": eligible,
        "ready_now_count": len(ready_now),
        "excluded": excluded,
        "no_opportunities_today": len(eligible) == 0,
    }
