"""Deterministic valuation-constrained entry, averaging-down and pyramiding planner.

Hard rules (never overridden by any LLM):
  1. Never open a tranche, average down or pyramid above `maximum_acceptable_price`.
  2. If DEEP `alert_level >= 2` (thesis weakened/broken): block all new entries and prohibit averaging down.
  3. Averaging down requires an intact/reinforced thesis, including mild caution, at valid supports below max price.
  4. Pyramiding is allowed ONLY when ALL 3 hold:
       - fundamental confirmation (`thesis_state == "reforzada"` and `alert_level == 0`),
       - technical confirmation (uptrend/range breakout without extreme overextension),
       - breakout level strictly `<= maximum_acceptable_price`.
  5. A Macro alert from config/macro.json `stressed_tranches_from_level` on (Tensión, Pánico), a
     fundamental caution or high stock volatility switches to the prudent tranches (smaller first one)
     so dry powder is kept for deeper supports.
"""
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, List, Optional, Sequence

from src.deep import fmt as F
from src.technical.config import entry_tranche_expiry_weeks, exit_policy, exit_sma_weeks, exit_split_base, exit_step1_sma_weeks, load


def evaluate_thesis_entry_gate(
    thesis_state: Optional[str],
    alert_level: Optional[int],
    alert_cause: Optional[str] = "",
    pending_review: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Single source of truth for whether thesis status allows entries/averaging down.

    Approved rule (2026-12-07):
      - Pending DEEP review, weakened/broken thesis (`debilitada` / `rota`, even at Level 1),
        or non-price alert >= `block_entry_alert_level_from` (2) -> BLOCKED.
      - Intact/reinforced thesis with Level 1 alert -> CAUTION (prudent tranches allowed).
      - Intact/reinforced thesis with Level 0 (or price-only alert) -> NORMAL (governed by ceiling).
    """
    from src.contracts import normalize_alert_cause, normalize_thesis_state

    c = cfg or load()
    pcfg = c["planning"]
    ts = normalize_thesis_state(thesis_state, default="intact") or "intact"
    lvl = int(alert_level or 0)
    cause = normalize_alert_cause(alert_cause, default=str(alert_cause or "").strip().lower()) or ""
    block_from = int(pcfg["block_entry_alert_level_from"])
    caution_lvl = int(pcfg["caution_alert_level"])

    thesis_alert_blocked = (ts in ("weakened", "broken")) or (lvl >= block_from and cause != "price")
    blocked = bool(pending_review or thesis_alert_blocked)
    caution = bool((lvl == caution_lvl) and not blocked and ts in ("intact", "strengthened"))
    return {
        "thesis_state": ts,
        "alert_level": lvl,
        "alert_cause": cause,
        "thesis_alert_blocked": thesis_alert_blocked,
        "fundamental_blocked": blocked,
        "fundamental_caution": caution,
    }


def adjusted_step1_share(base: float, atr_pct: float, cfg: Optional[Dict[str, Any]] = None) -> float:
    rules = (cfg or load())["rules"]["trend_exit"]
    if atr_pct >= rules["high_vol_atr_pct_exit_shift"]:
        base += rules["high_vol_step1_add"]
    elif 0 < atr_pct <= rules["low_vol_atr_pct_exit_shift"]:
        base += rules["low_vol_step1_add"]
    lo, hi = rules["exit_split_bounds"]
    return round(max(lo, min(hi, base)), 2)


def compute_exit_steps(
    te_raw: Dict[str, Any],
    strategy_id: str,
    atr_pct: float = 0.0,
    cfg: Optional[Dict[str, Any]] = None,
    base_split: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """Builds the 2-step technical overextension exit plan (Step 1 earlier signal, Step 2 definitive trend signal).

    Starts from strategy base split (Small Caps 60/40, Compounders 50/50) and adapts dynamically
    to stock volatility (ATR%) from `config/technical.json -> rules.trend_exit`.
    """
    c = cfg or load()
    te_cfg = c["rules"]["trend_exit"]
    atr_pct = te_raw.get("atr_pct", atr_pct) or 0.0
    base_s1, base_s2 = base_split or exit_split_base(c, strategy_id)
    hi_atr = float(te_cfg["high_vol_atr_pct_exit_shift"])
    lo_atr = float(te_cfg["low_vol_atr_pct_exit_shift"])

    from src import i18n
    ch = i18n.choose
    reason = ch(
        f"reparto base de la estrategia ({F.pct(base_s1, 0)} / {F.pct(base_s2, 0)})",
        f"strategy base split ({F.pct(base_s1, 0)} / {F.pct(base_s2, 0)})",
    )
    if atr_pct >= hi_atr:
        reason = ch(
            f"volatilidad alta (ATR {F.pct(atr_pct)} ≥ {F.pct(hi_atr)}): adelanta peso al 1.er escalón desde el base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
            f"high volatility (ATR {F.pct(atr_pct)} >= {F.pct(hi_atr)}): front-loads Step 1 from base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
        )
    elif 0.0 < atr_pct <= lo_atr:
        reason = ch(
            f"volatilidad baja (ATR {F.pct(atr_pct)} ≤ {F.pct(lo_atr)}): deja correr más hasta el 2.º escalón desde el base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
            f"low volatility (ATR {F.pct(atr_pct)} <= {F.pct(lo_atr)}): lets more run to Step 2 from base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
        )

    s1 = adjusted_step1_share(base_s1, atr_pct, c)
    s2 = round(1.0 - s1, 2)

    s1_trig = bool(te_raw.get("step1_triggered"))
    s2_trig = bool(te_raw.get("step2_triggered") or te_raw.get("status") == "TREND_BROKEN")
    sma_w = te_raw.get("strategy_sma_weeks") or exit_sma_weeks(c, strategy_id)
    first_w = te_raw.get("step1_sma_weeks") or exit_step1_sma_weeks(c, strategy_id)
    missing = ch("Sin confirmación semanal", "No weekly confirmation")
    steps = [
        {
            "step": 1,
            "label": ch("Escalón 1 · Reducción preventiva", "Step 1 · Preventive reduction"),
            "share_pct": s1,
            "trigger_level": te_raw.get("step1_level"),
            "reference": ch(f"SMA {first_w} semanas", f"{first_w}-week SMA"),
            "triggered": s1_trig,
            "status": ch("ACTIVADO", "TRIGGERED") if s1_trig else ch("VIGILAR", "WATCH"),
        },
        {
            "step": 2,
            "label": ch("Escalón 2 · Salida definitiva (fin de tendencia)", "Step 2 · Final exit (trend broken)"),
            "share_pct": s2,
            "trigger_level": te_raw.get("step2_level") or te_raw.get("strategy_sma_level"),
            "reference": ch(f"SMA {sma_w} semanas", f"{sma_w}-week SMA"),
            "triggered": s2_trig,
            "status": ch("ACTIVADO", "TRIGGERED") if s2_trig else ch("VIGILAR", "WATCH"),
        },
    ]
    for step in steps:
        if step["trigger_level"] is None:
            step["status"] = missing
            step["triggered"] = False
    return {"split": [s1, s2], "split_reason": reason, "steps": steps}


def _alignment(price: float, val: Dict[str, Any]) -> Dict[str, Any]:
    att = val["attractive_price_range"]
    max_p = float(val["maximum_acceptable_price"])
    if price > max_p:
        status = "ABOVE_MAX_ACCEPTABLE_PRICE"
    elif price < att["low"]:
        status = "BELOW_ATTRACTIVE_RANGE"
    elif price <= att["high"]:
        status = "IN_ATTRACTIVE_RANGE"
    else:
        status = "ACCEPTABLE_WITH_CAUTION"
    dist_max = round(price / max_p - 1.0, 4) if max_p > 0 else None
    return {
        "status": status,
        "current_price": round(price, 2),
        "attractive_range": att,
        "fair_value_range": val["current_fair_value_range"],
        "maximum_acceptable_price": max_p,
        "distance_to_max_pct": dist_max,
    }


def _gate_summary(plan_status: str, tranches: List[Dict[str, Any]], *, price: float, price_date: str, max_p: float,
                  thesis_state: str, alert_level: int, review_date: Optional[str], pending_review: bool,
                  restriction: Optional[str], events: list, ext_status: str, valid_supports: list,
                  macro_stressed: bool, macro_contract: Dict[str, Any], weekly_close: Optional[float],
                  smas: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """What decides the plan today, with its figure and date, why it pauses, what would unlock it and how far the
    latest close is from the plan's weekly averages. Descriptive only: it never changes the plan."""
    from src import i18n
    from src.labels import thesis_state_word

    ch = i18n.choose
    gap = (price / max_p - 1.0) if max_p else None
    if plan_status == "BLOCKED" or pending_review:
        dominant = ch(f"Tesis «{thesis_state_word(thesis_state)}», alerta {alert_level}",
                      f"Thesis «{thesis_state_word(thesis_state)}», alert {alert_level}")
        value, when = alert_level, review_date
        pause = ch("Revisión DEEP pendiente", "DEEP review pending") if pending_review else ch("Alerta fundamental", "Fundamental alert")
        unlock = ch("Completar «Revisar DEEP» con tesis intacta y alerta 0", "Complete «Review DEEP» with an intact thesis and alert 0")
    elif restriction:
        dominant, value, when = restriction, None, price_date
        pause, unlock = restriction, ch("Resolver la restricción indicada", "Resolve the stated restriction")
    elif plan_status in ("WAIT_FOR_PULLBACK", "NO_VALID_ENTRY") and gap is not None and gap > 0:
        dominant = ch(f"Precio {F.price(price)} sobre el techo {F.price(max_p)}", f"Price {F.price(price)} above the {F.price(max_p)} ceiling")
        value, when = round(gap, 4), price_date
        pause = ch("Precio por encima del techo de valoración", "Price above the valuation ceiling")
        unlock = (ch(f"Cierre en el soporte {valid_supports[0]['lower_bound']:.2f}–{valid_supports[0]['upper_bound']:.2f} $",
                     f"Close at the ${valid_supports[0]['lower_bound']:.2f}–${valid_supports[0]['upper_bound']:.2f} support")
                  if valid_supports else ch(f"Cierre igual o inferior a {F.price(max_p)}", f"Close at or below {F.price(max_p)}"))
    elif plan_status == "PAUSE_FOR_EVENT" and events:
        dominant = ch(f"Evento del {events[0]['date']}", f"Event on {events[0]['date']}")
        value, when = None, events[0]["date"]
        pause = ch("Resultados o evento en las próximas sesiones", "Results or event within the next sessions")
        unlock = ch(f"Sesión siguiente al {events[0]['date']}", f"Session after {events[0]['date']}")
    elif plan_status == "WAIT_FOR_PULLBACK":
        dominant = ch(f"Extensión {ext_status}", f"Extension {ext_status}")
        value, when = ext_status, price_date
        pause = ch("Precio muy extendido", "Price highly extended")
        unlock = (ch(f"Retroceso al soporte {valid_supports[0]['upper_bound']:.2f} $", f"Pullback to the ${valid_supports[0]['upper_bound']:.2f} support")
                  if valid_supports else ch("Enfriamiento o vencimiento del plazo", "Cooling or deadline"))
    else:
        dominant = ch(f"Precio {F.price(price)} dentro del techo {F.price(max_p)}", f"Price {F.price(price)} within the {F.price(max_p)} ceiling")
        value, when, pause = round(gap, 4) if gap is not None else None, price_date, None
        pending = [t for t in tranches if t.get("status") == "PENDING"]
        unlock = (ch(f"{pending[0]['id']}: plazo {pending[0]['expiry_date']} o zona de soporte",
                     f"{pending[0]['id']}: deadline {pending[0]['expiry_date']} or support zone")
                  if pending and pending[0].get("expiry_date") else None)
    if macro_stressed:
        pause = ((pause + " · ") if pause else "") + ch(
            f"Tramos prudentes por aviso Macro «{macro_contract.get('alert_label')}»",
            f"Prudent tranches on Macro alert «{macro_contract.get('alert_label')}»")
    return {
        "dominant": dominant, "value": value, "date": when, "pause_cause": pause, "next_unlock": unlock,
        "close_vs_sma": {k: (round(weekly_close / v - 1.0, 4) if (weekly_close and v) else None) for k, v in smas.items()},
        "weekly_close": weekly_close,
    }


def imminent_events(events: list, sessions: int) -> list:
    """Count trading sessions after the evaluation date through the event date."""
    from src.technical.indicators import is_session

    result = []
    for event in events:
        days = event.get("days_away")
        if days is None or int(days) < 0:
            continue
        end = date.fromisoformat(event["date"])
        if sum(is_session(end - timedelta(days=i)) for i in range(int(days))) <= sessions:
            result.append(event)
    return result


def _split_capacity(capacity: float, weights: list) -> list:
    """Round cumulative allocations so rounding never overfills the remaining capacity."""
    total = sum(weights)
    allocated = cumulative = 0.0
    amounts = []
    for w in weights:
        cumulative += w
        target = round(capacity * cumulative / total, 4) if total else 0.0
        amounts.append(round(target - allocated, 4))
        allocated = target
    return amounts


def build_position_plan(
    deep_ctx: Dict[str, Any],
    profile: Dict[str, Any],
    macro_contract: Dict[str, Any],
    current_position_pct: float = 0.0,
    cfg: Optional[Dict[str, Any]] = None,
    portfolio_weight: Optional[float] = None,
    target_position_weight: Optional[float] = None,
) -> Dict[str, Any]:
    """Builds the complete deterministic entry & position-management plan."""
    c = cfg or load()
    pcfg = c["planning"]

    price = float(profile["current_price"]["close"])
    atr = float((profile.get("volatility") or {}).get("atr14") or max(price * pcfg["fallback_atr_pct"], 0.01))
    atr_pct = float((profile.get("volatility") or {}).get("atr14_pct") or 0.0)
    regime = (profile.get("regime") or {}).get("value", "RANGE")
    ext_status = (profile.get("extension") or {}).get("extension_status", "NORMAL")

    val = deep_ctx["valuation"]
    max_p = float(val["maximum_acceptable_price"])
    align = _alignment(price, val)
    if deep_ctx.get("personal_limit") is not None:
        max_p = min(max_p, float(deep_ctx["personal_limit"]))
    align["effective_ceiling"] = max_p

    from src.contracts import normalize_alert_cause, normalize_thesis_state
    from src.labels import thesis_state_word

    rev = deep_ctx["review"]
    thesis_state = normalize_thesis_state(rev.get("thesis_state"), default="intact") or "intact"
    alert_level = int(rev.get("alert_level") or 0)
    alert_cause = normalize_alert_cause(rev.get("alert_cause"), default=str(rev.get("alert_cause") or "").lower()) or ""
    pending_review = bool(rev.get("pending_deep_review"))
    pending_triggers = list(rev.get("pending_review_triggers") or [])
    events = imminent_events(deep_ctx.get("upcoming_events", []), int(pcfg["event_pause_sessions"]))
    as_of = date.fromisoformat(deep_ctx.get("as_of") or profile["analysis_date"])
    from src.state import freshness_config
    age = (as_of - date.fromisoformat(profile["analysis_date"])).days
    expired = age > freshness_config()["technical_max_days"]
    from src import i18n
    ch = i18n.choose
    restriction = None
    if deep_ctx.get("position_strategy") and deep_ctx["position_strategy"] != deep_ctx["strategy_id"]:
        restriction = ch("Posición abierta con otra estrategia.", "Position open under another strategy.")
    elif (as_of - date.fromisoformat(profile["current_price"].get("as_of") or profile["analysis_date"])).days > freshness_config()["technical_max_days"]:
        restriction = ch("Histórico de precios caducado. Actualiza Técnico.", "Stale price history. Refresh Technical.")
    elif deep_ctx.get("personal_limit") is not None and price > deep_ctx["personal_limit"]:
        restriction = ch("Precio superior al techo personal de Watchlist.", "Price above personal Watchlist ceiling.")
    elif deep_ctx.get("position_strategy") and not current_position_pct and not portfolio_weight:
        restriction = ch("Falta el peso actual de la posición.", "Current position weight unavailable.")

    vix_state = macro_contract.get("vix_state", "normal")
    macro_level = None if macro_contract.get("incomplete") else int(macro_contract.get("alert_level") or 0)
    from src import user_settings
    macro_stressed = bool(macro_contract.get("stressed_tranches")) and user_settings.value("macro_auto_prudent_tranches") == "on"
    hy_wide = bool(macro_contract.get("hy_sharp_widening"))

    raw_pos_pct = float(current_position_pct)
    if (
        portfolio_weight is not None
        and target_position_weight is not None
        and target_position_weight > 0
    ):
        raw_pos_pct = max(raw_pos_pct, float(portfolio_weight) / float(target_position_weight))
    pos_pct = max(0.0, min(1.0, raw_pos_pct))
    rem_cap = float((1 - Decimal(str(pos_pct))).quantize(Decimal("0.0001"), rounding=ROUND_DOWN))

    warnings: List[str] = []
    required_reviews: List[str] = []
    analysis_mode = deep_ctx.get("analysis_mode") or "llm"
    if analysis_mode == "mechanical":
        warnings.append(
            "Base DEEP mecánica por tasas base (fiabilidad baja): sin lectura de documentos ni tesis LLM."
        )

    # 1. Fundamental gate & position-management permissions (single shared contract)
    gate = evaluate_thesis_entry_gate(thesis_state, alert_level, alert_cause, pending_review, cfg=c)
    thesis_alert_blocked = gate["thesis_alert_blocked"]
    fundamental_blocked = gate["fundamental_blocked"]
    fundamental_caution = gate["fundamental_caution"]

    # Filter support zones strictly under maximum_acceptable_price first so permissions stay consistent
    valid_supports = [
        z for z in (profile.get("nearest_support_zones") or [])
        if float(z["upper_bound"]) <= max_p
    ]
    inside_zones = [
        z for z in (profile.get("zones_containing_price") or [])
        if float(z["upper_bound"]) <= max_p
    ]

    room = rem_cap > 0 and not events and not restriction
    allow_average_down = (
        (not fundamental_blocked)
        and (thesis_state in ("intact", "strengthened"))
        and price <= max_p and room
    )

    # 2. Check all 3 pyramiding conditions explicitly — NEVER allowed above max_acceptable_price!
    py_allowed_states = {normalize_thesis_state(x, default=str(x)) for x in (pcfg["pyramid_requires_thesis_states"] or ())}
    py_fund_ok = (thesis_state in py_allowed_states) and (alert_level == 0) and (not fundamental_blocked)
    py_tech_ok = (regime in pcfg["pyramid_allowed_regimes"]) and (ext_status != "HIGHLY_EXTENDED")
    valid_resistances = [
        z for z in (profile.get("nearest_resistance_zones") or [])
        if float(z["upper_bound"]) <= max_p
    ]
    py_val_ok = (price <= max_p) and (bool(valid_resistances) or regime in ("UPTREND", "STRONG_UPTREND"))
    allow_pyramiding = bool(py_fund_ok and py_tech_ok and py_val_ok and room and not expired)

    pyramid_unmet: List[str] = []
    if not room or expired:
        pyramid_unmet.append(restriction or ch(
            "Pausa por evento, plan caducado o peso objetivo cubierto.",
            "Event pause, expired plan or target weight reached.",
        ))
    if not py_fund_ok:
        pyramid_unmet.append(ch(
            f"Falta confirmación fundamental (estado actual: '{thesis_state_word(thesis_state)}', alerta {alert_level}; se exige tesis 'reforzada' con alerta 0).",
            f"Missing fundamental confirmation (current state: '{thesis_state_word(thesis_state)}', alert {alert_level}; requires 'strengthened' thesis with alert 0).",
        ))
    if not py_tech_ok:
        pyramid_unmet.append(ch(
            f"Falta confirmación técnica limpia (régimen {regime}, extensión {ext_status}).",
            f"Missing clean technical confirmation (regime {regime}, extension {ext_status}).",
        ))
    if not py_val_ok:
        pyramid_unmet.append(ch(
            f"No hay nivel de ruptura por debajo del precio máximo aceptable ({max_p:.2f} $).",
            f"No breakout level below the maximum acceptable price (${max_p:.2f}).",
        ))

    # 3. Volatility / falling-knife / macro regime -> tranche sizing & expiry schedule
    #    Normal: 2 tranches (50/50) with strategy expiry (4w Compounders, 8w Value/Small).
    #    Stressed / extreme falling knife (dd_52w <= -30% & ATR >= 2.7%): 3 prudent tranches (34/33/33) with 4w & 8w expiry.
    dd_52w = (profile.get("drawdowns") or {}).get("drawdown_from_52w_high")
    fk_dd = float(pcfg["falling_knife_dd_52w_below"])
    fk_atr = float(pcfg["falling_knife_atr_pct_min"])
    falling_knife_risk = bool(dd_52w is not None and float(dd_52w) <= fk_dd and atr_pct >= fk_atr)

    stressed_reasons: List[str] = []
    if macro_stressed:
        stressed_reasons.append(ch("aviso Macro", "Macro alert") + f" «{macro_contract.get('alert_label')}»")
    if atr_pct >= float(pcfg["high_atr_pct_warning"]):
        stressed_reasons.append(ch("volatilidad diaria alta", "high daily volatility") + f" (ATR {atr_pct:.1%})")
    if falling_knife_risk:
        stressed_reasons.append(
            ch("caída acumulada desde máximos", "large drawdown from peak") + f" ({float(dd_52w):.0%}, ATR {atr_pct:.1%})"
        )
    if fundamental_caution:
        stressed_reasons.append(ch("alerta fundamental nivel", "fundamental alert level") + f" {alert_level}")

    is_stressed = bool(stressed_reasons)
    raw_weights = list(pcfg["stressed_tranches_pct"] if is_stressed else pcfg["default_tranches_pct"])
    # Scale to remaining position capacity
    tranche_weights = _split_capacity(rem_cap, raw_weights)

    # Compute explicit expiry dates for pending tranches (calibrated 2012-2026: avoids leaving capital idle on winners)
    strat_id_plan = deep_ctx.get("strategy_id") or ""
    base_exp_w = entry_tranche_expiry_weeks(c, strat_id_plan)
    st_exp_raw = list(pcfg["stressed_tranche_expiry_weeks"])
    try:
        ref_plan_dt = date.fromisoformat(str(profile.get("analysis_date") or "")[:10])
    except ValueError:
        ref_plan_dt = date.today()

    def _expiry_meta(tail_idx: int) -> Dict[str, Any]:
        """Expiry weeks/date for pending tranche `tail_idx` (0 = first pending tranche, 1 = second)."""
        if is_stressed:
            ew = int(st_exp_raw[min(tail_idx, len(st_exp_raw) - 1)])
        else:
            ew = base_exp_w if tail_idx == 0 else max(base_exp_w, int(st_exp_raw[-1]))
        return {"expiry_weeks": ew, "expiry_date": (ref_plan_dt + timedelta(weeks=ew)).isoformat()}

    # 4. Event risk check (upcoming SEC/earnings dates)
    if events:
        ev0 = events[0]
        warnings.append(ch(
            f"Evento próximo el {ev0['date']} ({ev0['description']}): conviene evitar abrir tamaño completo antes del dato.",
            f"Upcoming event on {ev0['date']} ({ev0['description']}): avoid opening full size ahead of the release.",
        ))

    gap_p95 = (profile.get("gap_risk") or {}).get("gap_abs_p95_252d")
    if gap_p95 is not None and gap_p95 >= float(pcfg["high_gap_risk_p95_pct"]):
        warnings.append(ch(
            f"Riesgo de hueco (gap) elevado: percentil 95 de huecos diarios en {gap_p95:.1%}.",
            f"Elevated gap risk: 95th percentile daily gap at {gap_p95:.1%}.",
        ))
    if profile.get("contradictions"):
        warnings.extend(profile["contradictions"])
    if is_stressed:
        warnings.append(ch(
            "Entorno convulso o de cautela (" + ", ".join(stressed_reasons)
            + "): se usan los tramos prudentes, con un primer tramo menor, para guardar liquidez ante posibles caídas adicionales.",
            "Stressed or cautious backdrop (" + ", ".join(stressed_reasons)
            + "): prudent tranches apply, with a smaller first tranche to keep cash for further drawdowns.",
        ))

    # 5. Support zones strictly under maximum_acceptable_price (computed in step 1 above)

    # 6. Determine plan_status, preferred_strategy and mechanical tranches
    tranches: List[Dict[str, Any]] = []
    if fundamental_blocked:
        plan_status = "REQUIRE_FUNDAMENTAL_REVIEW"
        preferred_strategy = "AWAITING_DEEP_REVIEW" if pending_review else "BLOCKED_FUNDAMENTAL_ALERT"
        if pending_review:
            trig_txt = "; ".join(pending_triggers[:3]) if pending_triggers else ch(
                "disparador activo de seguimiento", "active monitoring trigger")
            required_reviews.append(ch(
                f"A la espera de revisión DEEP ({trig_txt}): "
                "no se abren tramos nuevos ni se promedia a la baja hasta completar «Revisar DEEP» y confirmar la tesis.",
                f"Awaiting DEEP review ({trig_txt}): "
                "no new tranches or averaging down until «Review DEEP» is done and the thesis is confirmed.",
            ))
        if thesis_alert_blocked:
            required_reviews.append(ch(
                f"Tesis en estado '{thesis_state_word(thesis_state)}' con alerta nivel {alert_level} ({rev.get('alert_label')}): "
                "prohibido abrir tramos nuevos o promediar a la baja hasta revisar en DEEP.",
                f"Thesis '{thesis_state_word(thesis_state)}' with alert level {alert_level} ({rev.get('alert_label')}): "
                "no new tranches or averaging down until DEEP is reviewed.",
            ))
        tranches.append({
            "id": "TRANCHE_BLOCKED",
            "type": "INITIAL",
            "allocation_pct_of_target": 0.0,
            "zone": None,
            "conditions": [
                ch("A la espera de revisión DEEP", "Awaiting DEEP review") if pending_review
                else ch(f"Bloqueado por alerta fundamental nivel {alert_level} ({thesis_state_word(thesis_state)})",
                        f"Blocked by fundamental alert level {alert_level} ({thesis_state_word(thesis_state)})")
            ],
            "status": "BLOCKED",
        })
    elif restriction:
        plan_status = "MONITOR_ONLY"
        preferred_strategy = "REVIEW_PLAN"
        required_reviews.append(restriction)
    elif rem_cap <= 0.0:
        plan_status = "MONITOR_ONLY"
        preferred_strategy = "POSITION_FULL"
        warnings.append(ch("Peso objetivo ya cubierto. Solo seguimiento.", "Target weight reached. Monitor only."))
    elif align["status"] == "ABOVE_MAX_ACCEPTABLE_PRICE":
        if valid_supports:
            plan_status = "WAIT_FOR_PULLBACK"
            preferred_strategy = "WAIT_BELOW_MAX_PRICE"
        else:
            plan_status = "NO_VALID_ENTRY"
            preferred_strategy = "PRICE_ABOVE_VALUATION_CEILING"
        warnings.append(
            ch(f"Precio actual ({F.price(price)}) por encima del máximo aceptable ({F.price(max_p)}).",
               f"Current price ({F.price(price)}) above the maximum acceptable price ({F.price(max_p)}).")
        )
        for idx, sup in enumerate(valid_supports[:len(tranche_weights)], start=1):
            tranches.append({
                "id": f"TRAMO_SOPORTE_{idx}",
                "type": "PULLBACK",
                "allocation_pct_of_target": tranche_weights[idx - 1],
                "zone": {"lower_bound": sup["lower_bound"], "upper_bound": sup["upper_bound"], "strength": sup.get("strength")},
                "conditions": [
                    ch(f"Retroceso hasta zona de soporte {sup['lower_bound']:.2f}–{sup['upper_bound']:.2f} $ (bajo techo {max_p:.2f} $)",
                       f"Pullback to support zone ${sup['lower_bound']:.2f}–${sup['upper_bound']:.2f} (below ${max_p:.2f} ceiling)"),
                    ch("Tesis intacta (alerta 0 en deep check)", "Thesis intact (alert 0 in deep check)"),
                ],
                "status": "PENDING",
            })
        allocated = sum(t["allocation_pct_of_target"] for t in tranches)
        unallocated = round(max(0.0, rem_cap - allocated), 4)
        if valid_supports and unallocated >= pcfg["min_unallocated_tranche"]:
            tranches.append({
                "id": "TRAMO_RESERVA",
                "type": "PULLBACK",
                "allocation_pct_of_target": unallocated,
                "zone": None,
                "conditions": [
                    ch(f"Reserva para soporte adicional o confirmación siempre por debajo de {max_p:.2f} $",
                       f"Reserve for a further support or confirmation, always below ${max_p:.2f}"),
                    ch("Tesis intacta (alerta 0 en deep check)", "Thesis intact (alert 0 in deep check)"),
                ],
                "status": "PENDING",
            })
    elif events:
        plan_status = "PAUSE_FOR_EVENT"
        preferred_strategy = "WAIT_AFTER_EVENT"
        tranches.append({
            "id": "TRAMO_1_POST_EVENTO",
            "type": "INITIAL",
            "allocation_pct_of_target": tranche_weights[0],
            "zone": {"lower_bound": round(price - 0.5 * atr, 2), "upper_bound": min(max_p, round(price + 0.5 * atr, 2))},
            "conditions": [
                ch(f"Esperar a que pase el evento del {events[0]['date']}", f"Wait until the {events[0]['date']} event has passed"),
                ch(f"Mantener precio <= {max_p:.2f} $ y tesis sin deterioro", f"Price <= ${max_p:.2f} and no thesis deterioration"),
            ],
            "status": "PENDING",
        })
    elif (
        ext_status == "HIGHLY_EXTENDED"
        or (not pcfg.get("wait_pullback_only_highly_extended", True) and ext_status == "EXTENDED")
    ):
        plan_status = "WAIT_FOR_PULLBACK"
        preferred_strategy = "PULLBACK_ACCUMULATION"
        allow_average_down = False
        warnings.append(
            ch("Extensión alta. Esperar apoyo en soporte o enfriamiento y revisar al vencer el plazo.",
               "High extension. Wait for support or cooling and review at expiry.")
        )
        for idx, weight in enumerate(tranche_weights):
            zone = valid_supports[idx] if idx < len(valid_supports) else None
            tranches.append({
                "id": f"TRAMO_SOPORTE_{idx + 1}" if zone else f"TRAMO_RESERVA_{idx + 1}",
                "type": "PULLBACK", "allocation_pct_of_target": weight,
                "zone": zone, **_expiry_meta(idx),
                "conditions": [ch("Revisar extensión, tesis y techo al vencer el plazo.",
                                  "Review extension, thesis and ceiling at expiry.")],
                "status": "PENDING",
            })
    else:
        # Valid entry window below maximum_acceptable_price!
        if ext_status == "EXTENDED":
            warnings.append(ch(
                "Acción moderadamente extendida. Se mantiene el reparto previsto y el plazo del siguiente tramo.",
                "Moderately extended price. The planned split and next tranche deadline still apply.",
            ))
        initial = raw_weights[0]
        held = pos_pct > 0
        supports = [
            sup for sup in valid_supports
            if price - float(sup["upper_bound"]) >= pcfg["support_min_distance_atr"] * atr
        ] or valid_supports
        tranches.append({
            "id": "TRAMO_1_INICIAL", "type": "INITIAL",
            "allocation_pct_of_target": 0.0 if held or expired else tranche_weights[0],
            "planned_pct_of_target": initial, "filled_pct_of_target": min(pos_pct, initial),
            "zone": inside_zones[0] if inside_zones else None, "expiry_weeks": None, "expiry_date": None,
            "conditions": [
                ch(f"Cubierto en cartera el {pos_pct:.1%} del objetivo. El resto se reparte entre los tramos pendientes.",
                   f"Position covers {pos_pct:.1%} of target. Remaining capacity is split across pending tranches.")
                if held else ch(f"Precio {F.price(price)} dentro del límite {F.price(max_p)}. Alerta {alert_level}.",
                                f"Price {F.price(price)} within ceiling {F.price(max_p)}. Alert {alert_level}.")
            ],
            "status": "FILLED" if held else ("BLOCKED" if expired else "AVAILABLE"),
        })
        # Keep each pending tranche and deadline even in the absence of a support.
        filled = [held and pos_pct >= sum(raw_weights[:i + 1]) * pcfg["next_tranche_filled_share"]
                  for i in range(1, len(raw_weights))]
        tail = [0 if done else w for done, w in zip(filled, raw_weights[1:])]
        amounts = _split_capacity(rem_cap, tail) if held else tranche_weights[1:]
        grace = timedelta(days=int(pcfg["tranche_expiry_grace_days"]))
        for idx, amount in enumerate(amounts):
            zone = supports[idx] if idx < len(supports) else None
            meta = _expiry_meta(idx)
            deadline = date.fromisoformat(meta["expiry_date"])
            if zone:
                kind = "AVERAGE_DOWN" if held else "PULLBACK"
                tid = f"TRAMO_{idx + 2}_SOPORTE"
                condition = ch("Llegada al soporte.", "Pullback to support.")
            else:
                kind = "PYRAMID" if allow_pyramiding and valid_resistances else "PULLBACK"
                tid = f"TRAMO_RESERVA_{idx + 2}"
                zone = valid_resistances[0] if kind == "PYRAMID" else None
                condition = ch("Sin soporte adicional identificado.", "No further support identified.")
            tol = float(pcfg["zone_hit_tolerance_pct"])
            hit = bool(zone and zone["lower_bound"] * (1 - tol) <= price <= zone["upper_bound"] * (1 + tol))
            if filled[idx]:
                status = "FILLED"
            elif as_of > deadline + grace:
                status = "BLOCKED"
            elif held and amount > 0 and kind != "PYRAMID" and (hit or as_of >= deadline):
                status = "AVAILABLE"
            else:
                status = "PENDING"
            tranches.append({
                "id": tid, "type": kind, "allocation_pct_of_target": amount if status != "BLOCKED" else 0.0,
                "zone": zone, **meta,
                "conditions": [condition, ch(
                    f"Revisar el {deadline} si sigue pendiente. Techo {F.price(max_p)} y tesis vigente.",
                    f"Review on {deadline} if still pending. Ceiling {F.price(max_p)} and valid thesis required.",
                )],
                "status": status, "filled_pct_of_target": raw_weights[idx + 1] if filled[idx] else 0.0,
            })
        if held and any(tr["status"] == "AVAILABLE" for tr in tranches):
            plan_status = "ENTER_PARTIAL"
            preferred_strategy = "SUPPORT_ADDITION"
        elif expired or all(filled):
            plan_status = "MONITOR_ONLY"
            preferred_strategy = "REVIEW_PLAN" if expired else "POSITION_FULL"
            allow_average_down = allow_pyramiding = False
            if expired:
                required_reviews.append(ch("Plan caducado. Recalcula Técnico antes de una nueva entrada.",
                                           "Expired plan. Refresh Technical before a new entry."))
        elif held:
            plan_status = "WAIT_FOR_PULLBACK"
            preferred_strategy = "WAIT_NEXT_SUPPORT_TRANCHE"
        else:
            plan_status = "ENTER_INITIAL"
            preferred_strategy = "STAGGERED_VALUE_ACCUMULATION" if is_stressed else "HYBRID_ENTRY"

    tol = float(pcfg["zone_hit_tolerance_pct"])
    for tr in tranches:
        zone = tr.get("zone")
        tr["in_zone"] = bool(zone and tr["status"] == "AVAILABLE" and
                             zone["lower_bound"] * (1 - tol) <= price <= zone["upper_bound"] * (1 + tol))

    # 7. Pyramiding plan block (explicitly showing all 3 gates)
    pyramid_level = round(float(valid_resistances[0]["upper_bound"]), 2) if valid_resistances else None
    pyramiding_plan = {
        "allowed": allow_pyramiding,
        "level": pyramid_level if allow_pyramiding else None,
        "candidate_resistance": pyramid_level,
        "gates": {
            "fundamental_confirmed": py_fund_ok,
            "technical_confirmed": py_tech_ok,
            "below_max_price": py_val_ok,
        },
        "unmet_conditions": pyramid_unmet,
        "conditions": (
            [
                ch(f"Cierre semanal confirmado por encima de {pyramid_level:.2f} $", f"Confirmed weekly close above ${pyramid_level:.2f}")
                if pyramid_level else ch("Continuación de tendencia alcista con apoyo limpio", "Uptrend continuation with clean support"),
                ch(f"Precio de entrada <= {max_p:.2f} $ y tesis 'reforzada' (alerta 0)",
                   f"Entry price <= ${max_p:.2f} and 'strengthened' thesis (alert 0)"),
            ]
            if allow_pyramiding else pyramid_unmet
        ),
        "status": "PENDING" if allow_pyramiding else "BLOCKED",
    }

    # 8. Technical invalidation vs Risk stop vs Fundamental invalidation
    deepest_sup = valid_supports[-1] if valid_supports else None
    sma200 = (profile.get("trend") or {}).get("sma200")
    if deepest_sup:
        tech_inv_lvl = round(float(deepest_sup["lower_bound"]) - 0.5 * atr, 2)
        tech_inv_cond = ch(
            f"Cierre semanal por debajo de {tech_inv_lvl:.2f} $ (pérdida del soporte {deepest_sup['lower_bound']:.2f}–{deepest_sup['upper_bound']:.2f} $ con margen de 0,5 ATR).",
            f"Weekly close below ${tech_inv_lvl:.2f} (loss of support ${deepest_sup['lower_bound']:.2f}–${deepest_sup['upper_bound']:.2f} with 0.5 ATR buffer).",
        )
    elif sma200 is not None:
        tech_inv_lvl = round(float(sma200) - atr, 2)
        tech_inv_cond = ch(
            f"Cierre semanal por debajo de {tech_inv_lvl:.2f} $ (SMA200 menos 1 ATR).",
            f"Weekly close below ${tech_inv_lvl:.2f} (200-day SMA minus 1 ATR).",
        )
    else:
        tech_inv_lvl = round(price - 2.5 * atr, 2)
        tech_inv_cond = ch(
            f"Pérdida de {tech_inv_lvl:.2f} $ (2,5 ATR bajo el precio actual).",
            f"Drop below ${tech_inv_lvl:.2f} (2.5 ATR below current price).",
        )

    risk_mult = float(pcfg["risk_stop_atr_multiplier"])
    risk_stops: List[Dict[str, Any]] = [
        {
            "method": f"ATR ({risk_mult:.1f}× ATR14)",
            "level": round(max(0.01, price - risk_mult * atr), 2),
            "distance_pct": round(-(risk_mult * atr) / price, 4),
            "note": ch(
                "Referencia de volatilidad (no implica invalidez fundamental).",
                "Volatility reference (does not imply fundamental invalidation).",
            ),
        }
    ]
    if valid_supports:
        s1 = valid_supports[0]
        s1_stop = round(max(0.01, float(s1["lower_bound"]) - 0.5 * atr), 2)
        risk_stops.append({
            "method": ch("Bajo soporte 1 − 0,5 ATR", "Below support 1 - 0.5 ATR"),
            "level": s1_stop,
            "distance_pct": round(s1_stop / price - 1.0, 4),
            "note": ch(
                f"Referencia estructural bajo soporte {s1['lower_bound']:.2f}–{s1['upper_bound']:.2f} $.",
                f"Structural reference below support ${s1['lower_bound']:.2f}–${s1['upper_bound']:.2f}.",
            ),
        })

    # 9. Conditional scenarios map
    scenarios: List[Dict[str, str]] = []
    if valid_supports:
        s1 = valid_supports[0]
        scenarios.append({
            "name": ch("Retroceso ordenado a soporte", "Orderly pullback to support"),
            "trigger": ch(
                f"Precio retrocede a {s1['lower_bound']:.2f}–{s1['upper_bound']:.2f} $ manteniendo tesis intacta (alerta 0).",
                f"Price pulls back to ${s1['lower_bound']:.2f}–${s1['upper_bound']:.2f} with thesis intact (alert 0).",
            ),
            "action": (
                ch("Ejecutar tramo de soporte / promediación según plan.", "Execute support / average-down tranche per plan.")
                if allow_average_down
                else ch("Sin permiso para ampliar en el estado actual.", "No additions allowed in the current state.")
            ),
            "invalidation": ch(
                f"Cierre semanal bajo {tech_inv_lvl:.2f} $ o activación de alerta ≥ 2 en `deep check`.",
                f"Weekly close below ${tech_inv_lvl:.2f} or alert level >= 2 in `deep check`.",
            ),
        })
    scenarios.append({
        "name": ch("Superación del techo de valoración", "Valuation ceiling exceeded"),
        "trigger": ch(
            f"Precio superior al límite vigente de {max_p:.2f} $.",
            f"Price exceeds the current ${max_p:.2f} ceiling.",
        ),
        "action": ch(
            "Detener nuevas entradas y pasar a seguimiento de posición (solo seguimiento).",
            "Pause new entries and switch to monitor-only mode.",
        ),
        "invalidation": ch(
            "El precio vuelve a cumplir tanto el techo DEEP como el límite personal, si existe.",
            "Price meets both the DEEP ceiling and any personal limit again.",
        ),
    })
    scenarios.append({
        "name": ch("Deterioro fundamental en resultados", "Fundamental deterioration in results"),
        "trigger": ch(
            "Nueva revisión de seguimiento DEEP sube la alerta a nivel ≥ 2 (tesis debilitada o rota).",
            "Fresh DEEP follow-up raises the alert to level >= 2 (weakened or broken thesis).",
        ),
        "action": ch(
            "Cancelar todos los tramos pendientes, bloquear promediación a la baja y revisar la tesis.",
            "Cancel all pending tranches, block averaging down, and review the thesis.",
        ),
        "invalidation": ch(
            "Recuperación verificada de métricas en trimestres posteriores.",
            "Verified metric recovery in subsequent quarters.",
        ),
    })
    if pyramid_level:
        scenarios.append({
            "name": ch("Confirmación alcista (piramidación)", "Bullish confirmation (pyramiding)"),
            "trigger": ch(
                f"Tesis pasa a 'reforzada' (hitos cumplidos, alerta 0) y precio rompe {pyramid_level:.2f} $ aún bajo {max_p:.2f} $.",
                f"Thesis upgrades to 'strengthened' (milestones met, alert 0) and price breaks ${pyramid_level:.2f} while still under ${max_p:.2f}.",
            ),
            "action": ch(
                "Habilitar tramo de piramidación respetando el tamaño máximo de posición.",
                "Enable pyramiding tranche while respecting maximum position weight.",
            ),
            "invalidation": ch(
                "Ruptura fallida o superación del precio máximo aceptable.",
                "Failed breakout or price exceeding maximum acceptable ceiling.",
            ),
        })

    # 10. End-of-trend / overextension exit references (2-step volatility-adapted exit anchored on respected uptrend signal)
    te_raw = profile.get("trend_exit") or {}
    strat_id_cur = deep_ctx.get("strategy_id") or ""
    strat_sma_w = exit_sma_weeks(c, strat_id_cur)
    strat_sma_lvl = te_raw.get("strategy_sma_level")
    wk_c = te_raw.get("weekly_close")
    below_strat_sma = te_raw.get("below_strategy_sma", bool(wk_c is not None and strat_sma_lvl is not None and wk_c < strat_sma_lvl))
    exit_2step = compute_exit_steps(te_raw, strat_id_cur, atr_pct=atr_pct, cfg=c)
    policy = exit_policy(strat_id_cur)
    threshold = policy.get("overextension_vprof_below")
    exit_plan = {
        "vprof_below": threshold,
        "trend_exit_status": te_raw.get("status", "INSUFFICIENT_DATA"),
        "signals": list(te_raw.get("signals") or []),
        "structural_support_level": te_raw.get("structural_support_level"),
        "structural_support_source": te_raw.get("structural_support_source"),
        "respected_trend_signal": te_raw.get("respected_trend_signal"),
        "step1_sma_weeks": te_raw.get("step1_sma_weeks") or exit_step1_sma_weeks(c, strat_id_cur),
        "step1_sma_level": te_raw.get("step1_sma_level"),
        "strategy_sma_weeks": strat_sma_w,
        "strategy_sma_level": strat_sma_lvl,
        "weekly_close": wk_c,
        "price_date": te_raw.get("price_date"),
        "below_strategy_sma": below_strat_sma,
        "exit_split": exit_2step["split"],
        "exit_split_reason": exit_2step["split_reason"],
        "exit_steps": exit_2step["steps"],
        "guidance": ch(
            f"Señales técnicas al corte. Solo cuentan para la salida si vProf < {threshold}. Comprueba ambas condiciones en Seguimiento.",
            f"Technical signals at cutoff. Exit criteria also require vProf < {threshold}. Check both conditions in Tracking.",
        ),
    } if threshold is not None and policy.get("overextension_sma_weeks") else {}
    if exit_plan and strat_sma_lvl is None:
        exit_plan["guidance"] = ch(
            f"Sin confirmación semanal de SMA {strat_sma_w}. El soporte es solo contexto. ",
            f"No weekly confirmation for the {strat_sma_w}-week SMA. Support is context only. ",
        ) + exit_plan["guidance"]

    gate_summary = _gate_summary(
        plan_status, tranches, price=price, price_date=profile["current_price"].get("as_of") or profile["analysis_date"],
        max_p=max_p, thesis_state=thesis_state, alert_level=alert_level, review_date=rev.get("reviewed_at") or rev.get("cutoff"),
        pending_review=pending_review, restriction=restriction, events=events, ext_status=ext_status,
        valid_supports=valid_supports, macro_stressed=macro_stressed, macro_contract=macro_contract,
        weekly_close=wk_c, smas={f"{exit_step1_sma_weeks(c, strat_id_cur)}w": te_raw.get("step1_sma_level"),
                                f"{strat_sma_w}w": strat_sma_lvl},
    )

    # Overall plan reliability
    tech_rel = profile.get("technical_reliability", "MEDIUM")
    if fundamental_blocked or tech_rel == "LOW":
        plan_rel = "LOW"
    elif tech_rel == "MEDIUM" or is_stressed or bool(events):
        plan_rel = "MEDIUM"
    else:
        plan_rel = "HIGH"

    return {
        "ticker": deep_ctx["ticker"],
        "cik": deep_ctx["cik"],
        "company_name": deep_ctx["company_name"],
        "analysis_date": profile["analysis_date"],
        "as_of": as_of.isoformat(),
        "deep_analysis_id": deep_ctx["analysis_id"],
        "config_version": c["version"],
        "plan_status": plan_status,
        "preferred_strategy": preferred_strategy,
        "technical_reliability": tech_rel,
        "plan_reliability": plan_rel,
        "current_position_pct": pos_pct,
        "remaining_capacity_pct": rem_cap,
        "portfolio_weight": round(float(portfolio_weight), 4) if portfolio_weight is not None else None,
        "target_position_weight": round(float(target_position_weight), 4) if target_position_weight is not None else None,
        "pending_deep_review": pending_review,
        "pending_review_triggers": pending_triggers,
        "stressed_regime": is_stressed,
        "falling_knife_risk": falling_knife_risk,
        "stressed_reasons": stressed_reasons,
        "tranche_scheme_pct": raw_weights,
        "tranche_expiry_weeks": base_exp_w,
        "allow_average_down": allow_average_down,
        "allow_pyramiding": allow_pyramiding,
        "price_valuation_alignment": align,
        "gate": gate_summary,
        "fundamental_context": {
            "strategy_id": deep_ctx["strategy_id"],
            "analysis_mode": analysis_mode,
            "deep_cutoff": deep_ctx["deep_cutoff"],
            "weighted_value": val["weighted_value"],
            "weighted_return": val["weighted_return"],
            "thesis_state": thesis_state,
            "alert_level": alert_level,
            "alert_label": rev.get("alert_label"),
            "alert_cause": alert_cause,
            "path_closest": rev.get("path_closest"),
            "pending_deep_review": pending_review,
            "pending_review_triggers": pending_triggers,
            "needs_llm_review": bool(rev.get("needs_llm_review")),
        },
        "macro_context": {
            "vix": macro_contract.get("vix"),
            "vix_state": vix_state,
            "vix_backwardation": macro_contract.get("vix_backwardation"),
            "spy_above_sma200": macro_contract.get("spy_above_sma200"),
            "spy_drawdown_52w": macro_contract.get("spy_drawdown_52w"),
            "credit_state": macro_contract.get("credit_state"),
            "hy_sharp_widening": hy_wide,
            "alert_level": macro_level,
            "alert_label": macro_contract.get("alert_label"),
            "stressed_tranches": macro_stressed,
        },
        "tranches": tranches,
        "pyramiding_plan": pyramiding_plan,
        "technical_invalidation": {
            "level": tech_inv_lvl,
            "condition": tech_inv_cond,
            "risk_stop_candidates": risk_stops,
            "fundamental_invalidation_rules": [
                {"description": r["description"], "status": r.get("status") or "sin comprobar"}
                for r in (deep_ctx.get("invalidation_conditions") or [])
            ],
        },
        "exit_monitoring_plan": exit_plan,
        "upcoming_events": deep_ctx.get("upcoming_events") or [],
        "scenarios": scenarios,
        "material_warnings": warnings,
        "required_reviews": required_reviews,
    }
