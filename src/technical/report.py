"""Plain-Spanish Markdown report for `federales technical` (strict non-advice wording)."""
from typing import Any, Dict, List, Optional

from src import i18n
from src.labels import thesis_state_word

STATUS_ES = {
    "ENTER_INITIAL": "Entrada inicial disponible (escalonada)",
    "ENTER_PARTIAL": "Tramo adicional disponible",
    "WAIT_FOR_PULLBACK": "Esperar retroceso a soporte",
    "WAIT_FOR_BREAKOUT": "Esperar confirmación de ruptura",
    "MONITOR_ONLY": "Solo seguimiento",
    "NO_VALID_ENTRY": "Sin entrada válida bajo el techo de valoración",
    "PAUSE_FOR_EVENT": "Pausa por evento próximo",
    "REQUIRE_FUNDAMENTAL_REVIEW": "A la espera de revisión DEEP",
}

STATUS_EN = {
    "ENTER_INITIAL": "Initial entry available (staged)",
    "ENTER_PARTIAL": "Additional tranche available",
    "WAIT_FOR_PULLBACK": "Wait for pullback to support",
    "WAIT_FOR_BREAKOUT": "Wait for breakout confirmation",
    "MONITOR_ONLY": "Monitor only",
    "NO_VALID_ENTRY": "No valid entry below valuation ceiling",
    "PAUSE_FOR_EVENT": "Paused for upcoming event",
    "REQUIRE_FUNDAMENTAL_REVIEW": "Pending DEEP review",
}

ALIGN_ES = {
    "BELOW_ATTRACTIVE_RANGE": "Por debajo del rango atractivo (descuento fuerte)",
    "IN_ATTRACTIVE_RANGE": "Dentro del rango atractivo",
    "ACCEPTABLE_WITH_CAUTION": "Bajo el máximo aceptable (margen moderado)",
    "ABOVE_MAX_ACCEPTABLE_PRICE": "Por encima del precio máximo aceptable",
}

ALIGN_EN = {
    "BELOW_ATTRACTIVE_RANGE": "Below attractive range (deep discount)",
    "IN_ATTRACTIVE_RANGE": "Within attractive range",
    "ACCEPTABLE_WITH_CAUTION": "Below maximum acceptable price (moderate margin)",
    "ABOVE_MAX_ACCEPTABLE_PRICE": "Above maximum acceptable price",
}

REGIME_ES = {
    "STRONG_UPTREND": "Tendencia alcista fuerte",
    "UPTREND": "Tendencia alcista",
    "UPTREND_PULLBACK": "Retroceso en tendencia alcista",
    "RANGE": "Rango lateral",
    "DOWNTREND_RALLY": "Rebote en tendencia bajista",
    "DOWNTREND": "Tendencia bajista",
    "STRONG_DOWNTREND": "Tendencia bajista fuerte",
    "HIGH_VOLATILITY_UNCLEAR": "Alta volatilidad sin dirección clara",
    "INSUFFICIENT_DATA": "Sin confirmación semanal",
}

REGIME_EN = {
    "STRONG_UPTREND": "Strong uptrend",
    "UPTREND": "Uptrend",
    "UPTREND_PULLBACK": "Pullback in uptrend",
    "RANGE": "Sideways range",
    "DOWNTREND_RALLY": "Rally in downtrend",
    "DOWNTREND": "Downtrend",
    "STRONG_DOWNTREND": "Strong downtrend",
    "HIGH_VOLATILITY_UNCLEAR": "High volatility, unclear direction",
    "INSUFFICIENT_DATA": "Insufficient data",
}

EXT_ES = {
    "HIGHLY_EXTENDED": "Muy extendida al alza",
    "EXTENDED": "Extendida al alza",
    "NORMAL": "Normal",
    "OVERSOLD": "Sobreventa",
    "DEEPLY_OVERSOLD": "Sobreventa profunda",
    "INSUFFICIENT_DATA": "Sin dato",
}

EXT_EN = {
    "HIGHLY_EXTENDED": "Highly extended upward",
    "EXTENDED": "Extended upward",
    "NORMAL": "Normal",
    "OVERSOLD": "Oversold",
    "DEEPLY_OVERSOLD": "Deeply oversold",
    "INSUFFICIENT_DATA": "No data",
}


def status_label(code: Optional[str], lang: Optional[str] = None) -> str:
    k = str(code or "")
    table = STATUS_EN if i18n.active_lang(lang) == "en" else STATUS_ES
    return table.get(k, k or "—")


def align_label(code: Optional[str], lang: Optional[str] = None) -> str:
    k = str(code or "")
    table = ALIGN_EN if i18n.active_lang(lang) == "en" else ALIGN_ES
    return table.get(k, k or "—")


def regime_label(code: Optional[str], lang: Optional[str] = None) -> str:
    k = str(code or "")
    table = REGIME_EN if i18n.active_lang(lang) == "en" else REGIME_ES
    return table.get(k, k or "—")


def ext_label(code: Optional[str], lang: Optional[str] = None) -> str:
    k = str(code or "")
    table = EXT_EN if i18n.active_lang(lang) == "en" else EXT_ES
    return table.get(k, k or "—")


def _pct(v: Optional[float], dec: int = 1, signed: bool = False) -> str:
    if v is None:
        return "sin dato"
    fmt = f"{v * 100:+.{dec}f}" if signed else f"{v * 100:.{dec}f}"
    return fmt.replace(".", ",") + " %"


def _usd(v: Optional[float]) -> str:
    return f"{v:.2f}".replace(".", ",") + " $" if v is not None else "sin dato"


def _num(v: Optional[float], dec: int = 2) -> str:
    return f"{v:.{dec}f}".replace(".", ",") if v is not None else "sin dato"


def render_markdown(profile: Dict[str, Any], plan: Dict[str, Any],
                    commentary: Optional[Dict[str, Any]] = None) -> str:
    align = plan["price_valuation_alignment"]
    fc = plan["fundamental_context"]
    mc = plan["macro_context"]
    tr = profile["trend"]
    mo = profile["momentum"]
    vo = profile["volatility"]
    vol = profile["volume"]
    gap = profile["gap_risk"]
    rs = profile["relative_strength"]
    ms = profile["market_sensitivity"]
    dd = profile["drawdowns"]
    reg = profile["regime"]
    ext = profile["extension"]
    inv = plan["technical_invalidation"]

    L: List[str] = [
        f"# Plan técnico y de entrada — {plan['ticker']} ({plan['company_name']})",
        f"Fecha de corte: `{plan['analysis_date']}` · datos OHLCV al `{profile['market_data_as_of']}` "
        f"({profile['data_sources']['ohlcv']} / SPY: {profile['data_sources']['benchmark_spy']}) · "
        f"configuración técnica `{plan['config_version']}`.",
        "",
        f"> **Estado del plan:** **{STATUS_ES.get(plan['plan_status'], plan['plan_status'])}** · "
        f"Fiabilidad técnica: `{plan['technical_reliability']}` · Fiabilidad del plan: `{plan['plan_reliability']}`",
        "",
    ]

    if plan.get("required_reviews"):
        for r in plan["required_reviews"]:
            L.append(f"> **REVISIÓN OBLIGATORIA:** {r}")
        L.append("")

    L += [
        "## 1. Encaje entre precio, valoración DEEP y clima macro",
        "",
        "| Concepto | Valor | Lectura |",
        "|---|---:|---|",
        f"| Precio actual | **{_usd(align['current_price'])}** | {ALIGN_ES.get(align['status'], align['status'])} |",
        f"| Rango atractivo (DEEP) | {_usd(align['attractive_range']['low'])} – {_usd(align['attractive_range']['high'])} | De bajista a 80 % del valor ponderado |",
        f"| Precio máximo aceptable | **{_usd(align['maximum_acceptable_price'])}** | Distancia actual: {_pct(align['distance_to_max_pct'], 1, True)} |",
        f"| Rango de valor normal (DEEP) | {_usd(align['fair_value_range']['low'])} – {_usd(align['fair_value_range']['high'])} | Valor ponderado: {_usd(fc.get('weighted_value'))} (rent. implícita {_pct(fc.get('weighted_return'), 1)}) |",
        f"| Estado de la tesis (`deep check`) | **{thesis_state_word(fc['thesis_state'])}** (alerta {fc['alert_level']}) | {fc.get('alert_label') or '—'} |",
        f"| Clima macro (`src/macro`) | VIX {_num(mc.get('vix'), 1)} ({mc.get('vix_state')}) | Crédito: {mc.get('credit_state')} · aviso Macro nivel {mc.get('alert_level') or 0} de 3 |",
        f"| Límite vigente | {_usd(align.get('effective_ceiling', align['maximum_acceptable_price']))} | El menor entre el techo DEEP y el límite personal, si existe |",
        f"| Permisos de gestión | Promediar: `{'sí' if plan['allow_average_down'] else 'NO'}` | Piramidar: `{'sí' if plan['allow_pyramiding'] else 'NO'}` |",
        "",
        "## 2. Perfil técnico determinista",
        "",
        "| Bloque | Indicadores clave | Estado / lectura |",
        "|---|---|---|",
        f"| Régimen y tendencia | SMA20 {_usd(tr.get('sma20'))} · SMA50 {_usd(tr.get('sma50'))} · SMA200 {_usd(tr.get('sma200'))} | **{REGIME_ES.get(reg['value'], reg['value'])}** (fiabilidad {reg['reliability']}) |",
        f"| Extensión y momento | RSI-14 {_num(mo.get('rsi14'), 1)} · ADX-14 {_num(mo.get('adx14'), 1)} · dist. SMA20 {_num(ext.get('distance_sma20_atr'), 1)} ATR | **{EXT_ES.get(ext.get('extension_status'), ext.get('extension_status'))}** |",
        f"| Volatilidad y huecos | ATR-14 {_usd(vo.get('atr14'))} ({_pct(vo.get('atr14_pct'), 2)}) · Vol. 20d {_pct(vo.get('realized_volatility_20d'), 1)} · Gap p95 {_pct(gap.get('gap_abs_p95_252d'), 1)} | Compresión: `{profile['compression'].get('compression_status')}` · Expansión: `{profile['volatility_expansion'].get('expansion_status')}` |",
        f"| Volumen y liquidez | Vol. relativo {_num(vol.get('relative_volume'), 2)}× · Vol. diario mediano 20d {(_num((vol.get('dollar_volume_median20') or 0) / 1e6, 1) + ' M$') if vol.get('dollar_volume_median20') else 'sin dato'} | Ratio vol. al alza/baja 20d: {_num(vol.get('up_down_volume_ratio_20d'), 2)}× |",
        f"| Caídas (drawdown) | Caída desde máx. 52s {_pct(dd.get('drawdown_from_52w_high'), 1, True)} · Peor caída 3 años {_pct(dd.get('max_drawdown_3y'), 1, True)} | Rango 52s: {_usd(dd.get('low_52w'))} – {_usd(dd.get('high_52w'))} |",
        f"| Fuerza relativa vs S&P 500 | Exceso 3m {_pct(rs.get('excess_return_63d'), 1, True)} · 6m {_pct(rs.get('excess_return_126d'), 1, True)} · 12m {_pct(rs.get('excess_return_252d'), 1, True)} | `{rs.get('summary')}` |",
        f"| Sensibilidad al mercado (2a sem.) | Beta {_num(ms.get('beta_2y_weekly'), 2)} · Correlación {_num(ms.get('market_correlation_2y'), 2)} · Vol. residual {_pct(ms.get('residual_volatility_2y'), 1)} | `{ms.get('status')}` ({ms.get('beta_observations', 0)} semanas) |",
        "",
        "## 3. Zonas estructurales (soportes y resistencias)",
        "",
    ]

    if profile.get("zones_containing_price"):
        z = profile["zones_containing_price"][0]
        L.append(f"- **Precio actualmente dentro de zona:** {_usd(z['lower_bound'])} – {_usd(z['upper_bound'])} (fuerza `{z.get('strength')}`, {z.get('pivot_count')} pivotes, {z.get('confirmed_reactions')} reacciones confirmadas).")

    L.append("### Soportes cercanos")
    if profile.get("nearest_support_zones"):
        for i, z in enumerate(profile["nearest_support_zones"], start=1):
            ok_v = "bajo techo valoración" if z["upper_bound"] <= align["maximum_acceptable_price"] else "sobre techo valoración"
            L.append(
                f"- **Soporte {i}:** {_usd(z['lower_bound'])} – {_usd(z['upper_bound'])} "
                f"({_pct(z.get('distance_pct'), 1, True)}, {_num(z.get('distance_atr'), 1)} ATR) · "
                f"fuerza `{z.get('strength')}` ({z.get('pivot_count')} pivotes, {z.get('confirmed_reactions')} confirmadas) · *{ok_v}*"
            )
    else:
        L.append("- Sin zonas de soporte detectadas por debajo del precio actual.")

    L.append("")
    L.append("### Resistencias cercanas")
    if profile.get("nearest_resistance_zones"):
        for i, z in enumerate(profile["nearest_resistance_zones"], start=1):
            ok_v = "bajo techo valoración" if z["upper_bound"] <= align["maximum_acceptable_price"] else "sobre techo valoración"
            L.append(
                f"- **Resistencia {i}:** {_usd(z['lower_bound'])} – {_usd(z['upper_bound'])} "
                f"({_pct(z.get('distance_pct'), 1, True)}, {_num(z.get('distance_atr'), 1)} ATR) · "
                f"fuerza `{z.get('strength')}` ({z.get('pivot_count')} pivotes, {z.get('confirmed_reactions')} confirmadas) · *{ok_v}*"
            )
    else:
        L.append("- Sin zonas de resistencia cercanas por encima del precio actual.")

    if profile.get("confluence_zones"):
        L += ["", "**Confluencias técnicas:**"]
        for cf in profile["confluence_zones"]:
            refs = ", ".join(f"{r['reference']} ({_usd(r['level'])})" for r in cf["references"])
            L.append(f"- Zona {_usd(cf['lower_bound'])}–{_usd(cf['upper_bound'])} coincide con {refs}.")

    scheme = plan.get("tranche_scheme_pct") or ([0.34, 0.33, 0.33] if plan["stressed_regime"] else [0.50, 0.50])
    scheme_lbl = " / ".join(f"{w * 100:.0f} %" for w in scheme)
    L += [
        "",
        "## 4. Plan escalonado de tramos y piramidación",
        "",
        f"Reparto calculado en modo **{'prudente / riesgo elevado' if plan['stressed_regime'] else 'estándar'} ({scheme_lbl})** "
        f"(posición actual: {_pct(plan['current_position_pct'], 0)}, capacidad restante: {_pct(plan['remaining_capacity_pct'], 0)}).",
        "",
        "| Tramo | Tipo | % posición objetivo | Zona | Caducidad | Estado | Condiciones |",
        "|---|---|---:|---|---|---|---|",
    ]
    for t in plan["tranches"]:
        ztxt = f"{_usd(t['zone']['lower_bound'])}–{_usd(t['zone']['upper_bound'])}" if t.get("zone") else "Precio actual / libre"
        etxt = f"{t['expiry_date']} ({t['expiry_weeks']} sem)" if t.get("expiry_date") else "—"
        L.append(
            f"| `{t['id']}` | `{t['type']}` | {_pct(t['allocation_pct_of_target'], 1)} | {ztxt} | {etxt} | **{t['status']}** | "
            + "; ".join(t["conditions"]) + " |"
        )

    py = plan["pyramiding_plan"]
    L += [
        "",
        f"### Piramidación al alza — Estado: **`{py['status']}`**",
        f"- Compuertas: confirmación fundamental (`{'sí' if py['gates']['fundamental_confirmed'] else 'no'}`) · "
        f"confirmación técnica (`{'sí' if py['gates']['technical_confirmed'] else 'no'}`) · "
        f"bajo techo de valoración (`{'sí' if py['gates']['below_max_price'] else 'no'}`).",
    ]
    for cond in py["conditions"]:
        L.append(f"- {cond}")

    L += [
        "",
        "## 5. Invalidación técnica, referencias de riesgo e invalidación fundamental",
        "",
        f"- **Invalidación técnica (estructura, NO tesis):** {_usd(inv['level'])} — {inv['condition']}",
    ]
    for rs_item in inv["risk_stop_candidates"]:
        L.append(
            f"- **Referencia de riesgo ({rs_item['method']}):** {_usd(rs_item['level'])} "
            f"({_pct(rs_item['distance_pct'], 1, True)}) — {rs_item['note']}"
        )
    if inv.get("fundamental_invalidation_rules"):
        L.append("- **Reglas de invalidación fundamental (DEEP):**")
        for r in inv["fundamental_invalidation_rules"]:
            L.append(f"  - {r['description']} *(hoy: {r['status']})*")

    emp = plan.get("exit_monitoring_plan") or {}
    if emp:
        te_st_es = {
            "INTACT": "Tendencia intacta",
            "EARLY_WARNING": "Agotamiento / vigilancia estrecha",
            "TREND_BROKEN": "Fin de tendencia confirmado",
            "INSUFFICIENT_DATA": "Datos insuficientes",
        }.get(emp.get("trend_exit_status", ""), emp.get("trend_exit_status", ""))
        L += [
            "",
            "### Referencias técnicas de salida y fin de tendencia (Opción 2)",
            "",
            f"- **Estado de tendencia:** **{te_st_es}** — {emp.get('guidance', '')}",
            f"- **Cierre semanal:** {_usd(emp.get('weekly_close'))} ({emp.get('price_date') or '—'})",
            f"- **Soporte (contexto):** {_usd(emp.get('structural_support_level'))}",
        ]
        for step in emp["exit_steps"]:
            L.append(f"- **Escalón {step['step']}** ({_pct(step['share_pct'], 0)}): "
                     f"{step['reference']} · {_usd(step['trigger_level'])} · {step['status']}")
        for sig in emp.get("signals") or []:
            L.append(f"  - Señal activa: {sig}")

    L += ["", "## 6. Escenarios condicionales y avisos", ""]
    for sc in plan["scenarios"]:
        L.append(f"- **{sc['name']}:** Si *{sc['trigger']}* → {sc['action']} *(Invalidación: {sc['invalidation']})*")

    if plan.get("material_warnings"):
        L += ["", "**Avisos relevantes:**"]
        for w in plan["material_warnings"]:
            L.append(f"- {w}")

    if commentary:
        L += [
            "",
            "## 7. Lectura ejecutiva en español llano (LLM)",
            "",
            commentary["executive_summary"],
            "",
            "**Cómo ejecutar este plan con disciplina:**",
        ]
        for step in commentary.get("execution_guidance") or []:
            L.append(f"- {step}")
        L += [
            "",
            f"**Principal riesgo a vigilar:** {commentary['main_risk_to_watch']}",
            "",
            "*Capa narrativa opcional sobre cifras verificadas de Python; no altera precios, tramos ni bloqueos.*",
        ]

    L += [
        "",
        "*No es asesoramiento financiero. Este plan aplica exclusivamente las reglas cuantitativas y de valoración definidas por el usuario; la decisión final es siempre suya.*",
        "",
    ]
    return "\n".join(L)
