"""Plain-Spanish Markdown report for the deterministic market-climate snapshot (src/macro/)."""
from typing import Any, Dict, List, Optional


def _fmt_pct(v: Optional[float], dec: int = 2, signed: bool = False) -> str:
    if v is None:
        return "sin dato"
    fmt = f"{v:+.{dec}f}" if signed else f"{v:.{dec}f}"
    return fmt.replace(".", ",") + " %"


def _fmt_num(v: Optional[float], dec: int = 2, signed: bool = False) -> str:
    if v is None:
        return "sin dato"
    fmt = f"{v:+.{dec}f}" if signed else f"{v:.{dec}f}"
    return fmt.replace(".", ",")


def _fmt_pctl(stats: Dict[str, Any]) -> str:
    v = stats.get("percentile_hist")
    if v is None:
        return "—"
    lbl = f"p{int(round(v * 100))}"
    if stats.get("short_history"):
        span = stats.get("hist_years_span") or 0
        lbl += f" ({span:.0f}a*)"
    return lbl


def render_markdown(snap: Dict[str, Any]) -> str:
    if snap.get("complete") is False:
        missing = ", ".join(snap.get("incomplete_series", []))
        return f"# Macro · {snap['cutoff']}\n\nLectura incompleta ({missing}). Sin cambios automáticos.\n"
    r, c, cv, t = snap["rates"], snap["credit"], snap["curve"], snap["tactical"]
    alloc = snap["allocation"]
    internal = snap.get("internal_strategies") or {}

    L: List[str] = [
        f"# Contexto de mercado y estrategias — {snap['cutoff']}",
        f"Configuración macro `{snap['macro_config_version']}` · cálculo determinista en Python (precios de mercado, dirección de crédito y termómetro interno).",
        "",
    ]

    if t["alert_level"]:
        L += [f"> **Aviso Macro nivel {t['alert_level']} — {t['alert_label']}:** {t['note']}", ""]

    credit_badges: List[str] = []
    if c.get("direction") not in (None, "sin_dato", "estable"):
        credit_badges.append(c["direction"])
    if c.get("sharp_widening_1m"):
        credit_badges.append("salto rápido 1m")
    if c.get("sharp_widening_3m"):
        credit_badges.append("salto rápido 3m")
    credit_badge_txt = (" · " + " · ".join(credit_badges)) if credit_badges else ""

    us2y = r.get("us2y") or {}
    ccc = c.get("ccc_oas") or {}
    nfci = c.get("nfci") or {}
    qqq = t.get("qqq") or {}
    iwm = t.get("iwm") or {}

    sp_str = " / ".join(
        f"{int(round(float(h)))} %: {_fmt_num((r.get('strategy_spreads_vs_10y_pts') or {}).get(sid), 1)}"
        for sid, h in (r.get("strategy_hurdle_rates_pct") or {}).items()
    )
    hurdle_txt = f"primas vs 10A ({sp_str} pts)" if sp_str else f"prima sobre tasa ({r['hurdle_rate_pct']:.0f} %): {_fmt_num(r['spread_vs_hurdle_pts'], 2)} pts"

    has_short = any(
        (x or {}).get("short_history")
        for x in (us2y, r["us10y"], r["us10y_real"], c["hy_oas"], c["bbb_oas"], ccc, nfci, cv["curve_10y_2y"], t["vix"])
    )

    L += [
        "## 1. Semáforo de clima actual",
        "",
        "| Bloque | Indicador | Nivel actual | Fecha | Cambio 3m | Percentil hist. | Lectura |",
        "|---|---|---:|---|---:|---:|---|",
        f"| Coste dinero (corto) | Bono EE. UU. 2 años | {_fmt_pct(us2y.get('value'))} | {us2y.get('as_of') or '—'} | "
        f"{_fmt_pct(us2y.get('change_3m'), 2, True)} | {_fmt_pctl(us2y)} | tipos cortos **{r.get('us2y_level', 'sin_dato')}** ({r.get('us2y_trend_3m', 'sin_dato')}) |",
        f"| Coste dinero (largo) | Bono EE. UU. 10 años | {_fmt_pct(r['us10y']['value'])} | {r['us10y']['as_of'] or '—'} | "
        f"{_fmt_pct(r['us10y'].get('change_3m'), 2, True)} | {_fmt_pctl(r['us10y'])} | tipos **{r['level']}** ({r['trend_3m']}) |",
        f"| Coste dinero (real) | Tipo real 10 años (TIPS) | {_fmt_pct(r['us10y_real']['value'])} | {r['us10y_real']['as_of'] or '—'} | "
        f"{_fmt_pct(r['us10y_real'].get('change_3m'), 2, True)} | {_fmt_pctl(r['us10y_real'])} | {hurdle_txt} |",
        f"| Crédito | High Yield OAS | {_fmt_pct(c['hy_oas']['value'])} | {c['hy_oas']['as_of'] or '—'} | "
        f"{_fmt_pct(c['hy_oas'].get('change_3m'), 2, True)} | {_fmt_pctl(c['hy_oas'])} | **{c['state']}**{credit_badge_txt} |",
        f"| Crédito (tramo débil) | Crédito CCC y peor OAS | {_fmt_pct(ccc.get('value'))} | {ccc.get('as_of') or '—'} | "
        f"{_fmt_pct(ccc.get('change_3m'), 2, True)} | {_fmt_pctl(ccc)} | **{c.get('ccc_state', 'sin_dato')}**"
        + (" · salto rápido 3m" if c.get("ccc_sharp_widening_3m") else "") + " |",
        f"| Crédito (grado inv.) | BBB OAS | {_fmt_pct(c['bbb_oas']['value'])} | {c['bbb_oas']['as_of'] or '—'} | "
        f"{_fmt_pct(c['bbb_oas'].get('change_3m'), 2, True)} | {_fmt_pctl(c['bbb_oas'])} | referencia corporativa sólida |",
        f"| Acceso al crédito | NFCI Fed Chicago (semanal) | {_fmt_num(nfci.get('value'), 2, True)} | {nfci.get('as_of') or '—'} | "
        f"{_fmt_num(nfci.get('change_3m'), 2, True)} | {_fmt_pctl(nfci)} | condiciones **{c.get('nfci_state', 'sin_dato')}** (<0 acomodaticias) |",
        f"| Ciclo (contexto) | Curva 10A − 2A | {_fmt_pct(cv['curve_10y_2y']['value'], 2, True)} | {cv['curve_10y_2y']['as_of'] or '—'} | "
        f"{_fmt_pct(cv['curve_10y_2y'].get('change_3m'), 2, True)} | {_fmt_pctl(cv['curve_10y_2y'])} | {cv['state'].replace('_', ' ')} |",
        f"| Estrés táctico | VIX (y ratio VIX/VIX3M) | {_fmt_num(t['vix']['value'], 2)} ({_fmt_num(t['vix_to_vix3m'], 2)}×) | {t['vix']['as_of'] or '—'} | "
        f"{_fmt_num(t['vix'].get('change_3m'), 2, True)} | {_fmt_pctl(t['vix'])} | **{t['vix_state']}**"
        + (" · estrés inmediato" if t["vix_backwardation"] else "") + " |",
        f"| Mercado (Value/Gral.) | S&P 500 (SPY vs SMA200) | {_fmt_num(t['spy']['value'], 2)} $ (SMA200: {_fmt_num(t['spy_sma200'], 2)} $) | {t['spy']['as_of'] or '—'} | "
        f"{_fmt_num(t['spy'].get('change_3m'), 2, True)} $ | caída 52s: {_fmt_pct((t['spy_drawdown_52w'] or 0) * 100, 1, True) if t['spy_drawdown_52w'] is not None else '—'} | {t['spy_state'].replace('_', ' ')} |",
        f"| Mercado (Compounders) | Nasdaq-100 (QQQ vs SMA200) | {_fmt_num(qqq.get('value'), 2)} $ (SMA200: {_fmt_num(t.get('qqq_sma200'), 2)} $) | {qqq.get('as_of') or '—'} | "
        f"{_fmt_num(qqq.get('change_3m'), 2, True)} $ | caída 52s: {_fmt_pct((t['qqq_drawdown_52w'] or 0) * 100, 1, True) if t.get('qqq_drawdown_52w') is not None else '—'} | {(t.get('qqq_state') or 'sin_dato').replace('_', ' ')} |",
        f"| Mercado (Small Caps) | Russell 2000 (IWM vs SMA200) | {_fmt_num(iwm.get('value'), 2)} $ (SMA200: {_fmt_num(t.get('iwm_sma200'), 2)} $) | {iwm.get('as_of') or '—'} | "
        f"{_fmt_num(iwm.get('change_3m'), 2, True)} $ | caída 52s: {_fmt_pct((t['iwm_drawdown_52w'] or 0) * 100, 1, True) if t.get('iwm_drawdown_52w') is not None else '—'} | {(t.get('iwm_state') or 'sin_dato').replace('_', ' ')}"
        + (f" · IWM/SPY 3m {_fmt_pct(t['iwm_to_spy_3m'] * 100, 1, True)}" if t.get("iwm_to_spy_3m") is not None else "") + " |",
        "",
    ]

    if has_short:
        L += [
            "*\\* Ventana histórica corta (< 5 años, límite de licencia ICE BofA en FRED): el percentil solo compara contra esos años recientes y se irá ampliando con el histórico guardado localmente; el estado absoluto usa los umbrales fijos de `config/macro.json`.*",
            "",
        ]

    L += [
        "### Qué significa cada bloque hoy",
        "",
        f"- **Tipos de interés:** {r['implication']}",
        f"- **Crédito:** {c['implication']}",
        f"- **Curva de tipos:** {cv['note']}",
        f"- **Estrés y entrada táctica (`tecnica`):** {t['note']}",
        "",
        "## 2. Termómetro interno de oportunidades (Honey Money)",
        "",
    ]

    if internal:
        L += [
            "| Estrategia | Último corte | Supervivientes | Auto / Manual | Valoración med. Top-15 | Analizadas DEEP | Rent. implícita med. | Asimetría med. |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for sid, info in internal.items():
            dret = _fmt_pct(info["deep_weighted_return_median"] * 100, 1) if info.get("deep_weighted_return_median") is not None else "—"
            dasym = _fmt_pct(info["deep_asymmetry_median"] * 100, 0, True) if info.get("deep_asymmetry_median") is not None else "—"
            val_m = _fmt_num(info.get("selected_valuation_median"), 1) if info.get("selected_valuation_median") is not None else "—"
            sel_s = f"{info.get('selected_count', 0)} / {info.get('manual_eligible_count', 0)}"
            L.append(
                f"| `{sid}` ({info.get('strategy_version') or '?'}) | {info.get('data_cutoff') or '—'} | "
                f"{info.get('survivors') if info.get('survivors') is not None else '—'} | {sel_s} | {val_m} | "
                f"{info.get('deep_analysed', 0)} | {dret} | {dasym} |"
            )
        L.append("")
    else:
        L += ["Sin ejecuciones FAST/DEEP locales encontradas hasta la fecha de corte.", ""]

    L += [
        "## 3. Orientación suave para dinero nuevo (el usuario decide siempre)",
        "",
        "| Estrategia | Reparto base | Orientación actual | Cambio |",
        "|---|---:|---:|---:|",
    ]
    for sid, base_w in alloc["base_weights"].items():
        cur_w = alloc["suggested_weights"].get(sid, base_w)
        lbl = alloc["labels"].get(sid, sid)
        L.append(
            f"| {lbl} | {_fmt_pct(base_w * 100, 0)} | **{_fmt_pct(cur_w * 100, 0)}** | {_fmt_pct((cur_w - base_w) * 100, 0, True)} |"
        )
    L += ["", "**Motivos del ajuste:**", ""]
    for reason in alloc["reasons"]:
        L.append(f"- {reason}")
    L += [
        "",
        f"*{alloc['internal_note']}*",
        "",
        "## 4. Contexto ligero para DEEP y contrato para `tecnica`",
        "",
        f"- **Línea DEEP:** {snap['deep_context_line']}",
        f"- **Aviso Macro:** nivel {t['alert_level']}{' (' + t['alert_label'] + ')' if t['alert_label'] else ' (sin aviso)'}",
        "",
    ]

    comm = snap.get("llm_commentary")
    if isinstance(comm, dict) and comm.get("plain_reading"):
        L += [
            "## 5. Lectura integrada y contexto de actualidad (LLM)",
            "",
            comm["plain_reading"],
            "",
        ]
        events = comm.get("events_and_risks") or []
        if events:
            L += ["### Qué está pesando hoy (contexto de prensa, no señal mecánica)", ""]
            for ev in events:
                srcs = ev.get("sources") or []
                src_txt = (
                    " (" + "; ".join(f"{s['source']}, {s['date']}" for s in srcs) + ")"
                    if srcs else ""
                )
                L.append(f"- **{ev.get('event', '')}:** {ev.get('why_it_matters', '')}{src_txt}")
            L.append("")
        triggers = comm.get("scenario_triggers") or []
        if triggers:
            L += ["### Qué haría cambiar de escenario", ""]
            for tr in triggers:
                L.append(f"- {tr}")
            L.append("")
        if snap.get("news_count") is not None:
            L.append(f"*Titulares generales revisados (Finnhub): {snap['news_count']}.*")
            L.append("")

    L.append(
        "*No es asesoramiento financiero. Esta orientación aplica únicamente a decisiones de asignación de nuevo capital "
        "y nunca sustituye a las reglas de tesis de cada empresa en DEEP ni implica deshacer posiciones existentes.*"
    )
    return "\n".join(L) + "\n"
