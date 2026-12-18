"""Deterministic valuation-constrained entry, averaging-down and pyramiding planner.

Hard rules (never overridden by any LLM):
  1. Never open a tranche, average down or pyramid above `maximum_acceptable_price`.
  2. If DEEP `alert_level >= 2` (thesis weakened/broken): block all new entries and prohibit averaging down.
  3. Averaging down is allowed ONLY with intact/reinforced thesis (`alert_level == 0`) at valid supports below max price.
  4. Pyramiding is allowed ONLY when ALL 3 hold:
       - fundamental confirmation (`thesis_state == "reforzada"` and `alert_level == 0`),
       - technical confirmation (uptrend/range breakout without extreme overextension),
       - breakout level strictly `<= maximum_acceptable_price`.
  5. A Macro alert from config/macro.json `stressed_tranches_from_level` on (Tensión, Pánico), a
     fundamental caution or high stock volatility switches to the prudent tranches (smaller first one)
     so dry powder is kept for deeper supports.
"""
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from src.deep import fmt as F
from src.technical.config import entry_tranche_expiry_weeks, exit_sma_weeks, exit_split_base, exit_step1_sma_weeks, load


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
    from src.labels import thesis_state_word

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


def compute_exit_steps(
    te_raw: Dict[str, Any],
    strategy_id: str,
    atr_pct: float = 0.0,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Builds the 2-step technical overextension exit plan (Step 1 earlier signal, Step 2 definitive trend signal).

    Starts from strategy base split (Small Caps 60/40, Compounders 50/50) and adapts dynamically
    to stock volatility (ATR%) from `config/technical.json -> rules.trend_exit`.
    """
    c = cfg or load()
    te_cfg = c["rules"]["trend_exit"]
    base_s1, base_s2 = exit_split_base(c, strategy_id)
    hi_atr = float(te_cfg["high_vol_atr_pct_exit_shift"])
    lo_atr = float(te_cfg["low_vol_atr_pct_exit_shift"])
    hi_add = float(te_cfg["high_vol_step1_add"])
    lo_add = float(te_cfg["low_vol_step1_add"])
    b_lo, b_hi = te_cfg.get("exit_split_bounds") or [0.35, 0.75]

    from src import i18n
    ch = i18n.choose
    adj = 0.0
    reason = ch(
        f"reparto base de la estrategia ({F.pct(base_s1, 0)} / {F.pct(base_s2, 0)})",
        f"strategy base split ({F.pct(base_s1, 0)} / {F.pct(base_s2, 0)})",
    )
    if atr_pct >= hi_atr:
        adj = hi_add
        reason = ch(
            f"volatilidad alta (ATR {F.pct(atr_pct)} ≥ {F.pct(hi_atr)}): adelanta peso al 1.er escalón desde el base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
            f"high volatility (ATR {F.pct(atr_pct)} >= {F.pct(hi_atr)}): front-loads Step 1 from base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
        )
    elif 0.0 < atr_pct <= lo_atr:
        adj = lo_add
        reason = ch(
            f"volatilidad baja (ATR {F.pct(atr_pct)} ≤ {F.pct(lo_atr)}): deja correr más hasta el 2.º escalón desde el base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
            f"low volatility (ATR {F.pct(atr_pct)} <= {F.pct(lo_atr)}): lets more run to Step 2 from base {F.pct(base_s1, 0)}/{F.pct(base_s2, 0)}",
        )

    s1 = round(max(float(b_lo), min(float(b_hi), base_s1 + adj)), 2)
    s2 = round(1.0 - s1, 2)

    s1_trig = bool(te_raw.get("step1_triggered"))
    s2_trig = bool(te_raw.get("step2_triggered") or te_raw.get("status") == "TREND_BROKEN")
    sma_w = te_raw.get("strategy_sma_weeks") or exit_sma_weeks(c, strategy_id)
    steps = [
        {
            "step": 1,
            "label": ch("Escalón 1 · Reducción preventiva", "Step 1 · Preventive reduction"),
            "share_pct": s1,
            "trigger_level": te_raw.get("step1_level"),
            "reference": te_raw.get("step1_reference") or te_raw.get("structural_support_source") or ch("soporte estructural / señal previa", "structural support / early signal"),
            "triggered": s1_trig,
            "status": ch("ACTIVADO", "TRIGGERED") if s1_trig else ch("VIGILAR", "WATCH"),
        },
        {
            "step": 2,
            "label": ch("Escalón 2 · Salida definitiva (fin de tendencia)", "Step 2 · Final exit (trend broken)"),
            "share_pct": s2,
            "trigger_level": te_raw.get("step2_level") or te_raw.get("strategy_sma_level"),
            "reference": te_raw.get("step2_reference") or ch(f"SMA {sma_w} semanas", f"{sma_w}-week SMA"),
            "triggered": s2_trig,
            "status": ch("ACTIVADO", "TRIGGERED") if s2_trig else ch("VIGILAR", "WATCH"),
        },
    ]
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

    from src.contracts import normalize_alert_cause, normalize_thesis_state
    from src.labels import thesis_state_word

    rev = deep_ctx["review"]
    thesis_state = normalize_thesis_state(rev.get("thesis_state"), default="intact") or "intact"
    alert_level = int(rev.get("alert_level") or 0)
    alert_cause = normalize_alert_cause(rev.get("alert_cause"), default=str(rev.get("alert_cause") or "").lower()) or ""
    pending_review = bool(rev.get("pending_deep_review"))
    pending_triggers = list(rev.get("pending_review_triggers") or [])
    block_from = int(pcfg["block_entry_alert_level_from"])

    vix_state = macro_contract.get("vix_state", "normal")
    macro_level = int(macro_contract.get("alert_level") or 0)
    from src import user_settings
    macro_stressed = bool(macro_contract.get("stressed_tranches")) and user_settings.value("macro_auto_prudent_tranches") == "on"
    hy_wide = bool(macro_contract.get("hy_sharp_widening"))

    raw_pos_pct = float(current_position_pct)
    if (
        raw_pos_pct == 0.0
        and portfolio_weight is not None
        and target_position_weight is not None
        and target_position_weight > 0
    ):
        raw_pos_pct = float(portfolio_weight) / float(target_position_weight)
    pos_pct = round(max(0.0, min(1.0, raw_pos_pct)), 4)
    rem_cap = round(max(0.0, 1.0 - pos_pct), 4)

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

    # Approved rule: prohibit averaging down starting at alert_level >= 2 (or weakened/broken/pending review),
    # and NEVER allow averaging down when price > max_p with no valid support zone below max_p (point 36).
    allow_average_down = (
        (not fundamental_blocked)
        and (thesis_state in ("intact", "strengthened"))
        and (price <= max_p or bool(valid_supports))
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
    allow_pyramiding = bool(py_fund_ok and py_tech_ok and py_val_ok and not fundamental_blocked and rem_cap > 0)

    from src import i18n
    ch = i18n.choose
    pyramid_unmet: List[str] = []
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
    fk_dd = float(pcfg.get("falling_knife_dd_52w_below", -0.30))
    fk_atr = float(pcfg.get("falling_knife_atr_pct_min", 0.027))
    falling_knife_risk = bool(dd_52w is not None and float(dd_52w) <= fk_dd and atr_pct >= fk_atr)

    stressed_reasons: List[str] = []
    if macro_stressed:
        stressed_reasons.append(f"aviso Macro «{macro_contract.get('alert_label')}»")
    if atr_pct >= float(pcfg["high_atr_pct_warning"]):
        stressed_reasons.append(f"volatilidad diaria alta de la acción (ATR {atr_pct:.1%})")
    if falling_knife_risk:
        stressed_reasons.append(
            f"caída acumulada fuerte desde máximos ({float(dd_52w):.0%}, ATR {atr_pct:.1%}): mayor riesgo de caída adicional en 6 meses"
        )
    if fundamental_caution:
        stressed_reasons.append(f"alerta fundamental nivel {alert_level} ({rev.get('alert_label')})")

    is_stressed = bool(stressed_reasons)
    raw_weights = list(pcfg["stressed_tranches_pct"] if is_stressed else pcfg["default_tranches_pct"])
    # Scale to remaining position capacity
    tranche_weights = [round(w * rem_cap, 4) for w in raw_weights]

    # Compute explicit expiry dates for pending tranches (calibrated 2012-2026: avoids leaving capital idle on winners)
    strat_id_plan = deep_ctx.get("strategy_id") or ""
    base_exp_w = entry_tranche_expiry_weeks(c, strat_id_plan)
    st_exp_raw = list(pcfg.get("stressed_tranche_expiry_weeks") or [4, 8])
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
    pause_days = int(pcfg["event_pause_sessions"]) + 2  # ~5 trading sessions ≈ 7 calendar days
    imminent_events = [
        ev for ev in (deep_ctx.get("upcoming_events") or [])
        if ev.get("days_away") is not None and 0 <= int(ev["days_away"]) <= pause_days
    ]
    if imminent_events:
        ev0 = imminent_events[0]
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
            trig_txt = "; ".join(pending_triggers[:3]) if pending_triggers else "disparador activo de seguimiento"
            required_reviews.append(
                f"A la espera de revisión DEEP ({trig_txt}): "
                "no se abren tramos nuevos ni se promedia a la baja hasta completar «Revisar DEEP» y confirmar la tesis."
            )
        if thesis_alert_blocked:
            required_reviews.append(
                f"Tesis en estado '{thesis_state_word(thesis_state)}' con alerta nivel {alert_level} ({rev.get('alert_label')}): "
                "prohibido abrir tramos nuevos o promediar a la baja hasta revisar en DEEP."
            )
        tranches.append({
            "id": "TRANCHE_BLOCKED",
            "type": "INITIAL",
            "allocation_pct_of_target": 0.0,
            "zone": None,
            "conditions": [
                "A la espera de revisión DEEP" if pending_review else f"Bloqueado por alerta fundamental nivel {alert_level} ({thesis_state})"
            ],
            "status": "BLOCKED",
        })
    elif rem_cap <= 0.0:
        plan_status = "MONITOR_ONLY"
        preferred_strategy = "POSITION_FULL"
        warnings.append("La posición objetivo ya está completa (100 %): solo seguimiento y control de tesis.")
    elif align["status"] == "ABOVE_MAX_ACCEPTABLE_PRICE":
        if valid_supports:
            plan_status = "WAIT_FOR_PULLBACK"
            preferred_strategy = "WAIT_BELOW_MAX_PRICE"
        else:
            plan_status = "NO_VALID_ENTRY"
            preferred_strategy = "PRICE_ABOVE_VALUATION_CEILING"
        warnings.append(
            f"Precio actual ({price:.2f} $) por encima del máximo aceptable ({max_p:.2f} $): no se abre tramo inicial."
        )
        for idx, sup in enumerate(valid_supports[:len(tranche_weights)], start=1):
            tranches.append({
                "id": f"TRAMO_SOPORTE_{idx}",
                "type": "PULLBACK",
                "allocation_pct_of_target": tranche_weights[idx - 1],
                "zone": {"lower_bound": sup["lower_bound"], "upper_bound": sup["upper_bound"], "strength": sup.get("strength")},
                "conditions": [
                    f"Retroceso hasta zona de soporte {sup['lower_bound']:.2f}–{sup['upper_bound']:.2f} $ (bajo techo {max_p:.2f} $)",
                    "Tesis intacta (alerta 0 en deep check)",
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
                    f"Reserva para soporte adicional o confirmación siempre por debajo de {max_p:.2f} $",
                    "Tesis intacta (alerta 0 en deep check)",
                ],
                "status": "PENDING",
            })
    elif imminent_events:
        plan_status = "PAUSE_FOR_EVENT"
        preferred_strategy = "WAIT_AFTER_EVENT"
        tranches.append({
            "id": "TRAMO_1_POST_EVENTO",
            "type": "INITIAL",
            "allocation_pct_of_target": tranche_weights[0],
            "zone": {"lower_bound": round(price - 0.5 * atr, 2), "upper_bound": min(max_p, round(price + 0.5 * atr, 2))},
            "conditions": [
                f"Esperar a que pase el evento del {imminent_events[0]['date']}",
                f"Mantener precio <= {max_p:.2f} $ y tesis sin deterioro",
            ],
            "status": "PENDING",
        })
    elif (
        ext_status == "HIGHLY_EXTENDED"
        or (not pcfg.get("wait_pullback_only_highly_extended", True) and ext_status == "EXTENDED")
    ):
        plan_status = "WAIT_FOR_PULLBACK"
        preferred_strategy = "PULLBACK_ACCUMULATION"
        warnings.append(
            f"Acción muy extendida ({ext_status}, RSI {(profile.get('momentum') or {}).get('rsi14')}): "
            "evitar perseguir subidas y esperar apoyo en soporte o enfriamiento dentro del plazo fijado."
        )
        for idx, sup in enumerate(valid_supports[:len(tranche_weights)], start=1):
            em = _expiry_meta(idx - 1)
            tranches.append({
                "id": f"TRAMO_SOPORTE_{idx}",
                "type": "PULLBACK",
                "allocation_pct_of_target": tranche_weights[idx - 1],
                "zone": {"lower_bound": sup["lower_bound"], "upper_bound": sup["upper_bound"], "strength": sup.get("strength")},
                "expiry_weeks": em["expiry_weeks"],
                "expiry_date": em["expiry_date"],
                "conditions": [
                    f"Apoyo en soporte {sup['lower_bound']:.2f}–{sup['upper_bound']:.2f} $",
                    f"Precio <= {max_p:.2f} $ y tesis intacta (si no toca antes del {em['expiry_date']}, revisar o completar)",
                ],
                "status": "PENDING",
            })
        allocated = sum(t["allocation_pct_of_target"] for t in tranches)
        unallocated = round(max(0.0, rem_cap - allocated), 4)
        if unallocated >= pcfg["min_unallocated_tranche"]:
            em_r = _expiry_meta(len(tranches))
            tranches.append({
                "id": "TRAMO_RESERVA",
                "type": "PULLBACK",
                "allocation_pct_of_target": unallocated,
                "zone": None,
                "expiry_weeks": em_r["expiry_weeks"],
                "expiry_date": em_r["expiry_date"],
                "conditions": [
                    f"Completar si enfría o vence el plazo del {em_r['expiry_date']} bajo techo {max_p:.2f} $",
                    "Tesis intacta (alerta < 2 en seguimiento DEEP)",
                ],
                "status": "PENDING",
            })
    else:
        # Valid entry window below maximum_acceptable_price!
        if ext_status == "EXTENDED":
            warnings.append(
                f"Acción moderadamente extendida (RSI {(profile.get('momentum') or {}).get('rsi14')}): "
                "se mantiene el tramo inicial para no quedarse fuera de tendencias fuertes, reservando el siguiente tramo con fecha de caducidad."
            )
        first_target_w = raw_weights[0] if raw_weights else 0.50
        n_tail_tranches = max(1, len(raw_weights) - 1)
        tranche1_filled = pos_pct > 0.0
        distinct_supports = [
            sup for sup in valid_supports
            if (price - float(sup["upper_bound"])) >= pcfg["support_min_distance_atr"] * atr
        ] or valid_supports

        if tranche1_filled:
            # Tramo 1 already executed in portfolio: do NOT advertise it as AVAILABLE again!
            filled_t1 = round(min(pos_pct, first_target_w), 4)
            tranches.append({
                "id": "TRAMO_1_INICIAL",
                "type": "INITIAL",
                "allocation_pct_of_target": 0.0,
                "filled_pct_of_target": filled_t1,
                "planned_pct_of_target": round(first_target_w, 4),
                "zone": (
                    {"lower_bound": inside_zones[0]["lower_bound"], "upper_bound": inside_zones[0]["upper_bound"], "strength": inside_zones[0].get("strength")}
                    if inside_zones else None
                ),
                "conditions": [
                    f"Ejecutado en cartera ({pos_pct:.0%} del objetivo cubierto; pendiente {rem_cap:.0%}).",
                ],
                "expiry_weeks": None,
                "expiry_date": None,
                "status": "FILLED",
            })

            # Distribute remaining capacity proportionally over subsequent support tranches
            tail_raw = raw_weights[1:] if len(raw_weights) > 1 else [1.0]
            tail_sum = sum(tail_raw) or 1.0
            rem_weights = [round(rem_cap * (w / tail_sum), 4) for w in tail_raw]

            cum_filled = first_target_w
            any_support_hit = False
            for idx, sup in enumerate(distinct_supports[:n_tail_tranches], start=1):
                w_raw_step = raw_weights[idx] if idx < len(raw_weights) else 0.0
                cum_next = cum_filled + w_raw_step
                lo_s, hi_s = float(sup["lower_bound"]), float(sup["upper_bound"])
                z_tol = float(pcfg["zone_hit_tolerance_pct"])
                in_sup = (lo_s * (1.0 - z_tol) <= price <= hi_s * (1.0 + z_tol))
                if pos_pct >= (cum_next * pcfg["next_tranche_filled_share"]) and w_raw_step > 0:
                    tranches.append({
                        "id": f"TRAMO_{idx + 1}_SOPORTE",
                        "type": "AVERAGE_DOWN",
                        "allocation_pct_of_target": 0.0,
                        "filled_pct_of_target": round(w_raw_step, 4),
                        "zone": {"lower_bound": lo_s, "upper_bound": hi_s, "strength": sup.get("strength")},
                        "conditions": [
                            f"Tramo cubierto en cartera ({pos_pct:.0%} del objetivo acumulado).",
                        ],
                        "status": "FILLED",
                    })
                else:
                    w_t = rem_weights[idx - 1] if (idx - 1) < len(rem_weights) else 0.0
                    is_avail = bool(allow_average_down and in_sup)
                    if is_avail:
                        any_support_hit = True
                    em = _expiry_meta(idx - 1)
                    tranches.append({
                        "id": f"TRAMO_{idx + 1}_SOPORTE",
                        "type": "AVERAGE_DOWN",
                        "allocation_pct_of_target": w_t if allow_average_down else 0.0,
                        "zone": {"lower_bound": lo_s, "upper_bound": hi_s, "strength": sup.get("strength")},
                        "expiry_weeks": em["expiry_weeks"] if allow_average_down else None,
                        "expiry_date": em["expiry_date"] if allow_average_down else None,
                        "conditions": (
                            [
                                f"Llegada a zona de soporte {lo_s:.2f}–{hi_s:.2f} $ ({sup.get('strength')})",
                                f"Si no toca antes del {em['expiry_date']} ({em['expiry_weeks']} sem) y la tesis sigue intacta (alerta < 2), completar bajo techo {max_p:.2f} $; cancelar si hay deterioro",
                            ]
                            if allow_average_down
                            else ["Promediación bloqueada mientras persista alerta fundamental"]
                        ),
                        "status": ("AVAILABLE" if is_avail else "PENDING") if allow_average_down else "BLOCKED",
                    })
                cum_filled = cum_next

            allocated = sum(t["allocation_pct_of_target"] for t in tranches if t["status"] in ("AVAILABLE", "PENDING"))
            unallocated = round(max(0.0, rem_cap - allocated), 4)
            if unallocated >= pcfg["min_unallocated_tranche"]:
                em_r = _expiry_meta(max(0, len(tranches) - 1))
                tranches.append({
                    "id": "TRAMO_RESERVA",
                    "type": "PYRAMID" if allow_pyramiding else "PULLBACK",
                    "allocation_pct_of_target": unallocated,
                    "zone": (
                        {"lower_bound": valid_resistances[0]["lower_bound"], "upper_bound": valid_resistances[0]["upper_bound"]}
                        if (allow_pyramiding and valid_resistances) else None
                    ),
                    "expiry_weeks": em_r["expiry_weeks"] if allow_average_down else None,
                    "expiry_date": em_r["expiry_date"] if allow_average_down else None,
                    "conditions": [
                        ch(
                            f"Completar en retroceso o al vencer el plazo del {em_r['expiry_date']} ({em_r['expiry_weeks']} sem) si la tesis sigue intacta",
                            f"Complete on pullback or upon expiry on {em_r['expiry_date']} ({em_r['expiry_weeks']}w) if thesis remains intact",
                        ),
                        ch(
                            f"Siempre por debajo del techo de valoración ({max_p:.2f} $)",
                            f"Always below the valuation ceiling (${max_p:.2f})",
                        ),
                    ],
                    "status": "PENDING",
                })

            if any_support_hit:
                plan_status = "ENTER_PARTIAL"
                preferred_strategy = "SUPPORT_ADDITION"
            else:
                plan_status = "WAIT_FOR_PULLBACK"
                preferred_strategy = "WAIT_NEXT_SUPPORT_TRANCHE"
                warnings.append(
                    f"Tramo inicial ya ejecutado en cartera ({pos_pct:.0%} del objetivo): "
                    "esperar retroceso a soporte o vencimiento del plazo del siguiente tramo."
                )
        else:
            plan_status = "ENTER_INITIAL" if pos_pct == 0.0 else "ENTER_PARTIAL"
            preferred_strategy = "STAGGERED_VALUE_ACCUMULATION" if is_stressed else "HYBRID_ENTRY"

            if macro_level and align["status"] in ("IN_ATTRACTIVE_RANGE", "BELOW_ATTRACTIVE_RANGE"):
                warnings.append(
                    "Oportunidad en vigilancia: clima macro tenso con precio en rango atractivo y tesis intacta; "
                    "se propone entrada escalonada con fecha de caducidad."
                )

            t1_alloc = tranche_weights[0] if pos_pct == 0.0 else round(max(0.0, first_target_w - pos_pct), 4)
            init_conds = [
                ch(
                    f"Precio actual ({price:.2f} $) dentro de límite de valoración (máx. {max_p:.2f} $)",
                    f"Current price (${price:.2f}) within valuation limit (max ${max_p:.2f})",
                ),
                ch(
                    f"Tesis '{thesis_state}' (alerta {alert_level}) y extensión '{ext_status}'",
                    f"Thesis '{thesis_state}' (alert {alert_level}) and extension '{ext_status}'",
                ),
            ]
            if pos_pct > 0.0:
                init_conds.append(ch(
                    f"Ya tienes {pos_pct:.0%} del objetivo; falta {t1_alloc:.0%} para completar el tramo 1.",
                    f"You already hold {pos_pct:.0%} of target; {t1_alloc:.0%} remaining to complete tranche 1.",
                ))
            if inside_zones:
                z0 = inside_zones[0]
                init_conds.append(ch(
                    f"Precio actualmente apoyado dentro de zona {z0['lower_bound']:.2f}–{z0['upper_bound']:.2f} $",
                    f"Price currently supported inside zone ${z0['lower_bound']:.2f}–${z0['upper_bound']:.2f}",
                ))

            tranches.append({
                "id": "TRAMO_1_INICIAL",
                "type": "INITIAL",
                "allocation_pct_of_target": t1_alloc,
                "filled_pct_of_target": round(pos_pct, 4) if pos_pct > 0.0 else 0.0,
                "zone": (
                    {"lower_bound": inside_zones[0]["lower_bound"], "upper_bound": inside_zones[0]["upper_bound"], "strength": inside_zones[0].get("strength")}
                    if inside_zones else None
                ),
                "conditions": init_conds,
                "expiry_weeks": None,
                "expiry_date": None,
                "status": "AVAILABLE",
            })

            # Remaining 1 (normal 50/50) or 2 (stressed 34/33/33) tranches with explicit expiry dates
            for idx, sup in enumerate(distinct_supports[:n_tail_tranches], start=1):
                w_t = tranche_weights[idx] if idx < len(tranche_weights) else 0.0
                em = _expiry_meta(idx - 1)
                tranches.append({
                    "id": f"TRAMO_{idx + 1}_SOPORTE",
                    "type": "AVERAGE_DOWN" if pos_pct > 0 else "PULLBACK",
                    "allocation_pct_of_target": w_t if allow_average_down else 0.0,
                    "zone": {"lower_bound": sup["lower_bound"], "upper_bound": sup["upper_bound"], "strength": sup.get("strength")},
                    "expiry_weeks": em["expiry_weeks"] if allow_average_down else None,
                    "expiry_date": em["expiry_date"] if allow_average_down else None,
                    "conditions": (
                        [
                            ch(
                                f"Llegada a zona de soporte {sup['lower_bound']:.2f}–{sup['upper_bound']:.2f} $ ({sup.get('strength')})",
                                f"Pullback to support zone ${sup['lower_bound']:.2f}–${sup['upper_bound']:.2f} ({sup.get('strength')})",
                            ),
                            ch(
                                f"Si no toca antes del {em['expiry_date']} ({em['expiry_weeks']} sem) y la tesis sigue intacta (alerta < 2), completar bajo techo {max_p:.2f} $; cancelar si hay deterioro",
                                f"If not reached by {em['expiry_date']} ({em['expiry_weeks']}w) and thesis stays intact (alert < 2), complete below ${max_p:.2f}; cancel on deterioration",
                            ),
                        ]
                        if allow_average_down
                        else [ch("Promediación bloqueada mientras persista alerta fundamental", "Averaging down blocked while fundamental alert is active")]
                    ),
                    "status": "PENDING" if allow_average_down else "BLOCKED",
                })

            # If fewer distinct supports exist than tail tranches, keep remaining capacity as timed reserve tranche
            allocated = sum(t["allocation_pct_of_target"] for t in tranches)
            unallocated = round(max(0.0, rem_cap - allocated), 4)
            if unallocated >= pcfg["min_unallocated_tranche"]:
                em_r = _expiry_meta(max(0, len(tranches) - 1))
                tranches.append({
                    "id": "TRAMO_RESERVA",
                    "type": "PYRAMID" if allow_pyramiding else "PULLBACK",
                    "allocation_pct_of_target": unallocated,
                    "zone": (
                        {"lower_bound": valid_resistances[0]["lower_bound"], "upper_bound": valid_resistances[0]["upper_bound"]}
                        if (allow_pyramiding and valid_resistances) else None
                    ),
                    "expiry_weeks": em_r["expiry_weeks"] if allow_average_down else None,
                    "expiry_date": em_r["expiry_date"] if allow_average_down else None,
                    "conditions": [
                        ch(
                            f"Completar en retroceso o al vencer el plazo del {em_r['expiry_date']} ({em_r['expiry_weeks']} sem) si la tesis sigue intacta",
                            f"Complete on pullback or upon expiry on {em_r['expiry_date']} ({em_r['expiry_weeks']}w) if thesis remains intact",
                        ),
                        ch(
                            f"Siempre por debajo del techo de valoración ({max_p:.2f} $)",
                            f"Always below the valuation ceiling (${max_p:.2f})",
                        ),
                    ],
                    "status": "PENDING",
                })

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
                f"Cierre semanal confirmado por encima de {pyramid_level:.2f} $" if pyramid_level else "Continuación de tendencia alcista con apoyo limpio",
                f"Precio de entrada <= {max_p:.2f} $ y tesis 'reforzada' (alerta 0)",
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
                else ch("No añadir mientras exista alerta fundamental.", "Do not add while a fundamental alert is active.")
            ),
            "invalidation": ch(
                f"Cierre semanal bajo {tech_inv_lvl:.2f} $ o activación de alerta ≥ 2 en `deep check`.",
                f"Weekly close below ${tech_inv_lvl:.2f} or alert level >= 2 in `deep check`.",
            ),
        })
    scenarios.append({
        "name": ch("Superación del techo de valoración", "Valuation ceiling exceeded"),
        "trigger": ch(
            f"Precio supera el máximo aceptable de {max_p:.2f} $ sin revisión al alza en DEEP.",
            f"Price exceeds the ${max_p:.2f} maximum acceptable ceiling without an upward DEEP revision.",
        ),
        "action": ch(
            "Detener nuevas entradas y pasar a seguimiento de posición (solo seguimiento).",
            "Pause new entries and switch to monitor-only mode.",
        ),
        "invalidation": ch(
            "Nuevo análisis DEEP con resultados que eleve el rango de valor.",
            "Fresh DEEP analysis with new results raising the estimated value range.",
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
    strat_sma_lvl = te_raw.get("strategy_sma_level") or (te_raw.get("sma_50w") if strat_sma_w == 50 else te_raw.get("sma_40w"))
    wk_c = te_raw.get("weekly_close")
    below_strat_sma = te_raw.get("below_strategy_sma", bool(wk_c is not None and strat_sma_lvl is not None and wk_c < strat_sma_lvl))
    exit_2step = compute_exit_steps(te_raw, strat_id_cur, atr_pct=atr_pct, cfg=c)
    s1_step, s2_step = exit_2step["steps"][0], exit_2step["steps"][1]
    exit_plan = {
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
        "below_strategy_sma": below_strat_sma,
        "exit_split": exit_2step["split"],
        "exit_split_reason": exit_2step["split_reason"],
        "exit_steps": exit_2step["steps"],
        "guidance": (
            ch(
                f"Escalón 2 activado (fin de tendencia definitivo, {s2_step['share_pct']:.0%} restante): "
                "contrasta con la valoración en Seguimiento para cerrar la posición sobreextendida.",
                f"Step 2 triggered (confirmed trend break, remaining {s2_step['share_pct']:.0%}): "
                "cross-check valuation in Tracking to close the overextended position.",
            )
            if s2_step["triggered"]
            else (
                ch(
                    f"Escalón 1 activado (señal técnica previa, reducir {s1_step['share_pct']:.0%}): "
                    f"mantener el {s2_step['share_pct']:.0%} restante mientras respete el Escalón 2 ({s2_step['reference']}).",
                    f"Step 1 triggered (early technical signal, reduce {s1_step['share_pct']:.0%}): "
                    f"hold the remaining {s2_step['share_pct']:.0%} while Step 2 ({s2_step['reference']}) holds.",
                )
                if s1_step["triggered"]
                else (
                    ch(
                        f"Tendencia intacta: plan de salida en 2 escalones ({s1_step['share_pct']:.0%} / {s2_step['share_pct']:.0%}, {exit_2step['split_reason']}).",
                        f"Trend intact: 2-step exit plan ({s1_step['share_pct']:.0%} / {s2_step['share_pct']:.0%}, {exit_2step['split_reason']}).",
                    )
                )
            )
        ),
    }

    # Overall plan reliability
    tech_rel = profile.get("technical_reliability", "MEDIUM")
    if fundamental_blocked or tech_rel == "LOW":
        plan_rel = "LOW"
    elif tech_rel == "MEDIUM" or is_stressed or bool(imminent_events):
        plan_rel = "MEDIUM"
    else:
        plan_rel = "HIGH"

    return {
        "ticker": deep_ctx["ticker"],
        "cik": deep_ctx["cik"],
        "company_name": deep_ctx["company_name"],
        "analysis_date": profile["analysis_date"],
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
