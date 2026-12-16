"""Deterministic offline demo generator for `honey_money demo`.

Creates a self-contained SQLite database and synthetic local caches inside a
temporary directory with four completely fictional US companies covering every
module of the web app: Macro, FAST, DEEP, Technical, Portfolio, Watchlist,
Follow-up, Calendar, News and Investment Journal.

Never reads or writes the user's real `data/federales.db` and makes zero
network calls or API requests.
"""
from __future__ import annotations

from datetime import date, timedelta
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src import state, user_settings
from src.db import connect
from src.macro.engine import evaluate as evaluate_macro
from src.technical.bridge import load_deep_context
from src.technical.planner import build_position_plan
from src.technical.profile import build_technical_profile

VALUE = "VALUE_INVESTING"
MID = "MID_LARGE_COMPOUNDER"
SMALL = "SMALL_CAP_ASYMMETRY"


def _synth_ohlcv(
    end_iso: str,
    end_price: float,
    start_price: float,
    wave_amp: float = 0.035,
    phase: float = 0.0,
    periods: int = 300,
    base_vol: int = 420_000,
) -> pd.DataFrame:
    """Builds a smooth, deterministic daily OHLCV DataFrame ending on `end_price`."""
    days = pd.bdate_range(end=end_iso, periods=periods)
    n = len(days)
    rows: List[Dict[str, Any]] = []
    raw_closes: List[float] = []
    for i in range(n):
        t = i / max(1, n - 1)
        trend = start_price + (end_price - start_price) * (t ** 1.05)
        cyc = 1.0 + wave_amp * math.sin(2.0 * math.pi * (t * 3.2) + phase) + (wave_amp * 0.45) * math.cos(2.0 * math.pi * (t * 7.5) + phase)
        raw_closes.append(max(2.0, trend * cyc))
    # Rescale smoothly so the final close matches end_price exactly
    scale = end_price / raw_closes[-1]
    closes = [round(c * scale, 2) for c in raw_closes]
    closes[-1] = round(end_price, 2)

    for i, dt in enumerate(days):
        c = closes[i]
        prev = closes[i - 1] if i > 0 else c
        op = round(prev + (c - prev) * 0.35, 2)
        spread = max(0.08, c * (0.008 + 0.004 * abs(math.sin(i * 0.7 + phase))))
        hi = round(max(op, c) + spread, 2)
        lo = round(max(1.0, min(op, c) - spread), 2)
        vol = int(base_vol * (0.85 + 0.35 * abs(math.sin(i * 0.31 + phase))))
        rows.append({
            "datetime": dt.strftime("%Y-%m-%d"),
            "open": op,
            "high": hi,
            "low": lo,
            "close": c,
            "volume": vol,
        })
    return pd.DataFrame(rows)


def _seed_macro(conn, cutoff: str, macro_ver: str) -> Dict[str, Any]:
    """Seeds a realistic 3-year synthetic Macro snapshot using the real engine."""
    days = pd.bdate_range(end=cutoff, periods=760)
    us10y: List[Tuple[str, float]] = []
    us2y: List[Tuple[str, float]] = []
    real10y: List[Tuple[str, float]] = []
    hy: List[Tuple[str, float]] = []
    bbb: List[Tuple[str, float]] = []
    ccc: List[Tuple[str, float]] = []
    nfci: List[Tuple[str, float]] = []
    vix: List[Tuple[str, float]] = []
    vix3m: List[Tuple[str, float]] = []
    spy: List[Tuple[str, float]] = []
    qqq: List[Tuple[str, float]] = []
    iwm: List[Tuple[str, float]] = []

    n = len(days)
    for i, dt in enumerate(days):
        d = dt.strftime("%Y-%m-%d")
        t = i / max(1, n - 1)
        w1 = math.sin(t * 9.0)
        w2 = math.cos(t * 5.2)
        r10 = round(4.05 + 0.32 * w1 - 0.10 * t + 0.14 * w2, 2)
        r2 = round(r10 - 0.38 + 0.12 * math.sin(t * 6.0), 2)
        rr10 = round(1.75 + 0.22 * w1 + 0.08 * w2, 2)
        h = round(3.35 + 0.45 * math.sin(t * 7.2 + 0.8), 2)
        b = round(1.22 + 0.18 * math.sin(t * 7.2 + 0.8), 2)
        c = round(7.90 + 0.85 * math.sin(t * 7.2 + 0.8), 2)
        nf = round(-0.34 + 0.14 * math.sin(t * 6.5), 2)
        vx = round(16.2 + 2.8 * abs(math.sin(t * 11.0 + 0.4)), 2)
        vx3 = round(vx + 2.1, 2)
        sp = round(435.0 + 165.0 * t + 14.0 * math.sin(t * 10.0), 2)
        qq = round(365.0 + 175.0 * t + 18.0 * math.sin(t * 10.0 + 0.3), 2)
        iw = round(182.0 + 48.0 * t + 9.0 * math.sin(t * 9.5 + 0.6), 2)

        us10y.append((d, r10))
        us2y.append((d, r2))
        real10y.append((d, rr10))
        hy.append((d, h))
        bbb.append((d, b))
        ccc.append((d, c))
        if i % 5 == 0 or i == n - 1:
            nfci.append((d, nf))
        vix.append((d, vx))
        vix3m.append((d, vx3))
        spy.append((d, sp))
        qqq.append((d, qq))
        iwm.append((d, iw))

    series = {
        "us10y": us10y,
        "us2y": us2y,
        "us10y_real": real10y,
        "hy_oas": hy,
        "bbb_oas": bbb,
        "ccc_oas": ccc,
        "nfci": nfci,
        "vix": vix,
        "vix3m": vix3m,
        "spy": spy,
        "qqq": qqq,
        "iwm": iwm,
    }
    payload = evaluate_macro(series, cutoff, internal={})
    contract = payload.get("technical_contract") or {}
    alert_level = int(contract.get("alert_level", 0) or 0)
    alert_label = str(contract.get("alert_label") or "Calma")

    # Compute 200-session SMA for SPY chart
    spy_vals = [v for _, v in spy]
    spy_sma200: List[Tuple[str, float]] = []
    for i, (d, _) in enumerate(spy):
        if i >= 199:
            spy_sma200.append((d, round(sum(spy_vals[i - 199 : i + 1]) / 200.0, 2)))
    curve = [(us10y[i][0], round(us10y[i][1] - us2y[i][1], 2)) for i in range(len(us10y))]

    # Thin chart points slightly (every 3rd day + last) for fast rendering
    def _thin(pts: List[Tuple[str, float]]) -> List[List[Any]]:
        out = [[d, v] for idx, (d, v) in enumerate(pts) if idx % 3 == 0 or idx == len(pts) - 1]
        return out

    charts = {
        "us10y": _thin(us10y),
        "real10y": _thin(real10y),
        "hy": _thin(hy),
        "bbb": _thin(bbb),
        "curve": _thin(curve),
        "vix": _thin(vix),
        "vix3m": _thin(vix3m),
        "spy": _thin(spy),
        "spy_sma200": _thin(spy_sma200),
    }

    explain = {
        "status": "done",
        "plain_reading": (
            "Entorno de mercado en calma relativa (datos ficticios de demostración): "
            "los tipos reales están en zona intermedia, los diferenciales de crédito no muestran estrés "
            "y el S&P 500 cotiza por encima de su media de 200 sesiones."
        ),
        "events_and_risks": [
            {
                "event": "Diferenciales de crédito High Yield y BBB contenidos",
                "why_it_matters": "Mientras el crédito permanezca estable, las tres estrategias operan con sus pesos habituales.",
                "evidence": ["N1"],
                "sources": [{"date": cutoff, "source": "Demo Macro", "headline": "Crédito corporativo estable sin ensanchamiento relevante (demo)."}],
            },
        ],
        "what_would_change": [
            "Si el diferencial High Yield supera el 4,5 % o sube más de 1 punto en un trimestre, conviene activar cautela.",
            "Si el VIX supera 25 puntos con el S&P 500 bajo la media de 200 sesiones, se sugiere revisar la Watchlist por tramos.",
        ],
    }
    payload["explain"] = explain
    payload["llm_commentary"] = explain

    conn.execute(
        "INSERT OR REPLACE INTO macro_snapshot "
        "(cutoff, macro_config_version, alert_level, alert_label, payload_json, technical_contract_json, charts_json, explain_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cutoff,
            macro_ver,
            alert_level,
            alert_label,
            json.dumps(payload, ensure_ascii=False),
            json.dumps(contract, ensure_ascii=False),
            json.dumps(charts, ensure_ascii=False),
            json.dumps(explain, ensure_ascii=False),
            f"{cutoff}T09:00:00",
        ),
    )
    return {"payload": payload, "spy_series": spy}


def _demo_company_specs() -> List[Dict[str, Any]]:
    """Specifications for the four completely fictional US companies."""
    return [
        {
            "cik": "0009000001",
            "ticker": "ALDR",
            "name": "Alder Precision Tools Inc.",
            "sic": "3540",
            "industry": "Manuf",
            "industry_ff48": "Mach",
            "strategy_id": VALUE,
            "fast_rank": 1,
            "gate": "auto",
            "quality": 88.4,
            "valuation": 94.2,
            "combined": 90.4,
            "vprof": 91.0,
            "pillars": {
                "Rentabilidad": 90.5,
                "Balance y estabilidad": 89.0,
                "Trato al accionista": 87.2,
                "Crecimiento": 84.0,
                "Conversión a caja": 91.5,
            },
            "price": 104.50,
            "start_price_300d": 84.00,
            "buy_price": 91.80,
            "buy_days_ago": 115,
            "shares": 34.0,
            "target_weight": 0.12,
            "in_portfolio": True,
            "in_watchlist": False,
            "discount_rate": 0.09,
            "revenue": 2_480_000_000.0,
            "margin": 0.185,
            "shares_m": 28_500_000.0,
            "scenarios": {
                "bear": (0.20, 88.0, 94.0, 100.0, 0.068, 0.02, 0.155),
                "base": (0.55, 118.0, 129.0, 140.0, 0.136, 0.065, 0.190),
                "bull": (0.25, 144.0, 156.0, 168.0, 0.182, 0.105, 0.215),
            },
            "weighted_value": 128.7,
            "weighted_return": 0.134,
            "mos_weighted": 0.188,
            "mos_no_growth": 0.112,
            "headline": "Fabricante industrial con caja recurrente y valoración por debajo de su valor sin crecimiento.",
            "intro": (
                "Alder Precision Tools diseña y vende herramienta de precisión y consumibles industriales en EE. UU. "
                "El negocio genera caja de mantenimiento estable tras SBC y cotiza con descuento frente a un escenario normal prudente."
            ),
            "questions": {
                "q2": "Retorno sobre capital elevado y margen bruto estable durante cinco ejercicios, con deuda neta prácticamente nula.",
                "q3": "El precio actual descuenta apenas un 2,1 % de crecimiento anual de ventas, muy por debajo de su media histórica.",
                "q4": "El mercado penaliza una pausa temporal en pedidos de maquinaria pesada mientras los consumibles mantienen el margen.",
                "q5": "Los consumibles recurrentes representan el 62 % de los ingresos y amortiguan el ciclo industrial.",
                "q6": "Dirección con diez años de historial disciplinado: recompras por debajo de valor intrínseco y sin grandes compras.",
                "q7": "Riesgo principal: recesión industrial prolongada que comprima volúmenes y utilización de planta dos ejercicios seguidos.",
                "q8": "Escenario normal estimado en 118–140 $ por acción (rentabilidad anual implícita estimada del 13,6 %).",
                "q9": "Reglas medibles de invalidación sobre caída acumulada de ingresos y margen bruto por debajo del 39 %.",
                "q10": "Rentabilidad ponderada estimada del 13,4 % anual, claramente por encima de la tasa exigida del 9 %.",
            },
            "signals": [
                ("maintenance_fcf_margin", 0.172, "17,2 % de caja de mantenimiento tras SBC", "green"),
                ("net_debt_to_ebit", -0.25, "Caja neta equivalente a 0,25× EBIT", "green"),
                ("gross_margin_3y_change", 0.008, "Margen bruto +0,8 pts en 3 años", "green"),
                ("sbc_to_revenue", 0.011, "SBC controlado (1,1 % de ventas)", "green"),
                ("roic_5y_median", 0.215, "ROIC mediano 5 años del 21,5 %", "green"),
                ("revenue_growth_3y", 0.072, "Ventas por acción +7,2 % anual (3 años)", "green"),
            ],
            "rules": [
                ("invalidation", "gross_margin", "<", 0.39, 2, "Margen bruto por debajo del 39 % durante dos trimestres seguidos.", "OK", None),
                ("invalidation", "revenue_yoy", "<", -0.06, 2, "Caída interanual de ventas superior al 6 % en dos trimestres consecutivos.", "OK", None),
                ("base", "revenue_yoy", ">=", 0.05, 1, "Recuperación del crecimiento de pedidos de consumibles por encima del 5 % anual.", "PENDING", 18),
            ],
            "thesis_state": "sana",
            "alert_level": 0,
            "alert_label": "Sin alertas",
            "alert_cause": "",
            "dividend_per_share": 0.42,
        },
        {
            "cik": "0009000002",
            "ticker": "VLTR",
            "name": "Veltro Cloud Systems Inc.",
            "sic": "7372",
            "industry": "BusEq",
            "industry_ff48": "Softw",
            "strategy_id": MID,
            "fast_rank": 1,
            "gate": "auto",
            "quality": 91.2,
            "valuation": 81.5,
            "combined": 89.7,
            "vprof": 74.0,
            "pillars": {
                "Rentabilidad del capital": 92.8,
                "Ventaja competitiva": 93.4,
                "Calidad del crecimiento": 88.6,
                "Balance": 90.0,
            },
            "price": 162.00,
            "start_price_300d": 124.00,
            "buy_price": 137.50,
            "buy_days_ago": 95,
            "shares": 24.0,
            "target_weight": 0.12,
            "in_portfolio": True,
            "in_watchlist": False,
            "discount_rate": 0.10,
            "revenue": 3_820_000_000.0,
            "margin": 0.235,
            "shares_m": 44_000_000.0,
            "scenarios": {
                "bear": (0.20, 128.0, 138.0, 148.0, 0.065, 0.07, 0.205),
                "base": (0.50, 176.0, 194.0, 212.0, 0.129, 0.135, 0.255),
                "bull": (0.30, 224.0, 242.0, 260.0, 0.175, 0.185, 0.285),
            },
            "weighted_value": 197.2,
            "weighted_return": 0.128,
            "mos_weighted": 0.178,
            "mos_no_growth": None,
            "headline": "Software de infraestructura de misión crítica con altos costes de cambio y reinversión orgánica.",
            "intro": (
                "Veltro Cloud Systems ofrece software de observabilidad y automatización para centros de datos medianos y grandes. "
                "Su retención neta sostenida y su bajo endeudamiento permiten reinvertir caja a retornos altos sin depender de adquisiciones."
            ),
            "questions": {
                "q2": "Margen bruto del 78 % y ROIIC a tres años superior al 24 %, con caja neta en balance.",
                "q3": "El precio actual descuenta un crecimiento anual compuesto cercano al 10,8 % durante cinco años, inferior a su ritmo orgánico reciente.",
                "q4": "Costes de cambio altos por integración directa en los despliegues críticos del cliente.",
                "q5": "Los dos módulos nuevos aportan expansión de ingresos dentro de la base instalada sin disparar el gasto comercial.",
                "q6": "Crecimiento 100 % orgánico, SBC decreciente sobre ventas y guía anual cumplida en los últimos seis trimestres.",
                "q7": "Riesgo principal: desaceleración simultánea de clientes medianos y presión de precios de proveedores cloud.",
                "q8": "Seguimiento centrado en retención neta y margen operativo tras SBC.",
                "q9": "Escenario normal estimado en 176–212 $ por acción (rentabilidad anual implícita estimada del 12,9 %).",
                "q10": "Rentabilidad ponderada del 12,8 % anual frente a la tasa exigida del 10 % en Compounders.",
            },
            "signals": [
                ("roiic_3y", 0.246, "ROIIC 3 años del 24,6 %", "green"),
                ("gross_margin_3y_change", 0.015, "Margen bruto +1,5 pts en 3 años", "green"),
                ("net_debt_to_ebit", -0.85, "Posición de caja neta holgada", "green"),
                ("acquisitions_to_revenue_3y", 0.02, "Crecimiento prácticamente orgánico", "green"),
                ("sbc_to_revenue", 0.058, "SBC contenido y bajando respecto a ventas", "amber"),
                ("revenue_per_share_3y", 0.152, "Ventas por acción +15,2 % anual", "green"),
            ],
            "rules": [
                ("invalidation", "revenue_yoy", "<", 0.08, 2, "Crecimiento interanual de ventas por debajo del 8 % en dos trimestres seguidos.", "OK", None),
                ("invalidation", "operating_margin", "<", 0.18, 2, "Margen operativo por debajo del 18 % tras SBC durante dos trimestres.", "OK", None),
                ("base", "operating_margin", ">=", 0.23, 1, "Consolidar margen operativo por encima del 23 % con el nuevo módulo analítico.", "MET", -10),
                ("base", "revenue_yoy", ">=", 0.13, 1, "Mantener crecimiento orgánico ≥ 13 % en clientes empresariales.", "PENDING", 11),
            ],
            "thesis_state": "strengthened",
            "alert_level": 0,
            "alert_label": "Sin alertas",
            "alert_cause": "",
            "dividend_per_share": 0.0,
        },
        {
            "cik": "0009000003",
            "ticker": "KSTR",
            "name": "Kestrel BioMetrics Corp.",
            "sic": "3845",
            "industry": "Hlth",
            "industry_ff48": "MedEq",
            "strategy_id": SMALL,
            "fast_rank": 1,
            "gate": "auto",
            "quality": 86.0,
            "valuation": 84.5,
            "combined": 85.6,
            "vprof": 68.0,
            "pillars": {
                "Calidad del crecimiento": 88.0,
                "Inflexión y I+D": 85.5,
                "Economía unitaria": 86.2,
                "Disciplina financiera": 84.3,
            },
            "price": 34.80,
            "start_price_300d": 28.50,
            "buy_price": 36.20,
            "buy_days_ago": 68,
            "shares": 46.0,
            "target_weight": 0.08,
            "in_portfolio": True,
            "in_watchlist": False,
            "discount_rate": 0.11,
            "revenue": 312_000_000.0,
            "margin": 0.118,
            "shares_m": 26_000_000.0,
            "scenarios": {
                "bear": (0.25, 21.5, 24.0, 26.5, 0.025, 0.05, 0.080),
                "base": (0.50, 41.5, 47.5, 53.5, 0.168, 0.18, 0.165),
                "bull": (0.25, 62.0, 69.0, 76.0, 0.262, 0.25, 0.210),
            },
            "weighted_value": 47.0,
            "weighted_return": 0.169,
            "mos_weighted": 0.260,
            "mos_no_growth": None,
            "headline": "Sensores médicos de monitorización remota con fuerte asimetría alcista y vigilancia puntual en inventarios.",
            "intro": (
                "Kestrel BioMetrics fabrica sensores reutilizables y parches de diagnóstico para clínicas ambulatorias. "
                "Ya ha superado el punto de equilibrio operativo y mantiene caja neta, aunque el último trimestre exige vigilar la rotación de inventarios."
            ),
            "questions": {
                "q2": "Ingresos creciendo al 19 % anual con 11 % de ventas reinvertido en I+D y margen bruto del 64 %.",
                "q3": "El precio actual ofrece una relación alcista/bajista cercana a 2,8× si la expansión hospitalaria cumple el guion.",
                "q4": "Modelo de equipo instalado + fungibles recurrentes que mejora la visibilidad de márgenes.",
                "q5": "Sin deuda financiera relevante y más de 30 meses de colchón de liquidez para financiar el crecimiento.",
                "q6": "Dilución anual contenida (1,8 %) y cero adquisiciones de gran tamaño en los últimos tres ejercicios.",
                "q7": "Riesgo principal: retraso en homologación de dos redes clínicas y acumulación temporal de inventario.",
                "q8": "Un solo grupo de seguimiento en vigilancia (inventarios/caja); la demanda sigue firme y no hay doble confirmación.",
                "q9": "Escenario normal estimado en 41,5–53,5 $ por acción (rentabilidad anual implícita estimada del 16,8 %).",
                "q10": "Rentabilidad ponderada del 16,9 % anual frente a la tasa exigida del 11 % en Small Caps.",
            },
            "signals": [
                ("revenue_growth_yoy", 0.192, "Crecimiento interanual de ventas del 19,2 %", "green"),
                ("gross_margin_3y_change", 0.012, "Margen bruto +1,2 pts en 3 años", "green"),
                ("acquisitions_to_revenue_3y", 0.0, "Sin crecimiento comprado", "green"),
                ("dilution_3y", 0.018, "Dilución moderada (1,8 % anual)", "green"),
                ("working_capital_drift", 0.048, "Aumento puntual de inventarios (+4,8 % sobre ventas)", "amber"),
                ("net_debt_to_ebit", -1.40, "Caja neta holgada", "green"),
            ],
            "rules": [
                ("invalidation", "revenue_yoy", "<", 0.10, 2, "Crecimiento interanual de ventas por debajo del 10 % en dos trimestres.", "OK", None),
                ("invalidation", "fcf_margin", "<", 0.05, 2, "Margen de caja libre por debajo del 5 % dos trimestres seguidos por inventarios.", "WATCH", None),
                ("base", "gross_margin", ">=", 0.64, 1, "Mantener margen bruto ≥ 64 % tras la entrada del nuevo lote de sensores.", "PENDING", 9),
            ],
            "thesis_state": "vigilancia",
            "alert_level": 1,
            "alert_label": "Vigilancia · Nivel 1",
            "alert_cause": "Un solo grupo en observación (capital circulante/caja) tras el último 10-Q; la demanda sigue en rango.",
            "dividend_per_share": 0.0,
        },
        {
            "cik": "0009000004",
            "ticker": "BORL",
            "name": "Boreal Logistics Corp.",
            "sic": "4213",
            "industry": "Other",
            "industry_ff48": "Trans",
            "strategy_id": VALUE,
            "fast_rank": 2,
            "gate": "manual",
            "quality": 84.2,
            "valuation": 89.8,
            "combined": 86.1,
            "vprof": 86.0,
            "pillars": {
                "Rentabilidad": 85.0,
                "Balance y estabilidad": 84.8,
                "Trato al accionista": 86.5,
                "Crecimiento": 79.0,
                "Conversión a caja": 85.8,
            },
            "price": 68.40,
            "start_price_300d": 76.00,
            "buy_price": None,
            "buy_days_ago": None,
            "shares": 0.0,
            "target_weight": 0.10,
            "in_portfolio": False,
            "in_watchlist": True,
            "discount_rate": 0.09,
            "revenue": 1_910_000_000.0,
            "margin": 0.132,
            "shares_m": 31_000_000.0,
            "scenarios": {
                "bear": (0.25, 56.0, 61.0, 66.0, 0.062, 0.015, 0.110),
                "base": (0.50, 78.0, 86.5, 95.0, 0.148, 0.055, 0.140),
                "bull": (0.25, 96.0, 105.0, 114.0, 0.194, 0.090, 0.160),
            },
            "weighted_value": 84.8,
            "weighted_return": 0.146,
            "mos_weighted": 0.193,
            "mos_no_growth": 0.095,
            "headline": "Operador de logística refrigerada en rango atractivo tras corregir desde máximos.",
            "intro": (
                "Boreal Logistics opera rutas dedicadas de cadena de frío con contratos indexados a combustible. "
                "Tras una caída sectorial de corto plazo, cotiza claramente por debajo de su precio máximo aceptable en Watchlist."
            ),
            "questions": {
                "q2": "Contratos plurianuales de cadena de frío con alta ocupación y retorno sobre capital del 17 %.",
                "q3": "El precio actual de 68,4 $ cotiza con un 19 % de descuento frente al valor ponderado estimado.",
                "q4": "Normalización temporal de tarifas spot de transporte que pesa sobre el sentimiento del sector.",
                "q5": "El 74 % de la flota trabaja bajo contratos dedicados menos sensibles al mercado spot.",
                "q6": "Deuda neta inferior a 1,1× EBIT y política disciplinada de renovación de flota.",
                "q7": "Riesgo principal: sobrecapacidad prolongada en transporte terrestre o subida salarial en conductores.",
                "q8": "Escenario normal estimado en 78–95 $ por acción (rentabilidad anual implícita estimada del 14,8 %).",
                "q9": "Vigilar margen operativo por debajo del 11 % o caída de ocupación de flota.",
                "q10": "Primera candidata en Watchlist para nuevo capital con una rentabilidad ponderada estimada del 14,6 %.",
            },
            "signals": [
                ("maintenance_fcf_margin", 0.121, "12,1 % de caja de mantenimiento tras SBC", "green"),
                ("net_debt_to_ebit", 0.92, "Deuda neta moderada (0,92× EBIT)", "green"),
                ("gross_margin_3y_change", -0.004, "Margen bruto estable (-0,4 pts en 3 años)", "green"),
                ("roic_5y_median", 0.172, "ROIC mediano 5 años del 17,2 %", "green"),
            ],
            "rules": [
                ("invalidation", "operating_margin", "<", 0.105, 2, "Margen operativo por debajo del 10,5 % dos trimestres seguidos.", "OK", None),
                ("base", "revenue_yoy", ">=", 0.04, 1, "Renovación de contratos dedicados con crecimiento ≥ 4 %.", "PENDING", 22),
            ],
            "thesis_state": "sana",
            "alert_level": 0,
            "alert_label": "Sin alertas",
            "alert_cause": "",
            "dividend_per_share": 0.28,
        },
    ]


def _insert_projections(conn, aid: int, spec: Dict[str, Any], cutoff_year: int) -> None:
    rev0 = float(spec["revenue"])
    sh = float(spec["shares_m"])
    for sname, (_, _, _, _, _, g, m) in spec["scenarios"].items():
        rev = rev0
        for yr in range(1, 6):
            rev = rev * (1.0 + g)
            cf = rev * m
            ni = cf * 0.92
            eps = ni / sh
            conn.execute(
                "INSERT INTO projection "
                "(analysis_id, scenario, year, period_end, growth, revenue, fcf_margin, cash_flow, net_margin, net_income, shares, eps) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    aid,
                    sname,
                    yr,
                    f"{cutoff_year + yr}-12-31",
                    round(g, 4),
                    round(rev, 2),
                    round(m, 4),
                    round(cf, 2),
                    round(m * 0.92, 4),
                    round(ni, 2),
                    round(sh, 2),
                    round(eps, 2),
                ),
            )


def seed_demo_data(data_dir: Path, *, cutoff: Optional[str] = None) -> Dict[str, Any]:
    """Populates `data_dir` with a complete, self-contained fictional dataset."""
    data_dir.mkdir(parents=True, exist_ok=True)
    today = date.fromisoformat(cutoff) if cutoff else date.today()
    cut = today.isoformat()
    fast_cut = (today - timedelta(days=5)).isoformat()
    facts_as_of = (today - timedelta(days=18)).isoformat()
    versions = state.active_versions()
    specs = _demo_company_specs()

    db_file = data_dir / "federales.db"
    if db_file.exists():
        db_file.unlink()

    tech_cache = data_dir / "cache" / "technical"
    pf_cache = data_dir / "cache" / "portfolio"
    tech_cache.mkdir(parents=True, exist_ok=True)
    pf_cache.mkdir(parents=True, exist_ok=True)

    # Synthetic FX and SPY caches for Portfolio / Journal / Technical
    spy_df = _synth_ohlcv(cut, end_price=602.40, start_price=488.00, wave_amp=0.025, phase=0.2, periods=300, base_vol=45_000_000)
    spy_df.to_csv(tech_cache / "SPY_daily.csv", index=False)
    spy_pf = pd.DataFrame({
        "date": spy_df["datetime"],
        "close": spy_df["close"],
        "adj_close": spy_df["close"],
        "dividends": 0.0,
        "splits": 0.0,
    })
    spy_pf.to_csv(pf_cache / "SPY_market.csv", index=False)

    fx_rows = [
        (d, round(1.082 + 0.018 * math.sin(i * 0.04), 4))
        for i, d in enumerate(spy_df["datetime"].tolist())
    ]
    fx_map = {d: r for d, r in fx_rows}
    fx_now = fx_rows[-1][1]
    pd.DataFrame(fx_rows, columns=["date", "rate"]).to_csv(pf_cache / "fx_EURUSD.csv", index=False)

    price_series_by_ticker: Dict[str, Dict[str, float]] = {}

    conn = connect(db_file)
    try:
        # 1. Macro snapshot
        macro_info = _seed_macro(conn, cut, versions["macro"])
        macro_contract = macro_info["payload"].get("technical_contract") or {}

        # 2. FAST runs (one per strategy)
        run_meta = [
            (1, VALUE, "value-investing", f"{fast_cut}_value-investing"),
            (2, MID, "mid-large", f"{fast_cut}_mid-large"),
            (3, SMALL, "small", f"{fast_cut}_small"),
        ]
        run_ids: Dict[str, int] = {}
        for rid, sid, skey, rname in run_meta:
            run_ids[sid] = rid
            summary = {
                "universe": 4820,
                "passed_filter": 214 if sid == VALUE else (168 if sid == MID else 142),
                "selected_auto": 1,
                "selected_manual": 1 if sid == VALUE else 0,
                "demo": True,
            }
            conn.execute(
                "INSERT INTO fast_run "
                "(id, run_dir, run_name, strategy_id, strategy_key, strategy_version, data_cutoff, code_commit, imported_at, summary_json, is_latest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'demo-v1.0', ?, ?, 1)",
                (
                    rid,
                    str(data_dir / "runs" / rname),
                    rname,
                    sid,
                    skey,
                    versions["fast"][sid],
                    fast_cut,
                    f"{fast_cut}T10:00:00",
                    json.dumps(summary, ensure_ascii=False),
                ),
            )

        # 3. Companies, FAST results, DEEP analyses, Technical plans
        analysis_ids: Dict[str, int] = {}
        for idx, spec in enumerate(specs, 1):
            cik = spec["cik"]
            tk = spec["ticker"]
            sid = spec["strategy_id"]
            rid = run_ids[sid]

            state.ensure_company(conn, cik, tk, spec["name"], spec["sic"], spec["industry"])
            conn.execute(
                "INSERT INTO fast_company_result "
                "(fast_run_id, cik, ticker, name, rank, passed_filter, gate, selected, covered, "
                "quality, quality_before_penalties, penalty_factor, valuation, vprof, combined, "
                "ten_k_check, industry, business_model, life_cycle, reason, pillars_json) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?, 1, ?, ?, 1.0, ?, ?, ?, 'MATCH', ?, 'ASSET_LIGHT', 'MATURE', ?, ?)",
                (
                    rid,
                    cik,
                    tk,
                    spec["name"],
                    spec["fast_rank"],
                    spec["gate"],
                    1 if spec["gate"] == "auto" else 0,
                    spec["quality"],
                    spec["quality"],
                    spec["valuation"],
                    spec["vprof"],
                    spec["combined"],
                    spec["industry"],
                    f"rank {spec['fast_rank']}: {'auto DEEP' if spec['gate'] == 'auto' else 'eligible manually'}",
                    json.dumps(spec["pillars"], ensure_ascii=False),
                ),
            )
            conn.execute(
                "INSERT INTO deep_selection (fast_run_id, cik, rank, quality, valuation, combined, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rid, cik, spec["fast_rank"], spec["quality"], spec["valuation"], spec["combined"], spec["gate"]),
            )

            # DEEP analysis
            aid = conn.execute(
                "INSERT INTO analysis "
                "(cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, deep_config_version, deep_profile_version, inputs_key, code_commit, price, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'done', 'llm', ?, ?, ?, 'demo-v1.0', ?, ?, ?)",
                (
                    cik,
                    rid,
                    sid,
                    fast_cut,
                    facts_as_of,
                    versions["deep"],
                    versions["deep_profiles"][sid],
                    f"demo-{tk}-{sid}",
                    spec["price"],
                    f"{fast_cut}T11:00:00",
                    f"{fast_cut}T11:30:00",
                ),
            ).lastrowid
            analysis_ids[tk] = int(aid)

            for sname, (prob, vlo, vmid, vhi, iret, g, m) in spec["scenarios"].items():
                conn.execute(
                    "INSERT INTO scenario (analysis_id, name, probability, probability_basis, value_low, value_mid, value_high, implied_return) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (aid, sname, prob, "Probabilidades dinámicas Opción A (demo)", vlo, vmid, vhi, iret),
                )
                conn.execute(
                    "INSERT INTO assumption (analysis_id, scenario, variable, year_from, year_to, value, rationale, evidence) "
                    "VALUES (?, ?, 'revenue_growth', 1, 5, ?, ?, ?)",
                    (aid, sname, g, f"Hipótesis de crecimiento del escenario {sname} (demo).", "10-K ficticio"),
                )
                conn.execute(
                    "INSERT INTO assumption (analysis_id, scenario, variable, year_from, year_to, value, rationale, evidence) "
                    "VALUES (?, ?, 'fcf_margin', 1, 5, ?, ?, ?)",
                    (aid, sname, m, f"Margen de flujo de caja estimado para escenario {sname} (demo).", "10-K ficticio"),
                )

            _insert_projections(conn, int(aid), spec, today.year)

            base_low = spec["scenarios"]["base"][1]
            bear_mid = spec["scenarios"]["bear"][2]
            numbers_payload = {
                "base": {
                    "revenue": spec["revenue"],
                    "margin": spec["margin"],
                    "shares": spec["shares_m"],
                    "as_of": facts_as_of,
                    "price": spec["price"],
                },
                "policy": {"discount_rate": spec["discount_rate"], "terminal_growth": 0.025},
                "scenarios": {
                    sname: {
                        "revenue_growth": g,
                        "fcf_margin": m,
                        "value_low": vlo,
                        "value_mid": vmid,
                        "value_high": vhi,
                        "implied_return": iret,
                        "probability": prob,
                    }
                    for sname, (prob, vlo, vmid, vhi, iret, g, m) in spec["scenarios"].items()
                },
                "comparison": {
                    "weighted_value": spec["weighted_value"],
                    "weighted_change": round((spec["weighted_value"] - spec["price"]) / spec["price"], 4),
                },
                "margin_of_safety": {
                    "weighted": spec["mos_weighted"],
                    "no_growth": spec["mos_no_growth"],
                },
                "weighted_return": spec["weighted_return"],
                "reverse_dcf": {
                    "implied_growth": round(spec["scenarios"]["base"][5] - 0.028, 4),
                },
                "sensitivity": [
                    {
                        "variable": "fcf_margin",
                        "step": 0.02,
                        "mid": round(spec["scenarios"]["base"][2], 1),
                        "down": round(spec["scenarios"]["base"][2] * 0.89, 1),
                        "up": round(spec["scenarios"]["base"][2] * 1.11, 1),
                        "effect": 0.11,
                    },
                    {
                        "variable": "revenue_growth",
                        "step": 0.02,
                        "mid": round(spec["scenarios"]["base"][2], 1),
                        "down": round(spec["scenarios"]["base"][2] * 0.92, 1),
                        "up": round(spec["scenarios"]["base"][2] * 1.08, 1),
                        "effect": 0.08,
                    },
                    {
                        "variable": "discount_rate",
                        "step": 0.01,
                        "mid": round(spec["scenarios"]["base"][2], 1),
                        "down": round(spec["scenarios"]["base"][2] * 1.13, 1),
                        "up": round(spec["scenarios"]["base"][2] * 0.89, 1),
                        "effect": 0.12,
                    },
                ],
            }
            conn.execute(
                "INSERT INTO result (analysis_id, name, content) VALUES (?, 'numbers', ?)",
                (aid, json.dumps(numbers_payload, ensure_ascii=False)),
            )

            for sig_name, sig_val, sig_detail, sig_col in spec["signals"]:
                conn.execute(
                    "INSERT INTO signal (analysis_id, name, value, as_of, detail, color) VALUES (?, ?, ?, ?, ?, ?)",
                    (aid, sig_name, sig_val, facts_as_of, sig_detail, sig_col),
                )

            # Thesis & antithesis JSON arguments
            thesis_json = {
                "verdict": {"headline": spec["headline"], "conviction": "high" if spec["alert_level"] == 0 else "medium"},
                "business": {"summary": spec["intro"], "moat_type": "costes de cambio / nicho especializado"},
                "market_belief": "El mercado extrapola debilidad temporal de corto plazo frente a la generación de caja a 5 años.",
            }
            anti_json = {
                "main_danger": spec["questions"]["q7"],
                "resolution": "riesgo",
            }
            conn.execute(
                "INSERT INTO argument (analysis_id, kind, content, valid) VALUES (?, 'thesis', ?, 1)",
                (aid, json.dumps(thesis_json, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO argument (analysis_id, kind, content, valid) VALUES (?, 'antithesis', ?, 1)",
                (aid, json.dumps(anti_json, ensure_ascii=False)),
            )

            # Narrative parts (headline, intro, q2..q10)
            conn.execute(
                "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, 'headline', ?, ?, 'green', 1)",
                (aid, spec["headline"], spec["headline"]),
            )
            conn.execute(
                "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, 'intro', ?, ?, 'none', 1)",
                (aid, spec["intro"], spec["intro"]),
            )
            for qk, qtxt in spec["questions"].items():
                tone = "amber" if (tk == "KSTR" and qk in ("q7", "q8")) else "green"
                conn.execute(
                    "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, ?, ?, ?, ?, 1)",
                    (aid, qk, qtxt, qtxt, tone),
                )

            # Rules & latest rule checks
            for rkind, metric, op, thr, periods, desc, status, dl_days in spec["rules"]:
                dl = (today + timedelta(days=dl_days)).isoformat() if dl_days is not None else None
                rule_id = conn.execute(
                    "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, deadline, source) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'deep_demo')",
                    (aid, cik, rkind, metric, op, thr, periods, desc, fast_cut, dl),
                ).lastrowid
                conn.execute(
                    "INSERT INTO rule_check (rule_id, checked_at, cutoff, status, last_values) VALUES (?, ?, ?, ?, ?)",
                    (rule_id, f"{cut}T09:05:00", cut, status, json.dumps([thr * 1.15 if op == "<" else thr * 1.05])),
                )

            # Latest review row
            conn.execute(
                "INSERT INTO review "
                "(analysis_id, cik, reviewed_at, cutoff, reason, thesis_state, alert_level, alert_label, alert_cause, price, implied_return, mode, needs_llm_review) "
                "VALUES (?, ?, ?, ?, 'Seguimiento demo', ?, ?, ?, ?, ?, ?, 'llm', 0)",
                (
                    aid,
                    cik,
                    f"{cut}T09:05:00",
                    cut,
                    spec["thesis_state"],
                    spec["alert_level"],
                    spec["alert_label"],
                    spec["alert_cause"],
                    spec["price"],
                    spec["weighted_return"],
                ),
            )

            # Synthetic OHLCV + real Technical engine (positively correlated with SPY for realistic beta)
            daily_df = _synth_ohlcv(
                cut,
                end_price=spec["price"],
                start_price=spec["start_price_300d"],
                wave_amp=0.032 if sid != SMALL else 0.048,
                phase=0.2 + idx * 0.12,
                periods=300,
                base_vol=380_000 + idx * 95_000,
            )
            daily_df.to_csv(tech_cache / f"{tk}_daily.csv", index=False)
            price_series_by_ticker[tk] = dict(zip(daily_df["datetime"].tolist(), daily_df["close"].tolist()))

            pf_df = pd.DataFrame({
                "date": daily_df["datetime"],
                "close": daily_df["close"],
                "adj_close": daily_df["close"],
                "dividends": 0.0,
                "splits": 0.0,
            })
            pf_df.to_csv(pf_cache / f"{tk}_market.csv", index=False)

            profile = build_technical_profile(tk, daily_df, spy_df, cut, strategy_id=sid)
            deep_ctx = load_deep_context(conn, int(aid), cut)
            built_plan = build_position_plan(
                deep_ctx,
                profile,
                macro_contract,
                current_position_pct=0.5 if spec["in_portfolio"] else 0.0,
            )
            max_price = float(built_plan.get("max_acceptable_price") or min(base_low, spec["weighted_value"]))
            tech_explain = {
                "status": "done",
                "summary": (
                    f"Plan técnico de demostración para {tk}: precio actual ({spec['price']:.2f} $) por debajo del techo "
                    f"DEEP ({max_price:.2f} $), con zonas de interés escalonadas para limitar el riesgo de entrada."
                ),
                "execution_notes": [
                    f"Respetar el precio máximo aceptable DEEP de {max_price:.2f} $ antes de añadir capital.",
                    f"Zona atractiva orientativa en torno a {bear_mid:.2f} $–{spec['weighted_value'] * 0.85:.2f} $ según volatilidad.",
                ],
            }
            conn.execute(
                "INSERT INTO technical_plan "
                "(cik, strategy_id, ticker, analysis_id, analysis_mode, cutoff, config_version, price, "
                "max_acceptable_price, plan_status, regime, extension, technical_reliability, "
                "allow_average_down, allow_pyramiding, thesis_state, alert_level, macro_alert_level, "
                "profile_json, plan_json, explain_json, created_at) "
                "VALUES (?, ?, ?, ?, 'llm', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cik,
                    sid,
                    tk,
                    aid,
                    cut,
                    versions["technical"],
                    spec["price"],
                    max_price,
                    built_plan["plan_status"],
                    profile.get("regime", {}).get("label", "NEUTRAL"),
                    profile.get("extension", {}).get("label", "NORMAL"),
                    profile.get("reliability", "HIGH"),
                    1 if built_plan.get("allow_average_down") else 0,
                    1 if built_plan.get("allow_pyramiding") else 0,
                    spec["thesis_state"],
                    spec["alert_level"],
                    int(macro_contract.get("alert_level", 0) or 0),
                    json.dumps(profile, ensure_ascii=False),
                    json.dumps(built_plan, ensure_ascii=False),
                    json.dumps(tech_explain, ensure_ascii=False),
                    f"{cut}T09:10:00",
                ),
            )

        # 4. Portfolio open positions, trades, dividends & Journal snapshots
        open_positions: List[Tuple[int, Dict[str, Any], str]] = []
        all_dates = spy_df["datetime"].tolist()

        def _trading_date_days_ago(days_ago: int) -> str:
            target = (today - timedelta(days=days_ago)).isoformat()
            eligible = [d for d in all_dates if d <= target]
            return eligible[-1] if eligible else all_dates[0]

        for spec in specs:
            if not spec["in_portfolio"]:
                continue
            cik = spec["cik"]
            tk = spec["ticker"]
            sid = spec["strategy_id"]
            aid = analysis_ids[tk]
            buy_date = _trading_date_days_ago(int(spec["buy_days_ago"]))
            buy_px = float(spec["buy_price"])
            buy_fx = fx_map.get(buy_date, fx_now)
            pid = conn.execute(
                "INSERT INTO portfolio_position "
                "(cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48, status, target_weight, opened_at, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)",
                (
                    cik,
                    tk,
                    spec["name"],
                    sid,
                    spec["sic"],
                    spec["industry"],
                    spec["industry_ff48"],
                    spec["target_weight"],
                    buy_date,
                    f"Posición ficticia de demostración ({tk}).",
                ),
            ).lastrowid
            open_positions.append((int(pid), spec, buy_date))

            # Split ALDR entry into 2 tranches for realism
            if tk == "ALDR":
                tranches = [
                    (buy_date, 20.0, buy_px, buy_fx, "Tramo inicial tras análisis DEEP completo."),
                    (_trading_date_days_ago(52), 14.0, 96.40, fx_map.get(_trading_date_days_ago(52), fx_now), "Segundo tramo en apoyo técnico."),
                ]
            else:
                tranches = [(buy_date, float(spec["shares"]), buy_px, buy_fx, "Entrada inicial en zona de interés técnico.")]

            for tdate, sh, px, fx, tnote in tranches:
                cost_eur = round((sh * px + 2.0) / fx, 2)
                tid = conn.execute(
                    "INSERT INTO portfolio_trade "
                    "(position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, notes, created_at, cash_delta_eur) "
                    "VALUES (?, ?, ?, 'BUY', ?, ?, ?, ?, 2.0, ?, ?, ?)",
                    (pid, cik, tk, tdate, sh, px, fx, tnote, f"{tdate}T15:30:00", -cost_eur),
                ).lastrowid
                base_lo, base_mid, base_hi = spec["scenarios"]["base"][1:4]
                bear_mid = spec["scenarios"]["bear"][2]
                bull_mid = spec["scenarios"]["bull"][2]
                max_p = min(base_lo, spec["weighted_value"])
                conn.execute(
                    "INSERT INTO journal_trade_snapshot "
                    "(trade_id, position_id, cik, ticker, strategy_id, trade_date, entry_price_usd, fx_eurusd, "
                    "has_deep, analysis_id, deep_cutoff, deep_config_version, strategy_version, thesis_headline, "
                    "weighted_value_usd, bear_mid_usd, base_low_usd, base_mid_usd, base_high_usd, bull_mid_usd, "
                    "max_acceptable_price_usd, expected_return_at_entry, margin_of_safety_at_entry, discount_rate, "
                    "risk_level, strengths_summary, thesis_state_at_entry, alert_level_at_entry, alert_label_at_entry, "
                    "milestones_json, macro_context_line, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'bajo', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        tid,
                        pid,
                        cik,
                        tk,
                        sid,
                        tdate,
                        px,
                        fx,
                        aid,
                        fast_cut,
                        versions["deep"],
                        versions["fast"][sid],
                        spec["headline"],
                        spec["weighted_value"],
                        bear_mid,
                        base_lo,
                        base_mid,
                        base_hi,
                        bull_mid,
                        max_p,
                        round(spec["weighted_return"] + 0.015, 4),
                        round((spec["weighted_value"] - px) / spec["weighted_value"], 4),
                        spec["discount_rate"],
                        "4/5 fortalezas cumplidas",
                        "sana",
                        0,
                        "Sin alertas",
                        json.dumps([r[5] for r in spec["rules"] if r[0] == "base"], ensure_ascii=False),
                        "Calma · reparto estándar",
                        f"{tdate}T15:31:00",
                    ),
                )

            # Confirmed + proposed dividends for ALDR
            if spec["dividend_per_share"] > 0:
                ex1 = _trading_date_days_ago(38)
                pay1 = _trading_date_days_ago(24)
                gross1 = round(float(spec["shares"]) * spec["dividend_per_share"], 2)
                w1 = round(gross1 * 0.15, 2)
                conn.execute(
                    "INSERT INTO portfolio_dividend "
                    "(position_id, cik, ticker, ex_date, pay_date, shares_at_ex, amount_per_share_usd, "
                    "gross_usd, withholding_rate, withholding_usd, net_usd, fx_eurusd, status, source, created_at, decided_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.15, ?, ?, ?, 'confirmed', 'demo', ?, ?)",
                    (pid, cik, tk, ex1, pay1, spec["shares"], spec["dividend_per_share"], gross1, w1, round(gross1 - w1, 2), fx_map.get(pay1, fx_now), f"{ex1}T10:00:00", f"{pay1}T12:00:00"),
                )

        # 5. Historical closed position on BORL (for Journal post-sale evaluation) + active Watchlist item
        borl = next(s for s in specs if s["ticker"] == "BORL")
        closed_buy_d = _trading_date_days_ago(260)
        closed_sell_d = _trading_date_days_ago(195)
        closed_pid = conn.execute(
            "INSERT INTO portfolio_position "
            "(cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48, status, target_weight, opened_at, closed_at, close_reason, notes) "
            "VALUES (?, 'BORL', ?, ?, ?, ?, ?, 'closed', 0.10, ?, ?, 'precio por encima de valor', 'Cierre disciplinado tras superar el rango normal; vuelta a Watchlist tras corrección.')",
            (borl["cik"], borl["name"], VALUE, borl["sic"], borl["industry"], borl["industry_ff48"], closed_buy_d, closed_sell_d),
        ).lastrowid
        b_fx = fx_map.get(closed_buy_d, fx_now)
        s_fx = fx_map.get(closed_sell_d, fx_now)
        b_tid = conn.execute(
            "INSERT INTO portfolio_trade "
            "(position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, notes, created_at, cash_delta_eur) "
            "VALUES (?, ?, 'BORL', 'BUY', ?, 30, 74.50, ?, 2.0, 'Entrada inicial histórica (demo).', ?, ?)",
            (closed_pid, borl["cik"], closed_buy_d, b_fx, f"{closed_buy_d}T15:00:00", -round((30 * 74.50 + 2.0) / b_fx, 2)),
        ).lastrowid
        conn.execute(
            "INSERT INTO portfolio_trade "
            "(position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, exit_reason, notes, created_at, cash_delta_eur) "
            "VALUES (?, ?, 'BORL', 'SELL', ?, 30, 84.80, ?, 2.0, 'precio por encima de valor', 'Superó el techo del escenario normal.', ?, ?)",
            (closed_pid, borl["cik"], closed_sell_d, s_fx, f"{closed_sell_d}T16:10:00", round((30 * 84.80 - 2.0) / s_fx, 2)),
        )
        conn.execute(
            "INSERT INTO journal_trade_snapshot "
            "(trade_id, position_id, cik, ticker, strategy_id, trade_date, entry_price_usd, fx_eurusd, "
            "has_deep, analysis_id, deep_cutoff, deep_config_version, strategy_version, thesis_headline, "
            "weighted_value_usd, bear_mid_usd, base_low_usd, base_mid_usd, base_high_usd, bull_mid_usd, "
            "max_acceptable_price_usd, expected_return_at_entry, margin_of_safety_at_entry, discount_rate, "
            "risk_level, strengths_summary, thesis_state_at_entry, alert_level_at_entry, alert_label_at_entry, "
            "milestones_json, macro_context_line, created_at) "
            "VALUES (?, ?, ?, 'BORL', ?, ?, 62.50, ?, 1, ?, ?, ?, ?, ?, 84.8, 61.0, 78.0, 86.5, 95.0, 105.0, 78.0, 0.165, 0.263, 0.09, 'bajo', '3/5 fortalezas cumplidas', 'sana', 0, 'Sin alertas', '[]', 'Calma · reparto estándar', ?)",
            (b_tid, closed_pid, borl["cik"], VALUE, closed_buy_d, b_fx, analysis_ids["BORL"], fast_cut, versions["deep"], versions["fast"][VALUE], borl["headline"], f"{closed_buy_d}T15:01:00"),
        )

        # Active Watchlist item for BORL
        conn.execute(
            "INSERT INTO watchlist_item "
            "(cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48, status, target_price, target_weight, notes, added_at) "
            "VALUES (?, 'BORL', ?, ?, ?, ?, ?, 'active', 70.0, 0.10, 'En zona atractiva por debajo del techo DEEP; lista para dinero nuevo.', ?)",
            (borl["cik"], borl["name"], VALUE, borl["sic"], borl["industry"], borl["industry_ff48"], fast_cut),
        )

        # 6. Journal personal notes
        notes_rows = [
            (specs[0]["cik"], "ALDR", VALUE, open_positions[0][0], _trading_date_days_ago(40), "seguimiento", "Los consumibles siguen tirando del margen bruto pese a la pausa en pedidos de maquinaria pesada."),
            (specs[1]["cik"], "VLTR", MID, open_positions[1][0], _trading_date_days_ago(16), "hito", "Hito de margen operativo cumplido antes de plazo tras la adopción del módulo analítico."),
            (specs[2]["cik"], "KSTR", SMALL, open_positions[2][0], _trading_date_days_ago(6), "riesgo", "Aumento temporal de inventarios en el último 10-Q; no promediar hasta comprobar normalización en el siguiente trimestre."),
        ]
        for cik, tk, sid, pid, ndate, tag, content in notes_rows:
            conn.execute(
                "INSERT INTO journal_note (cik, ticker, strategy_id, position_id, note_date, tag, content, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (cik, tk, sid, pid, ndate, tag, content, f"{ndate}T18:00:00"),
            )

        # 7. Portfolio daily snapshots (last 115 trading days) for TWR vs SPY chart
        snap_dates = all_dates[-115:]
        spy0 = float(spy_df.loc[spy_df["datetime"] == snap_dates[0], "close"].iloc[0])
        fx0 = fx_map[snap_dates[0]]
        for idx_d, d in enumerate(snap_dates):
            fx_d = fx_map[d]
            total_usd = 0.0
            cost_usd = 0.0
            cost_eur = 0.0
            n_pos = 0
            for _, spec, bdate in open_positions:
                if d < bdate:
                    continue
                n_pos += 1
                px_d = price_series_by_ticker[spec["ticker"]][d]
                sh_d = float(spec["shares"])
                if spec["ticker"] == "ALDR" and d < _trading_date_days_ago(52):
                    sh_d = 20.0
                total_usd += sh_d * px_d
                cost_usd += sh_d * float(spec["buy_price"])
                cost_eur += (sh_d * float(spec["buy_price"])) / fx_map.get(bdate, fx_d)
            if total_usd <= 0:
                continue
            total_eur = total_usd / fx_d
            twr_usd = (total_usd - cost_usd) / max(1.0, cost_usd)
            twr_eur = (total_eur - cost_eur) / max(1.0, cost_eur)
            spy_d = float(spy_df.loc[spy_df["datetime"] == d, "close"].iloc[0])
            spy_twr_usd = (spy_d / spy0) - 1.0
            spy_twr_eur = ((spy_d / fx_d) / (spy0 / fx0)) - 1.0
            conn.execute(
                "INSERT OR REPLACE INTO portfolio_snapshot "
                "(as_of, total_value_usd, total_value_eur, cost_basis_usd, cost_basis_eur, "
                "dividends_net_usd, dividends_net_eur, twr_usd, twr_eur, spy_twr_usd, spy_twr_eur, "
                "mwr_usd, mwr_eur, weighted_expected_return, deep_coverage_weight, weighted_beta, fx_eurusd, positions_count) "
                "VALUES (?, ?, ?, ?, ?, 12.14, 11.20, ?, ?, ?, ?, ?, ?, 0.139, 1.0, 0.94, ?, ?)",
                (
                    d,
                    round(total_usd, 2),
                    round(total_eur, 2),
                    round(cost_usd, 2),
                    round(cost_eur, 2),
                    round(twr_usd, 4),
                    round(twr_eur, 4),
                    round(spy_twr_usd, 4),
                    round(spy_twr_eur, 4),
                    round(twr_usd * 0.96, 4),
                    round(twr_eur * 0.96, 4),
                    fx_d,
                    n_pos,
                ),
            )

        # 8. Monitoring events, news, calendar events & review_run
        events = [
            (
                specs[2]["cik"], SMALL, "KSTR", "deep_alert_watch", "trigger", "deep_check",
                (today - timedelta(days=3)).isoformat(), "demo-kstr-watch",
                "KSTR · Vigilancia Nivel 1: aumento temporal de inventarios en 10-Q",
                "Un solo grupo de seguimiento en observación (caja/circulante). La demanda sigue en rango; sin doble confirmación.",
                1, "unread",
            ),
            (
                specs[1]["cik"], MID, "VLTR", "milestone_met", "positive", "deep_check",
                (today - timedelta(days=5)).isoformat(), "demo-vltr-ms",
                "VLTR · Hito DEEP cumplido: margen operativo consolidado por encima del 23 %",
                "El módulo analítico mejora el apalancamiento operativo antes del plazo previsto.",
                0, "unread",
            ),
            (
                specs[0]["cik"], VALUE, "ALDR", "insider_buy", "positive", "sec_form4",
                (today - timedelta(days=8)).isoformat(), "demo-aldr-f4",
                "ALDR · Compra en mercado abierto del director financiero (Form 4)",
                "Adquisición discrecional de acciones en mercado abierto comunicada a la SEC (dato ficticio de demostración).",
                0, "read",
            ),
            (
                borl["cik"], VALUE, "BORL", "watchlist_attractive", "context", "technical",
                (today - timedelta(days=2)).isoformat(), "demo-borl-wl",
                "BORL · Entrada en zona atractiva de Watchlist bajo techo DEEP",
                "Cotización actual (68,40 $) con un 19 % de descuento frente al valor ponderado estimado.",
                0, "unread",
            ),
        ]
        for cik, sid, tk, etype, sev, src, edate, dkey, title, detail, rec_deep, st_ev in events:
            conn.execute(
                "INSERT INTO monitoring_event "
                "(cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, detail, recommends_deep, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cik, sid, tk, etype, sev, src, edate, f"{cut}T09:15:00", dkey, title, detail, rec_deep, st_ev),
            )

        news_items = [
            (specs[0]["cik"], "ALDR", (today - timedelta(days=2)).isoformat(), "Industrial Wire (Demo)", "Alder Precision firma contrato plurianual de consumibles con fabricantes aeroespaciales", "El acuerdo amplía la cartera recurrente para los próximos cuatro ejercicios.", "demo-news-1"),
            (specs[0]["cik"], "ALDR", (today - timedelta(days=9)).isoformat(), "Market Digest (Demo)", "Alder Precision amplía su programa de recompra de acciones en 120 M$", "La compañía mantiene su política de asignar caja excedente con disciplina de valoración.", "demo-news-2"),
            (specs[1]["cik"], "VLTR", (today - timedelta(days=3)).isoformat(), "Cloud Journal (Demo)", "Veltro Cloud presenta nueva suite de automatización con adopción inicial del 18 % de su base", "Los clientes actuales amplían módulos sin incremento relevante del coste comercial.", "demo-news-3"),
            (specs[1]["cik"], "VLTR", (today - timedelta(days=11)).isoformat(), "Tech Brief (Demo)", "Veltro renueva contrato marco con tres operadores financieros estadounidenses", "Retención neta estimada estable por encima del 115 %.", "demo-news-4"),
            (specs[2]["cik"], "KSTR", (today - timedelta(days=4)).isoformat(), "MedTech Daily (Demo)", "Kestrel BioMetrics acumula inventario preventivo ante lanzamiento de nueva línea ambulatoria", "La dirección prevé normalizar el circulante en dos trimestres.", "demo-news-5"),
            (specs[2]["cik"], "KSTR", (today - timedelta(days=12)).isoformat(), "Health Sector (Demo)", "Dos redes clínicas regionales adoptan los sensores remotos de Kestrel", "Incremento de clínicas activas del 22 % interanual.", "demo-news-6"),
            (borl["cik"], "BORL", (today - timedelta(days=5)).isoformat(), "Freight Monitor (Demo)", "Boreal Logistics mantiene ocupación del 94 % en rutas refrigeradas dedicadas", "Los contratos dedicados compensan la debilidad puntual de tarifas spot.", "demo-news-7"),
        ]
        for cik, tk, pdate, src, hl, sm, dkey in news_items:
            conn.execute(
                "INSERT INTO company_news (cik, ticker, published_at, source, headline, summary, url, category, dedup_key, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '', 'company', ?, ?)",
                (cik, tk, pdate, src, hl, sm, dkey, f"{cut}T09:15:00"),
            )

        cal_events = [
            (specs[0]["cik"], "ALDR", VALUE, "earnings", (today + timedelta(days=5)).isoformat(), "amc", "confirmed", "finnhub", "Resultados trimestrales de ALDR", "Publicación de resultados al cierre de sesión (demo).", "demo-cal-aldr-earn"),
            (specs[2]["cik"], "KSTR", SMALL, "milestone", (today + timedelta(days=9)).isoformat(), "", "confirmed", "deep_rule", "Hito DEEP · KSTR (margen bruto ≥ 64 %)", "Comprobar margen bruto tras lanzamiento de sensores.", "demo-cal-kstr-ms"),
            (specs[1]["cik"], "VLTR", MID, "milestone", (today + timedelta(days=11)).isoformat(), "", "confirmed", "deep_rule", "Hito DEEP · VLTR (crecimiento orgánico ≥ 13 %)", "Verificar retención neta y adopción de módulos.", "demo-cal-vltr-ms"),
            (borl["cik"], "BORL", VALUE, "earnings", (today + timedelta(days=12)).isoformat(), "bmo", "estimated", "sec_cadence", "Resultados estimados de BORL", "Fecha estimada según cadencia histórica SEC (demo).", "demo-cal-borl-earn"),
            (specs[0]["cik"], "ALDR", VALUE, "ex_dividend", (today + timedelta(days=14)).isoformat(), "", "confirmed", "yahoo", "Ex-dividendo de ALDR (0,42 $/acc.)", "Dividendo trimestral ordinario (demo).", "demo-cal-aldr-div"),
            (specs[2]["cik"], "KSTR", SMALL, "earnings", (today + timedelta(days=21)).isoformat(), "amc", "estimated", "sec_cadence", "Resultados estimados de KSTR", "Clave para confirmar normalización de inventarios (demo).", "demo-cal-kstr-earn"),
        ]
        for cik, tk, sid, etype, edate, thint, st_c, src, title, detail, dkey in cal_events:
            conn.execute(
                "INSERT INTO calendar_event "
                "(cik, ticker, strategy_id, event_type, event_date, time_hint, status, source, title, detail, dedup_key, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cik, tk, sid, etype, edate, thint, st_c, src, title, detail, dkey, f"{cut}T09:15:00"),
            )

        rr_id = conn.execute(
            "INSERT INTO review_run "
            "(kind, cutoff, started_at, finished_at, total_targets, price_only_count, deep_required_count, unchanged_count, summary_json) "
            "VALUES ('macro_general', ?, ?, ?, 4, 2, 1, 1, ?)",
            (cut, f"{cut}T09:00:00", f"{cut}T09:00:04", json.dumps({"demo": True})),
        ).lastrowid
        rr_items = [
            (specs[0]["cik"], VALUE, "ALDR", "price_only", "Precio actualizado sin nuevos informes SEC.", specs[0]["price"], specs[0]["weighted_return"]),
            (specs[1]["cik"], MID, "VLTR", "unchanged", "Tesis reforzada y dentro de márgenes previstos.", specs[1]["price"], specs[1]["weighted_return"]),
            (specs[2]["cik"], SMALL, "KSTR", "deep_required", "Vigilancia Nivel 1 por inventarios en último 10-Q.", specs[2]["price"], specs[2]["weighted_return"]),
            (borl["cik"], VALUE, "BORL", "entry_level_hit", "Precio en zona atractiva de Watchlist bajo techo DEEP.", borl["price"], borl["weighted_return"]),
        ]
        for cik, sid, tk, outcome, detail, px, eret in rr_items:
            conn.execute(
                "INSERT INTO review_run_item (review_run_id, cik, strategy_id, ticker, outcome, detail, price_usd, expected_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rr_id, cik, sid, tk, outcome, detail, px, eret),
            )

        # 9. Demo user settings (mechanical mode safe defaults + liquid cash in EUR)
        user_settings.save(
            conn,
            {
                "deep_llm_mode": "none",
                "cash_eur": 24500.0,
            },
        )
        conn.execute(
            "INSERT OR REPLACE INTO monitoring_meta (key, value, updated_at) VALUES ('last_weekly_review', ?, ?)",
            ((today - timedelta(days=7)).isoformat(), f"{cut}T09:00:00"),
        )
        state.sync_all_states(conn, as_of=cut)
        conn.commit()
    finally:
        conn.close()

    return {
        "data_dir": str(data_dir),
        "db_path": str(db_file),
        "cutoff": cut,
        "tickers": [s["ticker"] for s in specs],
    }
