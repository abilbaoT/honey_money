"""Markdown and interactive offline HTML (ECharts) reports for `federales study compare`."""
import html
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
ECHARTS_SRC = ROOT / "src" / "ui" / "static" / "vendor" / "echarts.min.js"

REASON_LABELS = {
    "deterioro_fast": "Deterioro FAST (< 75 / mandato)",
    "deterioro_calidad": "Deterioro calidad / mandato",
    "deterioro_calidad_2t": "Deterioro calidad / mandato (2T)",
    "caida_calidad_18": "Caída brusca de calidad (≥ 18 pts)",
    "sc_xconf_early": "Doble conf. ágil 1T (demanda + margen/caja)",
    "sc_fatal_survival": "Guarda solvencia / dilución / pista de caja",
    "deterioro_deep": "Deterioro DEEP (≥ 2 rojas)",
    "deterioro_deep_1rx1q": "Deterioro DEEP (1 roja × 1Q)",
    "deterioro_deep_1rx2q": "Deterioro DEEP (1 roja × 2Q)",
    "deterioro_deep_1rx3q": "Deterioro DEEP (1 roja × 3Q)",
    "dos_llaves_precio_40s": "Dos llaves (cara + < SMA40s)",
    "dos_llaves_precio_50s": "Dos llaves (cara + < SMA50s)",
    "dos_llaves_precio_100s": "Dos llaves (cara + < SMA100s)",
    "dos_llaves_2esc_30s_50s": "Sobreextensión 2 esc. (SMA 30s → 50s)",
    "dos_llaves_2esc_20s_40s": "Sobreextensión 2 esc. (SMA 20s → 40s)",
    "sobreext_esc1_30s": "Escalón 1 parcial (< SMA 30s)",
    "sobreext_esc1_20s": "Escalón 1 parcial (< SMA 20s)",
    "sin_precio": "Sin precio (> 8 sem.)",
    "desaparecida_estres": "Desaparecida (estrés)",
    "abierta_al_cierre": "Abierta al cierre",
}


def _pct(x: Optional[float], dec: int = 1, signed: bool = False) -> str:
    if x is None:
        return "—"
    v = x * 100.0
    fmt = f"{{:{'+' if signed else ''}.{dec}f}} %"
    return fmt.format(v).replace(".", ",")


def _num(x: Optional[float], dec: int = 2) -> str:
    if x is None:
        return "—"
    return f"{x:.{dec}f}".replace(".", ",")


def _rec_str(weeks: Optional[int]) -> str:
    if weeks is None:
        return "en curso"
    if weeks == 0:
        return "0 sem."
    months = weeks / 4.345
    return f"{weeks} sem. ({months:.0f} m)"


def _reasons_str(reasons: Dict[str, int]) -> str:
    if not reasons:
        return "—"
    parts = [f"{REASON_LABELS.get(k, k)}: {v}" for k, v in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))]
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# Markdown report
# ---------------------------------------------------------------------------

def guide_table(res: Dict[str, Any], lang: str) -> str:
    """Publish only aggregate policy results, never issuer histories or portfolio data."""
    meta = res["meta"]
    es = lang == "es"
    lines = [
        f"`{meta['study_id']} {meta['study_version']}` · {meta['start_date']} – {meta['end_date']} "
        f"· {meta['weeks']} {'viernes' if es else 'Fridays'}",
        "",
        ("Universo reconstruido con sesgo de supervivencia residual. Sin contraste documental 10-K."
         if es else "Reconstructed universe with residual survivorship bias. No documentary 10-K check."),
        "",
        ("| Estrategia | Puerta | CAGR A1 | CAGR A2 | Exposición A1 | Posiciones medias | Semanas solo efectivo |"
         if es else "| Strategy | Gate | A1 CAGR | A2 CAGR | A1 exposure | Mean positions | Cash-only weeks |"),
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for strategy in res["strategies"].values():
        for row in strategy["policy_by_threshold"].values():
            th = row["threshold"]
            if th == strategy["exit_policy"]["threshold"]:
                label = "Estudio" if es else "Study"
            elif th == row["automatic_threshold"]:
                label = "Automática" if es else "Automatic"
            else:
                continue
            figures = (f"{row['a1']['cagr']:.2%} | {row['a2']['cagr']:.2%} | {row['mean_exposure']:.1%} | "
                       f"{row['mean_positions']:.2f} | {row['cash_only_weeks']}")
            if es:
                figures = figures.replace(".", ",").replace("%", " %")
            lines.append(f"| {strategy['meta']['label']} | {label} ≥ {th} | {figures} |")
    return "\n".join(lines) + "\n"


def write_markdown(res: Dict[str, Any], path: Path) -> None:
    meta = res["meta"]
    p = meta["parameters"]
    cash_sym = p["cash_etf"]
    ths = [str(t) for t in p["thresholds"]]
    strats = res["strategies"]
    benches = res["benchmarks"]
    L: List[str] = []

    L.append("# Comparativa histórica de estrategias frente a índices\n")
    L.append(
        "> **Aviso legal y metodológico (sesgo dentro de muestra / sobreajuste):** esta herramienta no constituye "
        "asesoramiento financiero. Evalúa de forma estrictamente mecánica qué empresas cumplen los criterios configurados "
        "de cada estrategia sobre datos históricos.\n"
        ">\n"
        "> **Importante sobre la calibración histórica:** los pesos, filtros, reglas de deterioro (incluidas S2 2T / caída "
        "de calidad en Compounders y la regla ágil 1T en Small Caps) y los escalones técnicos de salida (`SMA 30s/50s` y "
        "`SMA 20s/40s`) se han ajustado sobre este mismo periodo 2012–2026. Por tanto, los retornos de este informe contienen "
        "necesariamente una parte de **sobreajuste dentro de muestra (*in-sample*)** y **no representan rentabilidades "
        "esperadas futuras**. Sirven para verificar coherencia económica y comportamiento relativo; la validación real fuera "
        "de muestra es el seguimiento vivo hacia adelante (`/track-record`).\n"
    )
    L.append(
        f"- **Periodo analizado:** `{meta['start_date']}` → `{meta['end_date']}` "
        f"(`{meta['weeks']}` cierres de viernes, `{_num(meta['years'], 2)}` años)\n"
        f"- **Reproducibilidad:** estudio `{meta['study_id']} v{meta['study_version']}` · "
        f"DEEP config `v{meta['deep_config_version']}` · Macro `v{meta['macro_config_version']}` · "
        f"commit `{meta['code_commit']}` · generado `{meta['generated_at']}`\n"
        f"- **Versiones de estrategias:** " + " · ".join(
            f"`{s['strategy_id']}` FAST `{s['strategy_version']}` / DEEP `{s['deep_version']}`"
            for s in strats.values()
        ) + "\n"
        f"- **Universo SEC escaneado:** `{meta['counts']['listed_with_prices']}` cotizadas con precio en Yahoo "
        f"(`{meta['counts']['listed_with_snaps']}` con historia XBRL válida) · "
        f"`{meta['counts']['delisted_scanned']}` desaparecidas/sin precio revisadas "
        f"(`{meta['counts']['delisted_with_snaps']}` con `EntityPublicFloat` en 10-K)\n"
        f"- **Reglas clave (desde `config/studies/strategy_comparison.json`):** "
        f"umbrales FAST `≥ {' / '.join(ths)}`, máx. `{p['max_new_per_week']}` entradas/semana, "
        f"tamaño `{_pct(p['position_size'], 0)}` (máx. `{p['max_positions']}` posiciones), "
        f"enfriamiento `{p['cooldown_weeks']}` semanas, "
        f"salida FAST `< {p['fast_combined_below']:g}`, DEEP `≥ {p['deep_critical_reds_from']}` rojas críticas, "
        f"efectivo A1 en `{cash_sym}` (sensibilidad `{p.get('cash_etf_alt') or '—'}`). "
        "La sobreextensión solo se aplica en las variantes que la tienen activa.\n"
        f"- **Separación historia vs futuro:** {meta['calibration_note']}\n"
    )

    # 0. Approved operating policy headline (calibrated rules per strategy + Macro bands)
    rec_c = res.get("recommended_combined") or {}
    rec_main = rec_c.get("policy_small80") or (next(iter(rec_c.values())) if rec_c else None)
    if rec_main or any(s.get("approved_policy") for s in strats.values()):
        L.append("\n## 1. Resumen ejecutivo — Política operativa aprobada (reglas calibradas)\n")
        L.append(
            "Combina las reglas vigentes de cada estrategia (`Value ≥ 85`, `Compounders ≥ 80` con S2 2T/ΔQ≥18 y salida "
            "técnica en 2 escalones `SMA 30s/50s`, `Small Caps ≥ 80` con veto 0 rojas en 3 letales, deterioro ágil 1T y "
            "salida técnica en 2 escalones `SMA 20s/40s`). Recuerda que estas reglas están calibradas sobre esta misma muestra.\n"
        )
        L.append(
            f"| Estrategia / Cartera | Umbral | A1 CAGR ({cash_sym}) | α vs SPY | α 12–18 | α 19–26 | A2 CAGR (SPY) | "
            "Max DD (A1) | Sharpe | 5a > SPY | Liquidez | PME (sin Top 3) | Estrés −50 % |"
        )
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for skey, s in strats.items():
            ap = s.get("approved_policy")
            if not ap:
                continue
            a1, a2, ops, pme, sv = ap["a1"], ap["a2"], ap["ops"], ap["pme"], ap["survivorship"]
            r5 = ((a1.get("rolling") or {}).get("SPY") or {}).get("5y", {}).get("beat_rate")
            p_spy = ((pme.get("benchmarks") or {}).get("SPY") or {}).get("pme")
            p_no3 = (((pme.get("top_k_excluded") or {}).get("benchmarks") or {}).get("SPY") or {}).get("pme")
            s50 = ((sv.get("stress") or {}).get("-50%") or {}).get("a1_cagr")
            L.append(
                f"| **{s['meta']['label']}** | ≥ {ap['threshold']} | **{_pct(a1['cagr'])}** | "
                f"{_pct(a1['alpha'].get('SPY'), 1, True)} | {_pct(ap.get('alpha_12_18'), 1, True)} | "
                f"{_pct(ap.get('alpha_19_26'), 1, True)} | {_pct(a2['cagr'])} | {_pct(a1['max_drawdown'])} | "
                f"{_num(a1['sharpe'])} | {_pct(r5, 0)} | {_pct(ops['avg_cash_pct'], 0)} | "
                f"{_num(p_spy)} ({_num(p_no3)}) | {_pct(s50)} |"
            )
        if rec_main:
            for vk, vlabel in (("macro_bands", "Combinada Bandas Macro"), ("fixed_40_40_20", "Combinada fija 40/40/20 %")):
                b1 = ((rec_main.get("modes") or {}).get("a1") or {}).get(vk)
                b2 = ((rec_main.get("modes") or {}).get("a2") or {}).get(vk)
                if not (b1 and b2):
                    continue
                m1, m2 = b1["metrics"], b2["metrics"]
                r5 = ((m1.get("rolling") or {}).get("SPY") or {}).get("5y", {}).get("beat_rate")
                L.append(
                    f"| **{vlabel}** | V85·C80·S80 | **{_pct(m1['cagr'])}** | "
                    f"{_pct(m1['alpha'].get('SPY'), 1, True)} | {_pct(b1.get('alpha_12_18'), 1, True)} | "
                    f"{_pct(b1.get('alpha_19_26'), 1, True)} | {_pct(m2['cagr'])} | {_pct(m1['max_drawdown'])} | "
                    f"{_num(m1['sharpe'])} | {_pct(r5, 0)} | — | — | — |"
                )

    # 1b. Executive snapshot (uniform Escalón 3 reference)
    L.append("\n### 1.2 Referencia uniforme por umbral (Escalón 3 · FAST + DEEP completo)\n")
    L.append(
        f"| Estrategia / Cartera | Umbral | A1 CAGR ({cash_sym}) | Alpha vs SPY | Alpha vs Ref. | A2 CAGR (SPY) | "
        "Max DD (A1) | Sharpe | Liquidez media | Posic. medias | Prueba B acierto vs SPY | Desaparecidas |"
    )
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for skey, s in strats.items():
        pb = s["meta"]["primary_benchmark"]
        for th in ths:
            e3 = s["thresholds"][th]["e3_deep_full"]
            a1, a2, ops, pme = e3["a1"], e3["a2"], e3["ops"], e3["pme"]
            b_spy = (pme.get("benchmarks") or {}).get("SPY") or {}
            L.append(
                f"| **{s['meta']['label']}** (ref. `{pb}`) | ≥ {th} | **{_pct(a1['cagr'])}** | "
                f"{_pct(a1['alpha'].get('SPY'), 1, True)} | {_pct(a1['alpha'].get(pb), 1, True)} | "
                f"{_pct(a2['cagr'])} | {_pct(a1['max_drawdown'])} | {_num(a1['sharpe'])} | "
                f"{_pct(ops['avg_cash_pct'], 0)} | {_num(ops['avg_positions'], 1)} | "
                f"{_pct(b_spy.get('hit_rate'), 0)} ({pme['n_trades']} ops) | {e3['survivorship']['primary_count']} |"
            )
    for th in ths:
        c_fix = res["combined"][th]["e3_deep_full"]["a1"]["fixed_40_40_20"]["metrics"]
        c_fix2 = res["combined"][th]["e3_deep_full"]["a2"]["fixed_40_40_20"]["metrics"]
        c_mac = res["combined"][th]["e3_deep_full"]["a1"]["macro_bands"]["metrics"]
        c_mac2 = res["combined"][th]["e3_deep_full"]["a2"]["macro_bands"]["metrics"]
        L.append(
            f"| **Combinada 40/40/20 %** | ≥ {th} | **{_pct(c_fix['cagr'])}** | "
            f"{_pct(c_fix['alpha'].get('SPY'), 1, True)} | {_pct(c_fix['alpha'].get('RSP'), 1, True)} (`RSP`) | "
            f"{_pct(c_fix2['cagr'])} | {_pct(c_fix['max_drawdown'])} | {_num(c_fix['sharpe'])} | — | — | — | — |"
        )
        L.append(
            f"| **Combinada Macro** (`src/macro/`) | ≥ {th} | **{_pct(c_mac['cagr'])}** | "
            f"{_pct(c_mac['alpha'].get('SPY'), 1, True)} | {_pct(c_mac['alpha'].get('RSP'), 1, True)} (`RSP`) | "
            f"{_pct(c_mac2['cagr'])} | {_pct(c_mac['max_drawdown'])} | {_num(c_mac['sharpe'])} | — | — | — | — |"
        )

    # 2. Benchmarks reference table
    L.append("\n## 2. Índices de referencia (rentabilidad total `Adj Close`, mismo periodo)\n")
    L.append("| Ticker | Descripción | CAGR | Retorno total | Volatilidad | Sharpe | Max DD | Recuperación | 2018 | 2020 | 2022 |")
    L.append("|---|---|---:|---:|---:|---:|---:|---|---:|---:|---:|")
    for bk, info in benches.items():
        m = info["metrics"]
        sy = m["stress_years"]
        L.append(
            f"| `{bk}` | {info['label']} | {_pct(m['cagr'])} | {_pct(m['total_return'], 0)} | "
            f"{_pct(m['volatility'])} | {_num(m['sharpe'])} | {_pct(m['max_drawdown'])} | "
            f"{_rec_str(m['mdd_recovery_weeks'])} | {_pct(sy.get('2018'), 1, True)} | "
            f"{_pct(sy.get('2020'), 1, True)} | {_pct(sy.get('2022'), 1, True)} |"
        )

    # 3. Value added by DEEP summary
    L.append("\n## 3. Aporte de la capa mecánica `DEEP --no-llm` (Escalón 1 → 2 → 3)\n")
    L.append(
        "Comparativa directa del diferencial de CAGR (Δ en puntos porcentuales anuales) y caída máxima "
        "al añadir el filtro de entrada (Escalón 2 vs 1) y la salida por deterioro (Escalón 3 vs 2).\n"
    )
    L.append(
        "| Estrategia | Umbral | A1: Solo FAST | A1: +DEEP ent. (Δ) | A1: +DEEP comp. (Δ vs E2) | "
        "A2: Solo FAST | A2: +DEEP ent. (Δ) | A2: +DEEP comp. (Δ vs E2) | Max DD E1 → E3 | Rechazos DEEP entrada |"
    )
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---|---:|")
    for skey, s in strats.items():
        for th in ths:
            e1 = s["thresholds"][th]["e1_fast"]
            e2 = s["thresholds"][th]["e2_deep_entry"]
            e3 = s["thresholds"][th]["e3_deep_full"]
            d12_a1 = e2["a1"]["cagr"] - e1["a1"]["cagr"]
            d23_a1 = e3["a1"]["cagr"] - e2["a1"]["cagr"]
            d12_a2 = e2["a2"]["cagr"] - e1["a2"]["cagr"]
            d23_a2 = e3["a2"]["cagr"] - e2["a2"]["cagr"]
            chk = e3["ops"]["deep_entry_checked"]
            rej = e3["ops"]["deep_entry_rejected"]
            rej_s = f"{rej}/{chk} ({rej / chk * 100:.0f} %)" if chk else "0/0"
            L.append(
                f"| {s['meta']['label']} | ≥ {th} | {_pct(e1['a1']['cagr'])} | "
                f"{_pct(e2['a1']['cagr'])} ({_pct(d12_a1, 1, True)}) | "
                f"{_pct(e3['a1']['cagr'])} ({_pct(d23_a1, 1, True)}) | "
                f"{_pct(e1['a2']['cagr'])} | "
                f"{_pct(e2['a2']['cagr'])} ({_pct(d12_a2, 1, True)}) | "
                f"{_pct(e3['a2']['cagr'])} ({_pct(d23_a2, 1, True)}) | "
                f"{_pct(e1['a1']['max_drawdown'])} → {_pct(e3['a1']['max_drawdown'])} | {rej_s} |"
            )

    # 4. Per-strategy detailed sections
    for idx_s, (skey, s) in enumerate(strats.items(), start=4):
        sm = s["meta"]
        bks = s["benchmarks"]
        pb = sm["primary_benchmark"]
        extras = sm.get("extra_benchmarks") or []
        L.append(
            f"\n## {idx_s}. {sm['label']} (`{s['strategy_id']}` FAST `{s['strategy_version']}` · DEEP `{s['deep_version']}`)\n"
        )
        L.append(
            f"Coste por operación: **`{_num(sm['cost_bps'] / 100, 2)} %`** · Calidad mínima: `{s['min_quality']}` · "
            f"Exponente calidad: `{_num(s['quality_exponent'], 2)}` · Referencias: " + ", ".join(f"`{b}`" for b in bks) + ".\n"
        )

        # Prueba A1 & A2
        alpha_cols = " | ".join(f"α vs {b}" for b in bks)
        alpha_sep = " | ".join("---:" for _ in bks)
        L.append(f"\n### {idx_s}.1 Prueba A1 — Cartera realista (efectivo en `{cash_sym}`)\n")
        L.append(f"| Umbral | Escalón | CAGR | {alpha_cols} | Volat. | Sharpe | Sortino | Max DD | Recuperación | 2018 | 2020 | 2022 |")
        L.append(f"|---:|---|---:|{alpha_sep}|---:|---:|---:|---:|---|---:|---:|---:|")
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                m = eb["a1"]
                ac = " | ".join(_pct(m["alpha"].get(b), 1, True) for b in bks)
                sy = m["stress_years"]
                L.append(
                    f"| ≥ {th} | {eb['label']} | **{_pct(m['cagr'])}** | {ac} | {_pct(m['volatility'])} | "
                    f"{_num(m['sharpe'])} | {_num(m['sortino'])} | {_pct(m['max_drawdown'])} | "
                    f"{_rec_str(m['mdd_recovery_weeks'])} | {_pct(sy.get('2018'), 1, True)} | "
                    f"{_pct(sy.get('2020'), 1, True)} | {_pct(sy.get('2022'), 1, True)} |"
                )

        L.append(f"\n### {idx_s}.2 Prueba A2 — Cartera sin arrastre de liquidez (efectivo en `SPY`)\n")
        L.append(f"| Umbral | Escalón | CAGR | {alpha_cols} | Volat. | Sharpe | Sortino | Max DD | Recuperación | 2018 | 2020 | 2022 |")
        L.append(f"|---:|---|---:|{alpha_sep}|---:|---:|---:|---:|---|---:|---:|---:|")
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                m = eb["a2"]
                ac = " | ".join(_pct(m["alpha"].get(b), 1, True) for b in bks)
                sy = m["stress_years"]
                L.append(
                    f"| ≥ {th} | {eb['label']} | **{_pct(m['cagr'])}** | {ac} | {_pct(m['volatility'])} | "
                    f"{_num(m['sharpe'])} | {_num(m['sortino'])} | {_pct(m['max_drawdown'])} | "
                    f"{_rec_str(m['mdd_recovery_weeks'])} | {_pct(sy.get('2018'), 1, True)} | "
                    f"{_pct(sy.get('2020'), 1, True)} | {_pct(sy.get('2022'), 1, True)} |"
                )

        # Rolling windows consistency (A1 and A2)
        L.append(f"\n### {idx_s}.3 Consistencia (ventanas móviles de 3 y 5 años batiendo a índices, A1 / A2)\n")
        r_hdr = " | ".join(f"3a vs {b} | 5a vs {b}" for b in bks)
        r_sep = " | ".join("---: | ---:" for _ in bks)
        L.append(f"| Umbral | Escalón | {r_hdr} |")
        L.append(f"|---:|---|{r_sep}|")
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                cells = []
                for b in bks:
                    r3_1 = ((eb["a1"]["rolling"].get(b) or {}).get("3y") or {}).get("beat_rate")
                    r3_2 = ((eb["a2"]["rolling"].get(b) or {}).get("3y") or {}).get("beat_rate")
                    r5_1 = ((eb["a1"]["rolling"].get(b) or {}).get("5y") or {}).get("beat_rate")
                    r5_2 = ((eb["a2"]["rolling"].get(b) or {}).get("5y") or {}).get("beat_rate")
                    cells.append(f"{_pct(r3_1, 0)} / {_pct(r3_2, 0)} | {_pct(r5_1, 0)} / {_pct(r5_2, 0)}")
                L.append(f"| ≥ {th} | {eb['label']} | {' | '.join(cells)} |")

        # Operational realism
        L.append(f"\n### {idx_s}.4 Operativa real y motivos de salida\n")
        L.append("| Umbral | Escalón | Posic. medias | Liquidez media | Sem. vacía / llena | Entradas / Salidas año | Rotación anual | Estancia med. / mediana | Desglose salidas |")
        L.append("|---:|---|---:|---:|---:|---:|---:|---:|---|")
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                o = eb["ops"]
                L.append(
                    f"| ≥ {th} | {eb['label']} | {_num(o['avg_positions'], 1)} | {_pct(o['avg_cash_pct'], 1)} | "
                    f"{_pct(o['pct_weeks_empty'], 0)} / {_pct(o['pct_weeks_full'], 0)} | "
                    f"{_num(o['buys_per_year'], 1)} / {_num(o['sells_per_year'], 1)} | {_pct(o['annual_turnover'], 0)} | "
                    f"{_num(o['avg_hold_weeks'] / 52, 1)}a / {_num(o['median_hold_weeks'] / 52, 1)}a | "
                    f"{_reasons_str(o['exit_reasons'])} |"
                )

        # Prueba B (PME) & Top-3 dependency
        L.append(f"\n### {idx_s}.5 Prueba B — «Mismo dólar, misma fecha» (PME por operación) y dependencia Top-3\n")
        L.append(
            f"| Umbral | Escalón | Ops (emp.) | Ret. medio / mediano | Acierto vs SPY | Exceso medio / med. vs SPY | "
            f"PME vs SPY (α anual) | Acierto vs `{pb}` | PME vs `{pb}` | Sin Top-3 emp.: exc. med. vs SPY (PME) | Top-3 excluidas |"
        )
        L.append("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                pm = eb["pme"]
                if pm["n_trades"] == 0:
                    L.append(f"| ≥ {th} | {eb['label']} | 0 (0) | — | — | — | — | — | — | — | — |")
                    continue
                bs = pm["benchmarks"].get("SPY") or {}
                bp = pm["benchmarks"].get(pb) or {}
                tk = pm.get("top_k_excluded") or {}
                tk_s = (tk.get("benchmarks") or {}).get("SPY") or {}
                dropped = ", ".join(f"`{x['ticker']}` ({_pct(x['sum_ret'], 0, True)})" for x in (tk.get("dropped") or []))
                L.append(
                    f"| ≥ {th} | {eb['label']} | {pm['n_trades']} ({pm['unique_companies']}) | "
                    f"{_pct(pm['mean_return'], 1, True)} / {_pct(pm['median_return'], 1, True)} | "
                    f"{_pct(bs.get('hit_rate'), 0)} | "
                    f"{_pct(bs.get('mean_excess'), 1, True)} / {_pct(bs.get('median_excess'), 1, True)} | "
                    f"{_num(bs.get('pme'))} ({_pct(bs.get('annualized_excess_pme'), 1, True)}) | "
                    f"{_pct(bp.get('hit_rate'), 0)} | {_num(bp.get('pme'))} | "
                    f"{_pct(tk_s.get('mean_excess'), 1, True)} ({_num(tk_s.get('pme'))}) | {dropped or '—'} |"
                )

        # Fixed horizon controls (1, 3, 5 years)
        L.append(f"\n### {idx_s}.6 Línea base de control: mantener exactamente 1, 3 y 5 años (sin regla de salida)\n")
        L.append(
            f"| Umbral | Escalón | Horizonte | Ops cerradas | Ret. medio (CAGR eq.) | Ret. mediano | "
            f"Acierto vs SPY | Exceso medio / med. vs SPY | PME vs SPY | PME vs `{pb}` |"
        )
        L.append("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for th in ths:
            for eid in ("e1_fast", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                for hk in ("1y", "3y", "5y"):
                    fb = eb["fixed_horizons"].get(hk) or {"n_trades": 0}
                    if fb["n_trades"] == 0:
                        L.append(f"| ≥ {th} | {eb['label']} | {hk} | 0 | — | — | — | — | — | — |")
                        continue
                    bs = fb["benchmarks"].get("SPY") or {}
                    bp = fb["benchmarks"].get(pb) or {}
                    L.append(
                        f"| ≥ {th} | {eb['label']} | {hk} | {fb['n_trades']} | "
                        f"{_pct(fb['mean_return'], 1, True)} ({_pct(fb.get('cagr_of_mean'))}) | "
                        f"{_pct(fb['median_return'], 1, True)} | {_pct(bs.get('hit_rate'), 0)} | "
                        f"{_pct(bs.get('mean_excess'), 1, True)} / {_pct(bs.get('median_excess'), 1, True)} | "
                        f"{_num(bs.get('pme'))} | {_num(bp.get('pme'))} |"
                    )

        # Sensitivities
        L.append(f"\n### {idx_s}.7 Pruebas de sensibilidad (A1)\n")
        L.append(
            f"| Umbral | Escalón | Base (val < {int(p['valuation_expensive_below'])}, {cash_sym}) | "
            f"val < {int(p['valuation_expensive_sensitivity'])} | "
            f"Recorte > {int(p['trim_trigger']*100)}%→{int(p['trim_target']*100)}% | "
            f"Efectivo `{p.get('cash_etf_alt') or '—'}` | Salida calidad/mandato (vs `< 75`) |"
        )
        L.append("|---:|---|---:|---:|---:|---:|---:|")
        vk = f"val_lt_{int(p['valuation_expensive_sensitivity'])}"
        ck = f"cash_{(p.get('cash_etf_alt') or '').lower()}"
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                ss = eb["sensitivities"]
                base_c = eb["a1"]["cagr"]
                v25 = ss.get(vk)
                tr = ss.get("trim_15_to_10")
                sh = ss.get(ck)
                qm = ss.get("exit_quality_mandate")
                L.append(
                    f"| ≥ {th} | {eb['label']} | {_pct(base_c)} (DD {_pct(eb['a1']['max_drawdown'])}) | "
                    f"{_pct(v25['cagr']) if v25 else '—'} | "
                    f"{(_pct(tr['cagr']) + ' (DD ' + _pct(tr['max_drawdown']) + ', ' + str(tr['total_trims']) + ' rec.)') if tr else '—'} | "
                    f"{_pct(sh['cagr']) if sh else '—'} | "
                    f"{(_pct(qm['cagr']) + ' · A2 ' + _pct(qm['cagr_a2'])) if qm else 'n/a (usa DEEP)'} |"
                )

        # Survivorship stress test
        L.append(f"\n### {idx_s}.8 Control de sesgo y test de estrés de supervivencia (`EntityPublicFloat`)\n")
        L.append(
            "| Umbral | Escalón | Desap. Set 1 (sanas / det. / s.d.) | Set 2 (solo cal.+DEEP) | "
            "A1 base | A1 estrés 0 % | A1 estrés −50 % | A1 estrés −100 % | "
            "B PME vs SPY: base / 0 % / −50 % / −100 % |"
        )
        L.append("|---:|---|---:|---:|---:|---:|---:|---:|---|")
        for th in ths:
            for eid in ("e1_fast", "e2_deep_entry", "e3_deep_full"):
                eb = s["thresholds"][th][eid]
                sv = eb["survivorship"]
                st = sv["stress"]
                b_base = ((eb["pme"].get("benchmarks") or {}).get("SPY") or {}).get("pme")
                b0 = ((st.get("0%") or {}).get("b_spy") or {}).get("pme")
                b50 = ((st.get("-50%") or {}).get("b_spy") or {}).get("pme")
                b100 = ((st.get("-100%") or {}).get("b_spy") or {}).get("pme")
                L.append(
                    f"| ≥ {th} | {eb['label']} | "
                    f"{sv['primary_count']} ({sv['primary_healthy_proxy']}/{sv['primary_distressed_proxy']}/{sv['primary_unknown_proxy']}) | "
                    f"{sv['quality_only_count']} | "
                    f"{_pct(eb['a1']['cagr'])} | "
                    f"{_pct((st.get('0%') or {}).get('a1_cagr'))} | "
                    f"{_pct((st.get('-50%') or {}).get('a1_cagr'))} | "
                    f"{_pct((st.get('-100%') or {}).get('a1_cagr'))} | "
                    f"{_num(b_base)} / {_num(b0)} / {_num(b50)} / {_num(b100)} |"
                )

        # Calendar years table (Escalón 3)
        yrs = sorted(s["thresholds"][ths[0]]["e3_deep_full"]["a1"]["calendar_years"])
        L.append(f"\n### {idx_s}.9 Rentabilidad por año natural (Escalón 3 · A1 vs índices)\n")
        th_hdr = "".join(f" E3 ≥ {t} (A1) |" for t in ths)
        th_sep = "".join(" ---: |" for _ in ths)
        extra_hdr = "".join(f" `{e}` |" for e in extras)
        extra_sep = "".join(" ---: |" for _ in extras)
        L.append(f"| Año |{th_hdr} `SPY` | `RSP` | `{pb}` |{extra_hdr}")
        L.append(f"|---:|{th_sep}---:|---:|---:|{extra_sep}")
        for y in yrs:
            th_c = "".join(
                f" {_pct(s['thresholds'].get(t, {}).get('e3_deep_full', {}).get('a1', {}).get('calendar_years', {}).get(y), 1, True)} |"
                for t in ths
            )
            vspy = benches.get("SPY", {}).get("metrics", {}).get("calendar_years", {}).get(y)
            vrsp = benches.get("RSP", {}).get("metrics", {}).get("calendar_years", {}).get(y)
            vpb = benches.get(pb, {}).get("metrics", {}).get("calendar_years", {}).get(y)
            ex_c = "".join(
                f" {_pct(benches.get(e, {}).get('metrics', {}).get('calendar_years', {}).get(y), 1, True)} |"
                for e in extras
            )
            tag_y = f"**{y}**" if y in ("2018", "2020", "2022") else y
            L.append(
                f"| {tag_y} |{th_c} "
                f"{_pct(vspy, 1, True)} | {_pct(vrsp, 1, True)} | {_pct(vpb, 1, True)} |{ex_c}"
            )

        # Exit-rule comparison matrix (vProf + SMA 40/50/100s)
        em_dict = s.get("exit_matrix") or {}
        if em_dict:
            L.append(f"\n### {idx_s}.10 Comparativa de reglas de salida (`vProf` entre rentables + SMA 40/50/100s)\n")
            for th_k, rows_em in em_dict.items():
                L.append(f"\n**Umbral `combined ≥ {th_k}`**\n")
                L.append(
                    f"| Regla | A1 CAGR | α SPY | α `{pb}` | α 12–18 | α 19–26 | A2 CAGR | Max DD | Sharpe | Liq. | Ops | PME SPY (sin T3) | Acierto sal. 36m | Dos llaves 12m (n) |"
                )
                L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
                for rw in rows_em:
                    pe36 = rw.get("post_exit_36m_all") or {}
                    pe12o = rw.get("post_exit_12m_overext") or {}
                    ov_s = f"{_pct(pe12o.get('good_pct'), 0)} ({pe12o.get('n', 0)})" if pe12o.get("n") else "0"
                    L.append(
                        f"| {rw['label']} | **{_pct(rw['a1_cagr'])}** | {_pct(rw['a1_alpha_spy'], 1, True)} | "
                        f"{_pct(rw['a1_alpha_primary'], 1, True)} | {_pct(rw.get('a1_alpha_12_18'), 1, True)} | "
                        f"{_pct(rw.get('a1_alpha_19_26'), 1, True)} | {_pct(rw['a2_cagr'])} | "
                        f"{_pct(rw['a1_max_dd'])} | {_num(rw['a1_sharpe'])} | {_pct(rw['avg_cash_pct'], 0)} | "
                        f"{rw['n_trades']} | {_num(rw.get('pme_spy'))} ({_num(rw.get('pme_spy_no_top3'))}) | "
                        f"{_pct(pe36.get('good_pct'), 0)} ({pe36.get('n', 0)}) | {ov_s} |"
                    )

    # 5. Combined 3-strategy portfolio
    macro = res["macro"]
    L.append("\n## 7. Cartera combinada (3 estrategias): pesos fijos vs `src/macro/`\n")
    L.append(
        f"Rebalanceo mensual con coste de **`{_num(p['rebalance_cost_bps'] / 100, 2)} %`** sobre el volumen rotado. "
        f"Macro `v{macro['version']}` evaluado *point-in-time* en `{macro['months_evaluated']}` meses "
        f"(`{macro['months_with_oas']}` meses con diferenciales de crédito ICE BofA `HY`/`BBB`/`CCC` activos, "
        f"desde `2023-12-04`).\n"
    )
    avg_all = macro.get("avg_weights_all") or {}
    avg_sub = macro.get("avg_weights_full_subperiod") or {}
    L.append(
        "- **Pesos medios Macro (2012–2026):** "
        + " · ".join(f"{k}: `{_pct(v, 1)}`" for k, v in avg_all.items()) + "\n"
    )
    if avg_sub:
        L.append(
            f"- **Pesos medios Macro (`{p['macro_full_subperiod_start']}` → fin, con OAS completo):** "
            + " · ".join(f"{k}: `{_pct(v, 1)}`" for k, v in avg_sub.items()) + "\n"
        )

    L.append("\n### 7.1 Periodo completo (`2012–2026`)\n")
    L.append("| Umbral | Escalón | Modalidad | Variante | CAGR | α vs SPY | α vs RSP | Volat. | Sharpe | Sortino | Max DD | 2018 | 2020 | 2022 | 5a > SPY |")
    L.append("|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for th in ths:
        for eid, elbl in (("e1_fast", "E1 FAST"), ("e2_deep_entry", "E2 +DEEP ent."), ("e3_deep_full", "E3 +DEEP comp.")):
            for mode, mlbl in (("a1", f"A1 ({cash_sym})"), ("a2", "A2 (SPY)")):
                vdict = res["combined"][th][eid][mode]
                for vk in ("fixed_40_40_20", "equal_33_33_33", "macro_bands"):
                    vb = vdict[vk]
                    m = vb["metrics"]
                    sy = m["stress_years"]
                    r5 = ((m["rolling"].get("SPY") or {}).get("5y") or {}).get("beat_rate")
                    L.append(
                        f"| ≥ {th} | {elbl} | {mlbl} | {vb['label']} | **{_pct(m['cagr'])}** | "
                        f"{_pct(m['alpha'].get('SPY'), 1, True)} | {_pct(m['alpha'].get('RSP'), 1, True)} | "
                        f"{_pct(m['volatility'])} | {_num(m['sharpe'])} | {_num(m['sortino'])} | "
                        f"{_pct(m['max_drawdown'])} | {_pct(sy.get('2018'), 1, True)} | "
                        f"{_pct(sy.get('2020'), 1, True)} | {_pct(sy.get('2022'), 1, True)} | {_pct(r5, 0)} |"
                    )

    L.append(f"\n### 7.2 Subperiodo con Macro completo (`{p['macro_full_subperiod_start']}` → `{meta['end_date']}`, con `HY`/`BBB`/`CCC OAS`)\n")
    spy_sub = (benches.get("SPY") or {}).get("subperiod_2024_plus") or {}
    rsp_sub = (benches.get("RSP") or {}).get("subperiod_2024_plus") or {}
    L.append(
        f"Referencias en el subperiodo: `SPY` CAGR `{_pct(spy_sub.get('cagr'))}` (DD `{_pct(spy_sub.get('max_drawdown'))}`) · "
        f"`RSP` CAGR `{_pct(rsp_sub.get('cagr'))}` (DD `{_pct(rsp_sub.get('max_drawdown'))}`).\n"
    )
    L.append("| Umbral | Modalidad | Variante (Escalón 3) | CAGR | Retorno total | α vs SPY | α vs RSP | Max DD | Sharpe |")
    L.append("|---:|---|---|---:|---:|---:|---:|---:|---:|")
    for th in ths:
        for mode, mlbl in (("a1", f"A1 ({cash_sym})"), ("a2", "A2 (SPY)")):
            vdict = res["combined"][th]["e3_deep_full"][mode]
            for vk in ("fixed_40_40_20", "equal_33_33_33", "macro_bands"):
                sm_b = vdict[vk].get("subperiod_2024_plus")
                if not sm_b:
                    continue
                L.append(
                    f"| ≥ {th} | {mlbl} | {vdict[vk]['label']} | **{_pct(sm_b['cagr'])}** | "
                    f"{_pct(sm_b['total_return'], 1, True)} | {_pct(sm_b['alpha'].get('SPY'), 1, True)} | "
                    f"{_pct(sm_b['alpha'].get('RSP'), 1, True)} | {_pct(sm_b['max_drawdown'])} | {_num(sm_b['sharpe'])} |"
                )

    L.append("\n### 7.3 Cobertura histórica real de las series Macro\n")
    L.append("| Serie | Observaciones | Desde | Hasta |")
    L.append("|---|---:|---|---|")
    for sk, cv in sorted(macro["coverage"].items()):
        L.append(f"| `{sk}` | {cv['rows']} | {cv['start'] or '—'} | {cv['end'] or '—'} |")

    # Recommended operating-policy combined portfolios (per-strategy configured threshold & exit rule)
    rec_c = res.get("recommended_combined") or {}
    if rec_c:
        L.append("\n### 7.4 Cartera combinada con políticas operativas específicas por estrategia\n")
        L.append("| Configuración | Modalidad | Variante | CAGR | α vs SPY | α 12–18 | α 19–26 | Max DD | Sharpe | 5a > SPY |")
        L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for cfg_k, blk in rec_c.items():
            th_lbl = ", ".join(f"{k}≥{v}" for k, v in blk["thresholds"].items())
            for mode, mlbl in (("a1", f"A1 ({cash_sym})"), ("a2", "A2 (SPY)")):
                for vk in ("fixed_40_40_20", "equal_33_33_33", "macro_bands"):
                    vb = blk["modes"][mode][vk]
                    m = vb["metrics"]
                    r5 = ((m["rolling"].get("SPY") or {}).get("5y") or {}).get("beat_rate")
                    L.append(
                        f"| `{th_lbl}` | {mlbl} | {vb['label']} | **{_pct(m['cagr'])}** | "
                        f"{_pct(m['alpha'].get('SPY'), 1, True)} | {_pct(vb.get('alpha_12_18'), 1, True)} | "
                        f"{_pct(vb.get('alpha_19_26'), 1, True)} | {_pct(m['max_drawdown'])} | "
                        f"{_num(m['sharpe'])} | {_pct(r5, 0)} |"
                    )

    # 8. Transparency: excluded signals in DEEP --no-llm
    L.append("\n## 8. Señales excluidas o parciales en `DEEP --no-llm`\n")
    L.append("| Señal | Impacto | Estrategias | Motivo |")
    L.append("|---|---|---|---|")
    sev_lbl = {"warning": "Aviso (no altera `< 2` rojas críticas)",
               "critical_partial": "Crítica parcial", "strength_partial": "Fortaleza parcial"}
    for ex in meta.get("excluded_signals") or []:
        L.append(
            f"| `{ex['signal']}` | {sev_lbl.get(ex['severity'], ex['severity'])} | "
            f"{', '.join(f'`{x}`' for x in ex['strategies'])} | {ex['reason']} |"
        )

    # 9. Appendix: Delisted candidates register
    app_th = "85" if "85" in ths else ths[-1]
    L.append(f"\n## 9. Anexo: Registro de empresas desaparecidas sin precio en Yahoo (Set 1, `combined ≥ {app_th}`)\n")
    L.append(
        "Detectadas en `companyfacts.zip` estimando su capitalización con `dei:EntityPublicFloat` del 10-K. "
        "«Estado final» es una aproximación sobre su último ejercicio presentado (`sana`: EBIT > 0 y deuda neta ≤ 3× EBIT, "
        "indicativo de OPA/fusión; `deteriorada`: pérdidas o apalancamiento alto).\n"
    )
    for skey, s in strats.items():
        lst = s["thresholds"][app_th]["e1_fast"]["survivorship"]["primary_list"]
        L.append(f"\n### {s['meta']['label']} ({len(lst)} empresas únicas `≥ {app_th}`)\n")
        if not lst:
            L.append("_Ninguna empresa sin precio en Yahoo alcanzó los criterios en este periodo._\n")
            continue
        L.append("| CIK | Nombre | Fecha 10-K | Último inf. | Float (M USD) | Cal. | Val. | Comb. | DEEP rojas/fort. | Pasa DEEP | Estado final |")
        L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---|---|")
        for d in lst:
            hl = "sana (proxy OPA)" if d["last_healthy"] is True else "deteriorada" if d["last_healthy"] is False else "s.d."
            pdp = "Sí" if d["deep_passed"] else "No"
            L.append(
                f"| `{d['cik']}` | {d['name'][:48]} | {d['entry_date']} | {d['last_filed']} | "
                f"{d['public_float_usd'] / 1e6:,.0f}".replace(",", ".") + f" | {_num(d['quality'], 1)} | {_num(d['valuation'], 1)} | "
                f"{_num(d['combined'], 1)} | {d['deep_critical_reds']} / {d['deep_strengths_met']} | {pdp} | {hl} |"
            )

    path.write_text("\n".join(L) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Interactive standalone HTML report with local ECharts
# ---------------------------------------------------------------------------

def write_html(res: Dict[str, Any], path: Path) -> None:
    if ECHARTS_SRC.is_file():
        dst = path.parent / "echarts.min.js"
        if not dst.is_file() or dst.stat().st_size != ECHARTS_SRC.stat().st_size:
            shutil.copy2(ECHARTS_SRC, dst)
        echarts_tag = '<script src="echarts.min.js"></script>'
    else:
        echarts_tag = '<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>'

    meta = res["meta"]
    title = html.escape(f"Comparativa histórica de estrategias ({meta['start_date'][:4]}–{meta['end_date'][:4]})")
    # Build slimmed JSON payload for the interactive viewer (avoid shipping unused deep sample duplicates)
    payload = {
        "meta": meta,
        "fridays": res["fridays"],
        "benchmarks": res["benchmarks"],
        "benchmark_series": res["benchmark_series"],
        "strategies": res["strategies"],
        "combined": res["combined"],
        "macro": res["macro"],
    }
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    doc = f"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
{echarts_tag}
<style>
  :root {{
    --bg:#0f141b; --card:#161d27; --card2:#1c2532; --border:#283447;
    --text:#e6edf5; --muted:#93a4ba; --accent:#4da3ff; --green:#2ecc71;
    --red:#ff6b6b; --amber:#f5b041; --purple:#a78bfa; --teal:#2dd4bf;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
  header {{ padding:22px 28px; background:linear-gradient(135deg,#131b26,#1a2637); border-bottom:1px solid var(--border); }}
  h1 {{ margin:0 0 6px; font-size:1.55rem; }}
  h2 {{ margin:26px 0 10px; font-size:1.18rem; border-left:3px solid var(--accent); padding-left:10px; }}
  h3 {{ margin:18px 0 8px; font-size:0.98rem; color:var(--muted); }}
  .sub {{ color:var(--muted); font-size:0.86rem; }}
  .notice {{ margin-top:10px; padding:8px 12px; background:rgba(77,163,255,0.08); border:1px solid rgba(77,163,255,0.28); border-radius:8px; font-size:0.82rem; color:#c8dcf4; }}
  .wrap {{ max-width:1420px; margin:0 auto; padding:18px 24px 60px; }}
  .controls {{ position:sticky; top:0; z-index:20; display:flex; flex-wrap:wrap; gap:14px; align-items:center;
    padding:12px 16px; margin:0 -24px 18px; background:rgba(15,20,27,0.94); backdrop-filter:blur(6px);
    border-bottom:1px solid var(--border); }}
  .seg {{ display:inline-flex; background:var(--card); border:1px solid var(--border); border-radius:8px; overflow:hidden; }}
  .seg button {{ border:0; background:transparent; color:var(--muted); padding:6px 13px; cursor:pointer; font-size:0.84rem; font-weight:600; }}
  .seg button.active {{ background:var(--accent); color:#08111c; }}
  .lbl {{ font-size:0.78rem; color:var(--muted); text-transform:uppercase; letter-spacing:0.04em; margin-right:6px; }}
  .grid-kpi {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:12px; margin-bottom:18px; }}
  .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }}
  .kpi .k-title {{ font-size:0.8rem; color:var(--muted); display:flex; justify-content:space-between; }}
  .kpi .k-val {{ font-size:1.55rem; font-weight:700; margin:4px 0; }}
  .kpi .k-sub {{ font-size:0.79rem; color:var(--muted); }}
  .pos {{ color:var(--green); }} .neg {{ color:var(--red); }} .warn {{ color:var(--amber); }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin-bottom:16px; }}
  .grid-2 {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(560px,1fr)); gap:14px; }}
  .chart {{ width:100%; height:350px; }}
  .chart-lg {{ width:100%; height:400px; }}
  .chart-sm {{ width:100%; height:290px; }}
  table {{ width:100%; border-collapse:collapse; font-size:0.82rem; }}
  th,td {{ padding:7px 9px; border-bottom:1px solid var(--border); text-align:right; white-space:nowrap; }}
  th {{ color:var(--muted); font-weight:600; background:var(--card2); position:sticky; top:0; }}
  th.l,td.l {{ text-align:left; white-space:normal; }}
  .tbl-wrap {{ overflow-x:auto; }}
  details {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px 14px; margin-top:10px; }}
  summary {{ cursor:pointer; font-weight:600; color:var(--accent); font-size:0.88rem; }}
  .badge {{ display:inline-block; padding:1px 7px; border-radius:99px; font-size:0.74rem; background:var(--card2); border:1px solid var(--border); color:var(--muted); }}
</style>
</head>
<body>
<header>
  <h1>Comparativa histórica de estrategias frente a índices</h1>
  <div class="sub" id="meta-line"></div>
  <div class="notice">
    <strong>Aviso legal y sesgo dentro de muestra (sobreajuste):</strong> esta herramienta no es asesoramiento financiero; simula reglas 100 % mecánicas para verificar la coherencia histórica de cada estrategia.
    Los filtros, pesos, reglas de deterioro y escalones técnicos se han calibrado sobre este mismo periodo 2012–2026, por lo que las cifras contienen necesariamente parte de <strong>sobreajuste a la muestra pasada</strong> y no deben interpretarse como rentabilidad esperada futura.
    <span id="cal-note"></span>
  </div>
</header>

<div class="wrap">
  <div class="controls">
    <div><span class="lbl">Umbral FAST</span><span class="seg" id="seg-th"></span></div>
    <div><span class="lbl">Efectivo en espera</span><span class="seg" id="seg-mode">
      <button data-v="a1" class="active">A1 · Letras (BIL)</button>
      <button data-v="a2">A2 · En SPY</button>
    </span></div>
    <div><span class="lbl">Escalón (resumen)</span><span class="seg" id="seg-esc">
      <button data-v="e1_fast">1. Solo FAST</button>
      <button data-v="e2_deep_entry">2. +DEEP entrada</button>
      <button data-v="e3_deep_full" class="active">3. +DEEP completo</button>
    </span></div>
    <div><span class="lbl">Escala curvas</span><span class="seg" id="seg-scale">
      <button data-v="log" class="active">Logarítmica</button>
      <button data-v="value">Lineal</button>
    </span></div>
  </div>

  <div class="grid-kpi" id="kpi-row"></div>

  <h2>1. Curva de evolución — Cartera combinada vs índices</h2>
  <div class="card"><div id="ch-combined" class="chart-lg"></div></div>

  <h2>2. Evolución por estrategia (Escalón 1, 2 y 3 frente a referencias)</h2>
  <div class="grid-2" id="strat-charts"></div>

  <h2>3. Riesgo, liquidez y años difíciles</h2>
  <div class="grid-2">
    <div class="card"><h3>Caída desde máximos (Drawdown)</h3><div id="ch-dd" class="chart"></div></div>
    <div class="card"><h3>% de capital en liquidez (A1)</h3><div id="ch-cash" class="chart"></div></div>
  </div>
  <div class="grid-2">
    <div class="card"><h3>Años difíciles (2018 · 2020 · 2022)</h3><div id="ch-stress-yr" class="chart-sm"></div></div>
    <div class="card"><h3>Pesos mensuales dinámicos de src/macro/</h3><div id="ch-macro" class="chart-sm"></div></div>
  </div>

  <h2>4. Tabla completa — Prueba A (cartera realista del 10 %, máx. 10 posiciones)</h2>
  <div class="card tbl-wrap" id="tbl-a"></div>

  <h2>5. Aporte de DEEP --no-llm (Escalón 1 → 2 → 3)</h2>
  <div class="card tbl-wrap" id="tbl-deep"></div>

  <h2>6. Prueba B («Mismo dólar, misma fecha» / PME), Top-3 y control 1 / 3 / 5 años</h2>
  <div class="card tbl-wrap" id="tbl-b"></div>
  <div class="card tbl-wrap" id="tbl-fixed"></div>

  <h2>7. Cartera combinada y subperiodo Macro completo (2024+)</h2>
  <div class="card tbl-wrap" id="tbl-comb"></div>

  <h2>8. Pruebas de sensibilidad (A1)</h2>
  <div class="card tbl-wrap" id="tbl-sens"></div>

  <h2>9. Control de sesgo y test de estrés de supervivencia</h2>
  <div class="card tbl-wrap" id="tbl-surv"></div>
  <div id="delist-details"></div>

  <h2>10. Rentabilidades por año natural</h2>
  <div class="card tbl-wrap" id="tbl-years"></div>

  <h2>11. Señales excluidas o parciales en DEEP --no-llm</h2>
  <div class="card tbl-wrap" id="tbl-excl"></div>
</div>

<script>
const D = {blob};
const SKEYS = Object.keys(D.strategies);
const COLORS = {{
  e1_fast: "#94a3b8", e2_deep_entry: "#f5b041", e3_deep_full: "#2ecc71",
  "value-investing": "#4da3ff", "mid-large": "#2ecc71", "small": "#f5b041",
  SPY: "#e2e8f0", RSP: "#a78bfa", IEF: "#38bdf8", VTV: "#60a5fa",
  QQQ: "#f472b6", IWM: "#fb923c", IJR: "#facc15",
  fixed_40_40_20: "#4da3ff", equal_33_33_33: "#2dd4bf", macro_bands: "#2ecc71"
}};
const state = {{
  th: String(D.meta.parameters.primary_threshold || D.meta.parameters.thresholds[0]),
  mode: "a1",
  esc: "e3_deep_full",
  scale: "log"
}};
const charts = {{}};
const getCh = id => {{
  if (!charts[id]) charts[id] = echarts.init(document.getElementById(id));
  return charts[id];
}};
const fmtPct = (x, d=1, s=false) => (x === null || x === undefined || isNaN(x)) ? "—" :
  ((s && x > 0 ? "+" : "") + (x*100).toFixed(d).replace(".", ",") + " %");
const fmtNum = (x, d=2) => (x === null || x === undefined || isNaN(x)) ? "—" : Number(x).toFixed(d).replace(".", ",");
const clsSign = x => (x === null || x === undefined) ? "" : (x > 0 ? "pos" : (x < 0 ? "neg" : ""));

function initHeader() {{
  const m = D.meta;
  const sv = SKEYS.map(k => `${{D.strategies[k].strategy_id}} FAST ${{D.strategies[k].strategy_version}} / DEEP ${{D.strategies[k].deep_version}}`).join(" · ");
  document.getElementById("meta-line").textContent =
    `${{m.start_date}} → ${{m.end_date}} (${{m.weeks}} viernes · ${{fmtNum(m.years,2)}} años) · Estudio v${{m.study_version}} · Macro v${{m.macro_config_version}} · commit ${{m.code_commit}} · ${{sv}}`;
  document.getElementById("cal-note").textContent = m.calibration_note || "";
  const segTh = document.getElementById("seg-th");
  segTh.innerHTML = m.parameters.thresholds.map(t =>
    `<button data-v="${{t}}" class="${{String(t)===state.th?'active':''}}">≥ ${{t}}</button>`
  ).join("");
  const bind = (id, key) => {{
    document.getElementById(id).addEventListener("click", e => {{
      const b = e.target.closest("button"); if (!b) return;
      state[key] = b.dataset.v;
      [...e.currentTarget.querySelectorAll("button")].forEach(x => x.classList.toggle("active", x===b));
      render();
    }});
  }};
  bind("seg-th", "th"); bind("seg-mode", "mode"); bind("seg-esc", "esc"); bind("seg-scale", "scale");
  const sc = document.getElementById("strat-charts");
  sc.innerHTML = SKEYS.map(k =>
    `<div class="card"><h3>${{D.strategies[k].meta.label}} (ref. ${{D.strategies[k].meta.primary_benchmark}} · coste ${{(D.strategies[k].meta.cost_bps/100).toFixed(2)}} %)</h3><div id="ch-s-${{k}}" class="chart"></div></div>`
  ).join("");
  renderStatic();
  window.addEventListener("resize", () => Object.values(charts).forEach(c => c.resize()));
}}

function baseLineOpt(series, yType, yFmt) {{
  return {{
    backgroundColor: "transparent",
    tooltip: {{ trigger: "axis", backgroundColor: "#111827", borderColor: "#334155", textStyle: {{ color: "#e5e7eb", fontSize: 12 }} }},
    legend: {{ top: 0, textStyle: {{ color: "#cbd5e1", fontSize: 11 }} }},
    grid: {{ left: 56, right: 20, top: 38, bottom: 32 }},
    xAxis: {{ type: "category", data: D.fridays, axisLabel: {{ color: "#94a3b8", fontSize: 10 }} }},
    yAxis: {{ type: yType, scale: yType==="log", min: yType==="log" ? undefined : undefined,
      axisLabel: {{ color: "#94a3b8", fontSize: 10, formatter: yFmt }},
      splitLine: {{ lineStyle: {{ color: "#223042" }} }} }},
    series
  }};
}}

function renderKPIs() {{
  const cards = [];
  for (const k of SKEYS) {{
    const s = D.strategies[k], eb = s.thresholds[state.th][state.esc], m = eb[state.mode], pb = s.meta.primary_benchmark;
    cards.push(`<div class="kpi"><div class="k-title"><span>${{s.meta.label}}</span><span class="badge">${{state.mode.toUpperCase()}} · ≥${{state.th}}</span></div>
      <div class="k-val ${{clsSign(m.cagr)}}">${{fmtPct(m.cagr)}} <small style="font-size:0.75rem;color:var(--muted)">CAGR</small></div>
      <div class="k-sub">α SPY: <b class="${{clsSign(m.alpha.SPY)}}">${{fmtPct(m.alpha.SPY,1,true)}}</b> · α ${{pb}}: <b class="${{clsSign(m.alpha[pb])}}">${{fmtPct(m.alpha[pb],1,true)}}</b><br>
      Max DD: <b class="neg">${{fmtPct(m.max_drawdown)}}</b> · Liquidez: ${{fmtPct(eb.ops.avg_cash_pct,0)}} · Posic.: ${{fmtNum(eb.ops.avg_positions,1)}}</div></div>`);
  }}
  const cf = D.combined[state.th][state.esc][state.mode].fixed_40_40_20.metrics;
  const cm = D.combined[state.th][state.esc][state.mode].macro_bands.metrics;
  cards.push(`<div class="kpi"><div class="k-title"><span>Combinada 40/40/20 %</span><span class="badge">Macro: ${{fmtPct(cm.cagr)}}</span></div>
    <div class="k-val pos">${{fmtPct(cf.cagr)}} <small style="font-size:0.75rem;color:var(--muted)">CAGR</small></div>
    <div class="k-sub">α SPY: <b class="${{clsSign(cf.alpha.SPY)}}">${{fmtPct(cf.alpha.SPY,1,true)}}</b> · α RSP: <b class="${{clsSign(cf.alpha.RSP)}}">${{fmtPct(cf.alpha.RSP,1,true)}}</b><br>
    Max DD: <b class="neg">${{fmtPct(cf.max_drawdown)}}</b> (Macro: ${{fmtPct(cm.max_drawdown)}}) · Sharpe: ${{fmtNum(cf.sharpe)}}</div></div>`);
  const spy = D.benchmarks.SPY.metrics;
  cards.push(`<div class="kpi"><div class="k-title"><span>S&P 500 (SPY)</span><span class="badge">Referencia</span></div>
    <div class="k-val">${{fmtPct(spy.cagr)}} <small style="font-size:0.75rem;color:var(--muted)">CAGR</small></div>
    <div class="k-sub">Retorno total: <b>${{fmtPct(spy.total_return,0)}}</b> · RSP: ${{fmtPct(D.benchmarks.RSP?.metrics.cagr)}}<br>
    Max DD: <b class="neg">${{fmtPct(spy.max_drawdown)}}</b> · Sharpe: ${{fmtNum(spy.sharpe)}}</div></div>`);
  document.getElementById("kpi-row").innerHTML = cards.join("");
}}

function renderCharts() {{
  const cblk = D.combined[state.th][state.esc][state.mode];
  const mk = (name, data, color, width=2, dash=false) => ({{
    name, type: "line", data, showSymbol: false,
    lineStyle: {{ color, width, type: dash ? "dashed" : "solid" }}, itemStyle: {{ color }}
  }});
  getCh("ch-combined").setOption(baseLineOpt([
    mk("Combinada 40/40/20 %", cblk.fixed_40_40_20.nav, COLORS.fixed_40_40_20, 2.4),
    mk("Combinada 33/33/33 %", cblk.equal_33_33_33.nav, COLORS.equal_33_33_33, 1.8),
    mk("Combinada Macro (src/macro/)", cblk.macro_bands.nav, COLORS.macro_bands, 2.4),
    mk("SPY (S&P 500)", D.benchmark_series.SPY, COLORS.SPY, 1.8, true),
    mk("RSP (Equal Weight)", D.benchmark_series.RSP, COLORS.RSP, 1.5, true),
  ], state.scale, v => v.toFixed(1) + "×"), true);

  for (const k of SKEYS) {{
    const s = D.strategies[k], pb = s.meta.primary_benchmark, t = s.thresholds[state.th];
    const nk = state.mode === "a1" ? "a1_nav" : "a2_nav";
    const ser = [
      mk("1. Solo FAST", t.e1_fast.series[nk], COLORS.e1_fast, 1.7),
      mk("2. +DEEP entrada", t.e2_deep_entry.series[nk], COLORS.e2_deep_entry, 1.9),
      mk("3. +DEEP completo", t.e3_deep_full.series[nk], COLORS.e3_deep_full, 2.4),
      mk("SPY", D.benchmark_series.SPY, COLORS.SPY, 1.4, true),
      mk(pb, D.benchmark_series[pb], COLORS[pb] || "#38bdf8", 1.5, true),
    ];
    getCh("ch-s-" + k).setOption(baseLineOpt(ser, state.scale, v => v.toFixed(1) + "×"), true);
  }}

  const dk = state.mode === "a1" ? "a1_dd" : "a2_dd";
  const spyNav = D.benchmark_series.SPY;
  let mx = 0; const spyDd = spyNav.map(v => {{ mx = Math.max(mx, v); return +(v/mx - 1).toFixed(4); }});
  getCh("ch-dd").setOption(baseLineOpt([
    ...SKEYS.map(k => mk(D.strategies[k].meta.label, D.strategies[k].thresholds[state.th][state.esc].series[dk], COLORS[k], 1.7)),
    mk("Combinada 40/40/20", cblk.fixed_40_40_20.dd, "#2dd4bf", 2.2),
    mk("SPY", spyDd, COLORS.SPY, 1.4, true),
  ], "value", v => (v*100).toFixed(0) + "%"), true);

  getCh("ch-cash").setOption(baseLineOpt(
    SKEYS.map(k => mk(D.strategies[k].meta.label, D.strategies[k].thresholds[state.th][state.esc].series.cash_weight, COLORS[k], 1.8)),
    "value", v => (v*100).toFixed(0) + "%"
  ), true);

  const yrs = ["2018", "2020", "2022"];
  const barSer = [
    ...SKEYS.map(k => ({{ name: D.strategies[k].meta.label, type: "bar", itemStyle: {{ color: COLORS[k] }},
      data: yrs.map(y => +(((D.strategies[k].thresholds[state.th][state.esc][state.mode].stress_years[y]||0)*100).toFixed(1))) }})),
    {{ name: "Combinada 40/40/20", type: "bar", itemStyle: {{ color: "#2dd4bf" }},
      data: yrs.map(y => +(((cblk.fixed_40_40_20.metrics.stress_years[y]||0)*100).toFixed(1))) }},
    {{ name: "SPY", type: "bar", itemStyle: {{ color: COLORS.SPY }},
      data: yrs.map(y => +(((D.benchmarks.SPY.metrics.stress_years[y]||0)*100).toFixed(1))) }}
  ];
  getCh("ch-stress-yr").setOption({{
    backgroundColor: "transparent", tooltip: {{ trigger: "axis" }},
    legend: {{ top: 0, textStyle: {{ color: "#cbd5e1", fontSize: 10 }} }},
    grid: {{ left: 48, right: 16, top: 38, bottom: 26 }},
    xAxis: {{ type: "category", data: yrs, axisLabel: {{ color: "#cbd5e1" }} }},
    yAxis: {{ type: "value", axisLabel: {{ color: "#94a3b8", formatter: v => v + "%" }}, splitLine: {{ lineStyle: {{ color: "#223042" }} }} }},
    series: barSer
  }}, true);
}}

function renderTables() {{
  // Table A
  let hA = `<table><thead><tr><th class="l">Estrategia</th><th class="l">Escalón</th><th>CAGR</th><th>α SPY</th><th>α RSP</th><th>α Ref.</th><th>Volat.</th><th>Sharpe</th><th>Sortino</th><th>Max DD</th><th>Recup.</th><th>5a > SPY</th><th>Posic.</th><th>Liquidez</th><th>Rot./año</th></tr></thead><tbody>`;
  for (const k of SKEYS) {{
    const s = D.strategies[k], pb = s.meta.primary_benchmark;
    for (const eid of ["e1_fast","e2_deep_entry","e3_deep_full"]) {{
      const eb = s.thresholds[state.th][eid], m = eb[state.mode], o = eb.ops;
      const r5 = m.rolling?.SPY?.["5y"]?.beat_rate;
      const rec = m.mdd_recovery_weeks === null ? "en curso" : m.mdd_recovery_weeks + " sem.";
      hA += `<tr><td class="l"><b>${{s.meta.label}}</b></td><td class="l">${{eb.label}}</td>
        <td><b>${{fmtPct(m.cagr)}}</b></td>
        <td class="${{clsSign(m.alpha.SPY)}}">${{fmtPct(m.alpha.SPY,1,true)}}</td>
        <td class="${{clsSign(m.alpha.RSP)}}">${{fmtPct(m.alpha.RSP,1,true)}}</td>
        <td class="${{clsSign(m.alpha[pb])}}">${{fmtPct(m.alpha[pb],1,true)}} <small>(${{pb}})</small></td>
        <td>${{fmtPct(m.volatility)}}</td><td>${{fmtNum(m.sharpe)}}</td><td>${{fmtNum(m.sortino)}}</td>
        <td class="neg">${{fmtPct(m.max_drawdown)}}</td><td>${{rec}}</td><td>${{fmtPct(r5,0)}}</td>
        <td>${{fmtNum(o.avg_positions,1)}}</td><td>${{fmtPct(o.avg_cash_pct,0)}}</td><td>${{fmtPct(o.annual_turnover,0)}}</td></tr>`;
    }}
  }}
  document.getElementById("tbl-a").innerHTML = hA + "</tbody></table>";

  // Table DEEP delta
  let hD = `<table><thead><tr><th class="l">Estrategia</th><th>Umbral</th><th>E1 Solo FAST</th><th>E2 +DEEP entrada (Δ)</th><th>E3 +DEEP completo (Δ vs E2)</th><th>DD E1 → E3</th><th>Rechazos entrada DEEP</th></tr></thead><tbody>`;
  for (const k of SKEYS) {{
    for (const th of D.meta.parameters.thresholds.map(String)) {{
      const s = D.strategies[k], e1 = s.thresholds[th].e1_fast, e2 = s.thresholds[th].e2_deep_entry, e3 = s.thresholds[th].e3_deep_full;
      const c1 = e1[state.mode].cagr, c2 = e2[state.mode].cagr, c3 = e3[state.mode].cagr;
      const chk = e3.ops.deep_entry_checked, rej = e3.ops.deep_entry_rejected;
      hD += `<tr><td class="l">${{s.meta.label}}</td><td>≥ ${{th}}</td><td>${{fmtPct(c1)}}</td>
        <td class="${{clsSign(c2-c1)}}">${{fmtPct(c2)}} (${{fmtPct(c2-c1,1,true)}})</td>
        <td class="${{clsSign(c3-c2)}}">${{fmtPct(c3)}} (${{fmtPct(c3-c2,1,true)}})</td>
        <td>${{fmtPct(e1[state.mode].max_drawdown)}} → ${{fmtPct(e3[state.mode].max_drawdown)}}</td>
        <td>${{chk ? `${{rej}}/${{chk}} (${{(rej/chk*100).toFixed(0)}} %)` : "0/0"}}</td></tr>`;
    }}
  }}
  document.getElementById("tbl-deep").innerHTML = hD + "</tbody></table>";

  // Table B (PME)
  let hB = `<table><thead><tr><th class="l">Estrategia</th><th class="l">Escalón</th><th>Ops (emp.)</th><th>Ret. medio / mediano</th><th>Acierto vs SPY</th><th>Exc. medio / med. vs SPY</th><th>PME SPY (α anual)</th><th>PME Ref.</th><th>Sin Top-3: exc. SPY (PME)</th><th class="l">Top-3 empresas</th></tr></thead><tbody>`;
  for (const k of SKEYS) {{
    const s = D.strategies[k], pb = s.meta.primary_benchmark;
    for (const eid of ["e1_fast","e2_deep_entry","e3_deep_full"]) {{
      const eb = s.thresholds[state.th][eid], pm = eb.pme;
      if (!pm.n_trades) {{ hB += `<tr><td class="l">${{s.meta.label}}</td><td class="l">${{eb.label}}</td><td>0</td><td colspan="7" class="l">—</td></tr>`; continue; }}
      const bs = pm.benchmarks.SPY || {{}}, bp = pm.benchmarks[pb] || {{}}, tk = pm.top_k_excluded || {{}}, tks = tk.benchmarks?.SPY || {{}};
      const dr = (tk.dropped||[]).map(x => `${{x.ticker}} (${{fmtPct(x.sum_ret,0,true)}})`).join(", ");
      hB += `<tr><td class="l">${{s.meta.label}}</td><td class="l">${{eb.label}}</td><td>${{pm.n_trades}} (${{pm.unique_companies}})</td>
        <td>${{fmtPct(pm.mean_return,1,true)}} / ${{fmtPct(pm.median_return,1,true)}}</td>
        <td>${{fmtPct(bs.hit_rate,0)}}</td>
        <td class="${{clsSign(bs.mean_excess)}}">${{fmtPct(bs.mean_excess,1,true)}} / ${{fmtPct(bs.median_excess,1,true)}}</td>
        <td>${{fmtNum(bs.pme)}} (${{fmtPct(bs.annualized_excess_pme,1,true)}})</td>
        <td>${{fmtNum(bp.pme)}} <small>(${{pb}})</small></td>
        <td class="${{clsSign(tks.mean_excess)}}">${{fmtPct(tks.mean_excess,1,true)}} (${{fmtNum(tks.pme)}})</td>
        <td class="l">${{dr}}</td></tr>`;
    }}
  }}
  document.getElementById("tbl-b").innerHTML = hB + "</tbody></table>";

  // Fixed horizons 1/3/5y
  let hF = `<h3>Control de horizonte fijo (mantener exactamente 1, 3 y 5 años sin regla de venta · Escalón seleccionado)</h3><table><thead><tr><th class="l">Estrategia</th><th>Horiz.</th><th>Ops</th><th>Ret. medio (CAGR eq.)</th><th>Ret. mediano</th><th>Acierto vs SPY</th><th>Exc. medio / med. vs SPY</th><th>PME SPY</th><th>PME Ref.</th></tr></thead><tbody>`;
  for (const k of SKEYS) {{
    const s = D.strategies[k], pb = s.meta.primary_benchmark, eb = s.thresholds[state.th][state.esc];
    for (const hk of ["1y","3y","5y"]) {{
      const fb = eb.fixed_horizons[hk] || {{n_trades:0}};
      if (!fb.n_trades) continue;
      const bs = fb.benchmarks.SPY || {{}}, bp = fb.benchmarks[pb] || {{}};
      hF += `<tr><td class="l">${{s.meta.label}}</td><td>${{hk}}</td><td>${{fb.n_trades}}</td>
        <td>${{fmtPct(fb.mean_return,1,true)}} (${{fmtPct(fb.cagr_of_mean)}})</td><td>${{fmtPct(fb.median_return,1,true)}}</td>
        <td>${{fmtPct(bs.hit_rate,0)}}</td><td class="${{clsSign(bs.mean_excess)}}">${{fmtPct(bs.mean_excess,1,true)}} / ${{fmtPct(bs.median_excess,1,true)}}</td>
        <td>${{fmtNum(bs.pme)}}</td><td>${{fmtNum(bp.pme)}}</td></tr>`;
    }}
  }}
  document.getElementById("tbl-fixed").innerHTML = hF + "</tbody></table>";

  // Combined table
  let hC = `<table><thead><tr><th class="l">Variante (≥ ${{state.th}} · ${{state.mode.toUpperCase()}})</th><th>CAGR 2012–2026</th><th>α SPY</th><th>α RSP</th><th>Volat.</th><th>Sharpe</th><th>Max DD</th><th>5a > SPY</th><th>CAGR 2024+ (Macro comp.)</th><th>α SPY 2024+</th><th>DD 2024+</th></tr></thead><tbody>`;
  const cv = D.combined[state.th][state.esc][state.mode];
  for (const vk of ["fixed_40_40_20","equal_33_33_33","macro_bands"]) {{
    const m = cv[vk].metrics, sm = cv[vk].subperiod_2024_plus;
    hC += `<tr><td class="l"><b>${{cv[vk].label}}</b></td><td><b>${{fmtPct(m.cagr)}}</b></td>
      <td class="${{clsSign(m.alpha.SPY)}}">${{fmtPct(m.alpha.SPY,1,true)}}</td><td class="${{clsSign(m.alpha.RSP)}}">${{fmtPct(m.alpha.RSP,1,true)}}</td>
      <td>${{fmtPct(m.volatility)}}</td><td>${{fmtNum(m.sharpe)}}</td><td class="neg">${{fmtPct(m.max_drawdown)}}</td>
      <td>${{fmtPct(m.rolling?.SPY?.["5y"]?.beat_rate,0)}}</td>
      <td>${{sm ? fmtPct(sm.cagr) : "—"}}</td><td class="${{clsSign(sm?.alpha?.SPY)}}">${{sm ? fmtPct(sm.alpha.SPY,1,true) : "—"}}</td>
      <td class="neg">${{sm ? fmtPct(sm.max_drawdown) : "—"}}</td></tr>`;
  }}
  document.getElementById("tbl-comb").innerHTML = hC + "</tbody></table>";

  // Sensitivities
  const vk = "val_lt_" + Math.round(D.meta.parameters.valuation_expensive_sensitivity);
  const ck = "cash_" + (D.meta.parameters.cash_etf_alt || "").toLowerCase();
  let hS = `<table><thead><tr><th class="l">Estrategia</th><th class="l">Escalón</th><th>Base (A1)</th><th>Val &lt; ${{D.meta.parameters.valuation_expensive_sensitivity}}</th><th>Recorte &gt;15%→10%</th><th>Efectivo ${{D.meta.parameters.cash_etf_alt||"—"}}</th><th>Salida calidad/mandato</th></tr></thead><tbody>`;
  for (const k of SKEYS) {{
    const s = D.strategies[k];
    for (const eid of ["e1_fast","e2_deep_entry","e3_deep_full"]) {{
      const eb = s.thresholds[state.th][eid], ss = eb.sensitivities;
      const qm = ss.exit_quality_mandate;
      hS += `<tr><td class="l">${{s.meta.label}}</td><td class="l">${{eb.label}}</td>
        <td><b>${{fmtPct(eb.a1.cagr)}}</b></td>
        <td>${{ss[vk] ? fmtPct(ss[vk].cagr) : "—"}}</td>
        <td>${{ss.trim_15_to_10 ? fmtPct(ss.trim_15_to_10.cagr) + " (DD " + fmtPct(ss.trim_15_to_10.max_drawdown) + ", " + ss.trim_15_to_10.total_trims + ")" : "—"}}</td>
        <td>${{ss[ck] ? fmtPct(ss[ck].cagr) : "—"}}</td>
        <td>${{qm ? fmtPct(qm.cagr) + " (A2 " + fmtPct(qm.cagr_a2) + ")" : "n/a (DEEP)"}}</td></tr>`;
    }}
  }}
  document.getElementById("tbl-sens").innerHTML = hS + "</tbody></table>";

  // Survivorship
  let hV = `<table><thead><tr><th class="l">Estrategia</th><th class="l">Escalón</th><th>Desap. Set 1 (sana/det./s.d.)</th><th>Set 2 (solo cal.)</th><th>A1 base</th><th>A1 0 %</th><th>A1 −50 %</th><th>A1 −100 %</th><th>PME SPY base / 0 / −50 / −100 %</th></tr></thead><tbody>`;
  for (const k of SKEYS) {{
    const s = D.strategies[k];
    for (const eid of ["e1_fast","e2_deep_entry","e3_deep_full"]) {{
      const eb = s.thresholds[state.th][eid], sv = eb.survivorship, st = sv.stress;
      const bp = eb.pme.benchmarks?.SPY?.pme;
      hV += `<tr><td class="l">${{s.meta.label}}</td><td class="l">${{eb.label}}</td>
        <td>${{sv.primary_count}} (${{sv.primary_healthy_proxy}}/${{sv.primary_distressed_proxy}}/${{sv.primary_unknown_proxy}})</td>
        <td>${{sv.quality_only_count}}</td><td>${{fmtPct(eb.a1.cagr)}}</td>
        <td>${{fmtPct(st["0%"]?.a1_cagr)}}</td><td>${{fmtPct(st["-50%"]?.a1_cagr)}}</td><td class="neg">${{fmtPct(st["-100%"]?.a1_cagr)}}</td>
        <td>${{fmtNum(bp)}} / ${{fmtNum(st["0%"]?.b_spy?.pme)}} / ${{fmtNum(st["-50%"]?.b_spy?.pme)}} / ${{fmtNum(st["-100%"]?.b_spy?.pme)}}</td></tr>`;
    }}
  }}
  document.getElementById("tbl-surv").innerHTML = hV + "</tbody></table>";

  // Calendar years
  const yrs = Object.keys(D.benchmarks.SPY.metrics.calendar_years).sort();
  let hY = `<table><thead><tr><th>Año</th>${{SKEYS.map(k => `<th>${{D.strategies[k].meta.label}}</th>`).join("")}}<th>Comb. 40/40/20</th><th>Comb. Macro</th><th>SPY</th><th>RSP</th><th>QQQ</th><th>IWM</th><th>IEF</th></tr></thead><tbody>`;
  for (const y of yrs) {{
    const hi = (y==="2018"||y==="2020"||y==="2022") ? ' style="background:rgba(245,176,65,0.08)"' : "";
    const cell = v => `<td class="${{clsSign(v)}}">${{fmtPct(v,1,true)}}</td>`;
    hY += `<tr${{hi}}><td><b>${{y}}</b></td>`
      + SKEYS.map(k => cell(D.strategies[k].thresholds[state.th][state.esc][state.mode].calendar_years[y])).join("")
      + cell(cv.fixed_40_40_20.metrics.calendar_years[y])
      + cell(cv.macro_bands.metrics.calendar_years[y])
      + cell(D.benchmarks.SPY?.metrics.calendar_years[y])
      + cell(D.benchmarks.RSP?.metrics.calendar_years[y])
      + cell(D.benchmarks.QQQ?.metrics.calendar_years[y])
      + cell(D.benchmarks.IWM?.metrics.calendar_years[y])
      + cell(D.benchmarks.IEF?.metrics.calendar_years[y])
      + "</tr>";
  }}
  document.getElementById("tbl-years").innerHTML = hY + "</tbody></table>";
}}

function renderStatic() {{
  // Macro weights stacked area
  const ml = D.macro.monthly_log || [];
  getCh("ch-macro").setOption({{
    backgroundColor: "transparent", tooltip: {{ trigger: "axis" }},
    legend: {{ top: 0, textStyle: {{ color: "#cbd5e1", fontSize: 10 }} }},
    grid: {{ left: 48, right: 16, top: 36, bottom: 26 }},
    xAxis: {{ type: "category", data: ml.map(x => x.date), axisLabel: {{ color: "#94a3b8", fontSize: 10 }} }},
    yAxis: {{ type: "value", min: 0, max: 100, axisLabel: {{ color: "#94a3b8", formatter: v => v + "%" }} }},
    series: SKEYS.map(k => ({{
      name: D.strategies[k].meta.label, type: "line", stack: "w", areaStyle: {{ opacity: 0.55 }},
      showSymbol: false, lineStyle: {{ width: 1 }}, itemStyle: {{ color: COLORS[k] }},
      data: ml.map(x => +((x.weights[k]||0)*100).toFixed(1))
    }}))
  }}, true);

  // Delisted collapsible lists (threshold >= 85)
  const dd = document.getElementById("delist-details");
  dd.innerHTML = SKEYS.map(k => {{
    const s = D.strategies[k], lst = s.thresholds["85"].e1_fast.survivorship.primary_list || [];
    if (!lst.length) return `<details><summary>${{s.meta.label}}: 0 desaparecidas detectadas (≥ 85)</summary><p class="sub">Sin casos.</p></details>`;
    const rows = lst.map(d => {{
      const hl = d.last_healthy === true ? '<span class="pos">sana (proxy OPA)</span>' : d.last_healthy === false ? '<span class="neg">deteriorada</span>' : 's.d.';
      return `<tr><td class="l">${{d.cik}}</td><td class="l">${{d.name}}</td><td>${{d.entry_date}}</td><td>${{d.last_filed}}</td><td>${{(d.public_float_usd/1e6).toFixed(0)}} M</td><td>${{fmtNum(d.quality,1)}}</td><td>${{fmtNum(d.valuation,1)}}</td><td>${{fmtNum(d.combined,1)}}</td><td>${{d.deep_critical_reds}} / ${{d.deep_strengths_met}}</td><td>${{d.deep_passed?"Sí":"No"}}</td><td class="l">${{hl}}</td></tr>`;
    }}).join("");
    return `<details><summary>Ver listado completo · ${{s.meta.label}} (${{lst.length}} empresas desaparecidas ≥ 85)</summary><div class="tbl-wrap" style="margin-top:8px"><table><thead><tr><th class="l">CIK</th><th class="l">Nombre</th><th>10-K</th><th>Últ. inf.</th><th>Float USD</th><th>Cal.</th><th>Val.</th><th>Comb.</th><th>DEEP r/f</th><th>Pasa DEEP</th><th class="l">Estado final</th></tr></thead><tbody>${{rows}}</tbody></table></div></details>`;
  }}).join("");

  // Excluded signals table
  const ex = D.meta.excluded_signals || [];
  document.getElementById("tbl-excl").innerHTML = `<table><thead><tr><th class="l">Señal</th><th class="l">Impacto</th><th class="l">Estrategias</th><th class="l">Motivo</th></tr></thead><tbody>`
    + ex.map(x => `<tr><td class="l"><code>${{x.signal}}</code></td><td class="l">${{x.severity}}</td><td class="l">${{x.strategies.join(", ")}}</td><td class="l">${{x.reason}}</td></tr>`).join("")
    + "</tbody></table>";
}}

function render() {{ renderKPIs(); renderCharts(); renderTables(); }}
initHeader();
render();
</script>
</body>
</html>
"""
    path.write_text(doc, encoding="utf-8")
