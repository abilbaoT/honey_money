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
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src import i18n, state, user_settings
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
    alert_label = str(contract.get("alert_label") or i18n.choose("Calma", "Calm"))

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
        "plain_reading": i18n.choose(
            "Entorno de mercado en calma relativa (datos ficticios de demostración): "
            "los tipos reales están en zona intermedia, los diferenciales de crédito no muestran estrés "
            "y el S&P 500 cotiza por encima de su media de 200 sesiones.",
            "Relatively calm market backdrop (synthetic demo data): "
            "real yields sit in a neutral zone, credit spreads show no stress, "
            "and the S&P 500 trades above its 200-day moving average.",
        ),
        "events_and_risks": [
            {
                "event": i18n.choose(
                    "Diferenciales de crédito High Yield y BBB contenidos",
                    "High Yield and BBB credit spreads remain contained",
                ),
                "why_it_matters": i18n.choose(
                    "Mientras el crédito permanezca estable, las tres estrategias operan con sus pesos habituales.",
                    "As long as credit remains stable, all three strategies operate near their standard weights.",
                ),
                "evidence": ["N1"],
                "sources": [{
                    "date": cutoff,
                    "source": "Demo Macro",
                    "headline": i18n.choose(
                        "Crédito corporativo estable sin ensanchamiento relevante (demo).",
                        "Corporate credit stays steady with no material widening (demo).",
                    ),
                }],
            },
        ],
        "what_would_change": [
            i18n.choose(
                "Si el diferencial High Yield supera el 4,5 % o sube más de 1 punto en un trimestre, conviene activar cautela.",
                "If High Yield spreads move above 4.5% or widen by more than 1 point in a quarter, shift to caution.",
            ),
            i18n.choose(
                "Si el VIX supera 25 puntos con el S&P 500 bajo la media de 200 sesiones, se sugiere revisar la Watchlist por tramos.",
                "If VIX rises above 25 with the S&P 500 below its 200-day SMA, review Watchlist names in staged tranches.",
            ),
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
    """Specifications for the four completely fictional US companies (localized to active language)."""
    c = i18n.choose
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
                c("Rentabilidad", "Profitability"): 90.5,
                c("Balance y estabilidad", "Balance & stability"): 89.0,
                c("Trato al accionista", "Shareholder friendliness"): 87.2,
                c("Crecimiento", "Growth"): 84.0,
                c("Conversión a caja", "Cash conversion"): 91.5,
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
            "headline": c(
                "Fabricante industrial con caja recurrente y valoración por debajo de su valor sin crecimiento.",
                "Industrial manufacturer with recurring cash flow trading below its no-growth value.",
            ),
            "intro": c(
                "Alder Precision Tools diseña y vende herramienta de precisión y consumibles industriales en EE. UU. "
                "El negocio genera caja de mantenimiento estable tras SBC y cotiza con descuento frente a un escenario normal prudente.",
                "Alder Precision Tools designs and supplies precision tooling and industrial consumables in the US. "
                "The business generates steady maintenance cash flow after SBC and trades at a discount to a conservative base case.",
            ),
            "questions": {
                "q2": c(
                    "Retorno sobre capital elevado y margen bruto estable durante cinco ejercicios, con deuda neta prácticamente nula.",
                    "High return on capital and steady gross margin across five fiscal years, with virtually zero net debt.",
                ),
                "q3": c(
                    "El precio actual descuenta apenas un 2,1 % de crecimiento anual de ventas, muy por debajo de su media histórica.",
                    "The current price implies just 2.1% annual sales growth, well below its historical average.",
                ),
                "q4": c(
                    "El mercado penaliza una pausa temporal en pedidos de maquinaria pesada mientras los consumibles mantienen el margen.",
                    "The market penalizes a temporary pause in heavy-machinery orders while consumables hold margins steady.",
                ),
                "q5": c(
                    "Los consumibles recurrentes representan el 62 % de los ingresos y amortiguan el ciclo industrial.",
                    "Recurring consumables account for 62% of revenue and cushion the industrial cycle.",
                ),
                "q6": c(
                    "Dirección con diez años de historial disciplinado: recompras por debajo de valor intrínseco y sin grandes compras.",
                    "Management has a ten-year disciplined record: share buybacks below intrinsic value and no large acquisitions.",
                ),
                "q7": c(
                    "Riesgo principal: recesión industrial prolongada que comprima volúmenes y utilización de planta dos ejercicios seguidos.",
                    "Main risk: a prolonged industrial downturn compressing volumes and plant utilization for two consecutive years.",
                ),
                "q8": c(
                    "Escenario normal estimado en 118–140 $ por acción (rentabilidad anual implícita estimada del 13,6 %).",
                    "Estimated normal scenario range of $118–$140 per share (estimated 13.6% annualized implied return).",
                ),
                "q9": c(
                    "Reglas medibles de invalidación sobre caída acumulada de ingresos y margen bruto por debajo del 39 %.",
                    "Measurable invalidation rules on cumulative sales decline and gross margin falling below 39%.",
                ),
                "q10": c(
                    "Rentabilidad ponderada estimada del 13,4 % anual, claramente por encima de la tasa exigida del 9 %.",
                    "Estimated weighted return of 13.4% per year, clearly above the 9% required hurdle rate.",
                ),
            },
            "signals": [
                ("maintenance_fcf_margin", 0.172, c("17,2 % de caja de mantenimiento tras SBC", "17.2% maintenance cash margin after SBC"), "green"),
                ("net_debt_to_ebit", -0.25, c("Caja neta equivalente a 0,25× EBIT", "Net cash equal to 0.25x EBIT"), "green"),
                ("gross_margin_3y_change", 0.008, c("Margen bruto +0,8 pts en 3 años", "Gross margin +0.8 pts over 3 years"), "green"),
                ("sbc_to_revenue", 0.011, c("SBC controlado (1,1 % de ventas)", "Controlled SBC (1.1% of sales)"), "green"),
                ("roic_5y_median", 0.215, c("ROIC mediano 5 años del 21,5 %", "5-year median ROIC of 21.5%"), "green"),
                ("revenue_growth_3y", 0.072, c("Ventas por acción +7,2 % anual (3 años)", "Sales per share +7.2%/yr (3 years)"), "green"),
            ],
            "rules": [
                ("invalidation", "gross_margin", "<", 0.39, 2, c("Margen bruto por debajo del 39 % durante dos trimestres seguidos.", "Gross margin below 39% for two consecutive quarters."), "OK", None),
                ("invalidation", "revenue_yoy", "<", -0.06, 2, c("Caída interanual de ventas superior al 6 % en dos trimestres consecutivos.", "Year-over-year sales drop exceeding 6% for two consecutive quarters."), "OK", None),
                ("base", "revenue_yoy", ">=", 0.05, 1, c("Recuperación del crecimiento de pedidos de consumibles por encima del 5 % anual.", "Consumables order growth recovering above 5% year-over-year."), "PENDING", 18),
            ],
            "thesis_state": "intact",
            "alert_level": 0,
            "alert_label": c("Sin alertas", "No alerts"),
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
                c("Rentabilidad del capital", "Return on capital"): 92.8,
                c("Ventaja competitiva", "Competitive moat"): 93.4,
                c("Calidad del crecimiento", "Growth quality"): 88.6,
                c("Balance", "Balance sheet"): 90.0,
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
            "headline": c(
                "Software de infraestructura de misión crítica con altos costes de cambio y reinversión orgánica.",
                "Mission-critical infrastructure software with high switching costs and organic reinvestment.",
            ),
            "intro": c(
                "Veltro Cloud Systems ofrece software de observabilidad y automatización para centros de datos medianos y grandes. "
                "Su retención neta sostenida y su bajo endeudamiento permiten reinvertir caja a retornos altos sin depender de adquisiciones.",
                "Veltro Cloud Systems provides observability and automation software for mid-sized and large data centers. "
                "Sustained net retention and low leverage allow high-return organic reinvestment without relying on acquisitions.",
            ),
            "questions": {
                "q2": c(
                    "Margen bruto del 78 % y ROIIC a tres años superior al 24 %, con caja neta en balance.",
                    "78% gross margin and 3-year ROIIC above 24%, backed by net cash on the balance sheet.",
                ),
                "q3": c(
                    "El precio actual descuenta un crecimiento anual compuesto cercano al 10,8 % durante cinco años, inferior a su ritmo orgánico reciente.",
                    "Current pricing implies roughly 10.8% annualized 5-year growth, below its recent organic pace.",
                ),
                "q4": c(
                    "Costes de cambio altos por integración directa en los despliegues críticos del cliente.",
                    "High switching costs from deep integration into customers' mission-critical deployments.",
                ),
                "q5": c(
                    "Los dos módulos nuevos aportan expansión de ingresos dentro de la base instalada sin disparar el gasto comercial.",
                    "Two new modules expand wallet share across the installed base without inflating sales spend.",
                ),
                "q6": c(
                    "Crecimiento 100 % orgánico, SBC decreciente sobre ventas y guía anual cumplida en los últimos seis trimestres.",
                    "100% organic growth, declining SBC as a share of sales, and annual guidance met over the past six quarters.",
                ),
                "q7": c(
                    "Riesgo principal: desaceleración simultánea de clientes medianos y presión de precios de proveedores cloud.",
                    "Main risk: simultaneous mid-market slowdown and pricing pressure from hyperscale cloud providers.",
                ),
                "q8": c(
                    "Seguimiento centrado en retención neta y margen operativo tras SBC.",
                    "Monitoring focused on net retention and operating margin after SBC.",
                ),
                "q9": c(
                    "Escenario normal estimado en 176–212 $ por acción (rentabilidad anual implícita estimada del 12,9 %).",
                    "Estimated normal scenario range of $176–$212 per share (estimated 12.9% annualized implied return).",
                ),
                "q10": c(
                    "Rentabilidad ponderada del 12,8 % anual frente a la tasa exigida del 10 % en Compounders.",
                    "Estimated weighted return of 12.8% per year vs. the 10% required hurdle rate for Compounders.",
                ),
            },
            "signals": [
                ("roiic_3y", 0.246, c("ROIIC 3 años del 24,6 %", "3-year ROIIC of 24.6%"), "green"),
                ("gross_margin_3y_change", 0.015, c("Margen bruto +1,5 pts en 3 años", "Gross margin +1.5 pts over 3 years"), "green"),
                ("net_debt_to_ebit", -0.85, c("Posición de caja neta holgada", "Comfortable net cash position"), "green"),
                ("acquisitions_to_revenue_3y", 0.02, c("Crecimiento prácticamente orgánico", "Virtually all organic growth"), "green"),
                ("sbc_to_revenue", 0.058, c("SBC contenido y bajando respecto a ventas", "Contained SBC trending lower vs. sales"), "amber"),
                ("revenue_per_share_3y", 0.152, c("Ventas por acción +15,2 % anual", "Sales per share +15.2%/yr"), "green"),
            ],
            "rules": [
                ("invalidation", "revenue_yoy", "<", 0.08, 2, c("Crecimiento interanual de ventas por debajo del 8 % en dos trimestres seguidos.", "Year-over-year sales growth below 8% for two consecutive quarters."), "OK", None),
                ("invalidation", "operating_margin", "<", 0.18, 2, c("Margen operativo por debajo del 18 % tras SBC durante dos trimestres.", "Operating margin below 18% after SBC for two consecutive quarters."), "OK", None),
                ("base", "operating_margin", ">=", 0.23, 1, c("Consolidar margen operativo por encima del 23 % con el nuevo módulo analítico.", "Consolidate operating margin above 23% with the new analytics module."), "MET", -10),
                ("base", "revenue_yoy", ">=", 0.13, 1, c("Mantener crecimiento orgánico ≥ 13 % en clientes empresariales.", "Maintain organic enterprise growth >= 13%."), "PENDING", 11),
            ],
            "thesis_state": "strengthened",
            "alert_level": 0,
            "alert_label": c("Sin alertas", "No alerts"),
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
                c("Calidad del crecimiento", "Growth quality"): 88.0,
                c("Inflexión y I+D", "Inflection & R&D"): 85.5,
                c("Economía unitaria", "Unit economics"): 86.2,
                c("Disciplina financiera", "Financial discipline"): 84.3,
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
            "headline": c(
                "Sensores médicos de monitorización remota con fuerte asimetría alcista y vigilancia puntual en inventarios.",
                "Remote medical monitoring sensors with strong upside asymmetry and targeted inventory watch.",
            ),
            "intro": c(
                "Kestrel BioMetrics fabrica sensores reutilizables y parches de diagnóstico para clínicas ambulatorias. "
                "Ya ha superado el punto de equilibrio operativo y mantiene caja neta, aunque el último trimestre exige vigilar la rotación de inventarios.",
                "Kestrel BioMetrics builds reusable sensors and diagnostic patches for outpatient clinics. "
                "It has already crossed operating breakeven with net cash, though the latest quarter warrants watching inventory turnover.",
            ),
            "questions": {
                "q2": c(
                    "Ingresos creciendo al 19 % anual con 11 % de ventas reinvertido en I+D y margen bruto del 64 %.",
                    "Revenue growing 19% annually with 11% of sales reinvested in R&D and a 64% gross margin.",
                ),
                "q3": c(
                    "El precio actual ofrece una relación alcista/bajista cercana a 2,8× si la expansión hospitalaria cumple el guion.",
                    "Current pricing offers roughly 2.8x bull/bear asymmetry if clinic expansion tracks the plan.",
                ),
                "q4": c(
                    "Modelo de equipo instalado + fungibles recurrentes que mejora la visibilidad de márgenes.",
                    "Installed base plus recurring consumables model improving margin visibility.",
                ),
                "q5": c(
                    "Sin deuda financiera relevante y más de 30 meses de colchón de liquidez para financiar el crecimiento.",
                    "No meaningful financial debt and over 30 months of liquidity cushion to fund growth.",
                ),
                "q6": c(
                    "Dilución anual contenida (1,8 %) y cero adquisiciones de gran tamaño en los últimos tres ejercicios.",
                    "Contained annual dilution (1.8%) and zero large acquisitions over the past three fiscal years.",
                ),
                "q7": c(
                    "Riesgo principal: retraso en homologación de dos redes clínicas y acumulación temporal de inventario.",
                    "Main risk: certification delays at two clinic networks and temporary inventory buildup.",
                ),
                "q8": c(
                    "Un solo grupo de seguimiento en vigilancia (inventarios/caja); la demanda sigue firme y no hay doble confirmación.",
                    "Only one tracking group on watch (inventory/cash); demand stays solid with no dual confirmation.",
                ),
                "q9": c(
                    "Escenario normal estimado en 41,5–53,5 $ por acción (rentabilidad anual implícita estimada del 16,8 %).",
                    "Estimated normal scenario range of $41.5–$53.5 per share (estimated 16.8% annualized implied return).",
                ),
                "q10": c(
                    "Rentabilidad ponderada del 16,9 % anual frente a la tasa exigida del 11 % en Small Caps.",
                    "Estimated weighted return of 16.9% per year vs. the 11% required hurdle rate for Small Caps.",
                ),
            },
            "signals": [
                ("revenue_growth_yoy", 0.192, c("Crecimiento interanual de ventas del 19,2 %", "Year-over-year sales growth of 19.2%"), "green"),
                ("gross_margin_3y_change", 0.012, c("Margen bruto +1,2 pts en 3 años", "Gross margin +1.2 pts over 3 years"), "green"),
                ("acquisitions_to_revenue_3y", 0.0, c("Sin crecimiento comprado", "No acquired growth"), "green"),
                ("dilution_3y", 0.018, c("Dilución moderada (1,8 % anual)", "Moderate dilution (1.8%/yr)"), "green"),
                ("working_capital_drift", 0.048, c("Aumento puntual de inventarios (+4,8 % sobre ventas)", "Temporary inventory buildup (+4.8% of sales)"), "amber"),
                ("net_debt_to_ebit", -1.40, c("Caja neta holgada", "Comfortable net cash"), "green"),
            ],
            "rules": [
                ("invalidation", "revenue_yoy", "<", 0.10, 2, c("Crecimiento interanual de ventas por debajo del 10 % en dos trimestres.", "Year-over-year sales growth below 10% for two quarters."), "OK", None),
                ("invalidation", "fcf_margin", "<", 0.05, 2, c("Margen de caja libre por debajo del 5 % dos trimestres seguidos por inventarios.", "Free cash flow margin below 5% for two consecutive quarters due to inventory."), "WATCH", None),
                ("base", "gross_margin", ">=", 0.64, 1, c("Mantener margen bruto ≥ 64 % tras la entrada del nuevo lote de sensores.", "Maintain gross margin >= 64% after launching the new sensor batch."), "PENDING", 9),
            ],
            "thesis_state": "weakened",
            "alert_level": 1,
            "alert_label": c("Vigilancia · Nivel 1", "Watch · Level 1"),
            "alert_cause": c(
                "Un solo grupo en observación (capital circulante/caja) tras el último 10-Q; la demanda sigue en rango.",
                "Single group on watch (working capital/cash) after the latest 10-Q; demand remains on track.",
            ),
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
                c("Rentabilidad", "Profitability"): 85.0,
                c("Balance y estabilidad", "Balance & stability"): 84.8,
                c("Trato al accionista", "Shareholder friendliness"): 86.5,
                c("Crecimiento", "Growth"): 79.0,
                c("Conversión a caja", "Cash conversion"): 85.8,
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
            "headline": c(
                "Operador de logística refrigerada en rango atractivo tras corregir desde máximos.",
                "Cold-chain logistics operator in attractive range after pulling back from highs.",
            ),
            "intro": c(
                "Boreal Logistics opera rutas dedicadas de cadena de frío con contratos indexados a combustible. "
                "Tras una caída sectorial de corto plazo, cotiza claramente por debajo de su precio máximo aceptable en Watchlist.",
                "Boreal Logistics runs dedicated cold-chain routes under fuel-indexed contracts. "
                "After a short-term sector pullback, it trades clearly below its maximum acceptable Watchlist ceiling.",
            ),
            "questions": {
                "q2": c(
                    "Contratos plurianuales de cadena de frío con alta ocupación y retorno sobre capital del 17 %.",
                    "Multi-year cold-chain contracts with high fleet utilization and a 17% return on capital.",
                ),
                "q3": c(
                    "El precio actual de 68,4 $ cotiza con un 19 % de descuento frente al valor ponderado estimado.",
                    "At $68.4, shares trade at a 19% discount to the estimated weighted value.",
                ),
                "q4": c(
                    "Normalización temporal de tarifas spot de transporte que pesa sobre el sentimiento del sector.",
                    "Temporary spot freight rate normalization weighing on sector sentiment.",
                ),
                "q5": c(
                    "El 74 % de la flota trabaja bajo contratos dedicados menos sensibles al mercado spot.",
                    "74% of the fleet operates under dedicated contracts less exposed to spot rates.",
                ),
                "q6": c(
                    "Deuda neta inferior a 1,1× EBIT y política disciplinada de renovación de flota.",
                    "Net debt below 1.1x EBIT with a disciplined fleet renewal policy.",
                ),
                "q7": c(
                    "Riesgo principal: sobrecapacidad prolongada en transporte terrestre o subida salarial en conductores.",
                    "Main risk: prolonged trucking overcapacity or driver wage inflation.",
                ),
                "q8": c(
                    "Escenario normal estimado en 78–95 $ por acción (rentabilidad anual implícita estimada del 14,8 %).",
                    "Estimated normal scenario range of $78–$95 per share (estimated 14.8% annualized implied return).",
                ),
                "q9": c(
                    "Vigilar margen operativo por debajo del 11 % o caída de ocupación de flota.",
                    "Watch operating margin falling below 11% or declining fleet utilization.",
                ),
                "q10": c(
                    "Primera candidata en Watchlist para nuevo capital con una rentabilidad ponderada estimada del 14,6 %.",
                    "Top Watchlist candidate for new capital with an estimated 14.6% weighted return.",
                ),
            },
            "signals": [
                ("maintenance_fcf_margin", 0.121, c("12,1 % de caja de mantenimiento tras SBC", "12.1% maintenance cash margin after SBC"), "green"),
                ("net_debt_to_ebit", 0.92, c("Deuda neta moderada (0,92× EBIT)", "Moderate net debt (0.92x EBIT)"), "green"),
                ("gross_margin_3y_change", -0.004, c("Margen bruto estable (-0,4 pts en 3 años)", "Stable gross margin (-0.4 pts over 3 years)"), "green"),
                ("roic_5y_median", 0.172, c("ROIC mediano 5 años del 17,2 %", "5-year median ROIC of 17.2%"), "green"),
            ],
            "rules": [
                ("invalidation", "operating_margin", "<", 0.105, 2, c("Margen operativo por debajo del 10,5 % dos trimestres seguidos.", "Operating margin below 10.5% for two consecutive quarters."), "OK", None),
                ("base", "revenue_yoy", ">=", 0.04, 1, c("Renovación de contratos dedicados con crecimiento ≥ 4 %.", "Dedicated contract renewals with >= 4% growth."), "PENDING", 22),
            ],
            "thesis_state": "intact",
            "alert_level": 0,
            "alert_label": c("Sin alertas", "No alerts"),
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


def seed_demo_data(data_dir: Path, *, cutoff: Optional[str] = None, lang: Optional[str] = None) -> Dict[str, Any]:
    """Populates `data_dir` with a complete, self-contained fictional dataset in ES or EN."""
    code = i18n.normalize_lang(lang) or i18n.active_lang()
    with i18n.language_context(code):
        return _seed_demo_data_impl(data_dir, cutoff=cutoff, lang=code)


def _seed_demo_data_impl(data_dir: Path, *, cutoff: Optional[str] = None, lang: str = "es") -> Dict[str, Any]:
    c = i18n.choose
    data_dir.mkdir(parents=True, exist_ok=True)
    today = date.fromisoformat(cutoff) if cutoff else date.today()
    cut = today.isoformat()
    fast_cut = (today - timedelta(days=5)).isoformat()
    facts_as_of = (today - timedelta(days=18)).isoformat()
    versions = state.active_versions()
    specs = _demo_company_specs()

    db_file = data_dir / "federales.db"
    # Seed only a fresh directory, even when called outside the demo CLI.
    db_file.touch(exist_ok=False)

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
                    (aid, sname, prob, c("Probabilidades dinámicas Opción A (demo)", "Dynamic probabilities Option A (demo)"), vlo, vmid, vhi, iret),
                )
                conn.execute(
                    "INSERT INTO assumption (analysis_id, scenario, variable, year_from, year_to, value, rationale, evidence) "
                    "VALUES (?, ?, 'revenue_growth', 1, 5, ?, ?, ?)",
                    (aid, sname, g, c(f"Hipótesis de crecimiento del escenario {sname} (demo).", f"Revenue growth assumption for {sname} scenario (demo)."), c("10-K ficticio", "Fictional 10-K")),
                )
                conn.execute(
                    "INSERT INTO assumption (analysis_id, scenario, variable, year_from, year_to, value, rationale, evidence) "
                    "VALUES (?, ?, 'fcf_margin', 1, 5, ?, ?, ?)",
                    (aid, sname, m, c(f"Margen de flujo de caja estimado para escenario {sname} (demo).", f"Estimated free cash flow margin for {sname} scenario (demo)."), c("10-K ficticio", "Fictional 10-K")),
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

            # Synthetic verified 10-K document, fact, evidence inventory and cash quality (DEEP 3.7.0 contract)
            demo_doc_id = f"demo-{tk.lower()}-10k:7"
            demo_quote = f"{spec['headline']} {spec['intro']}"
            conn.execute(
                "INSERT OR REPLACE INTO document "
                "(id, cik, form, accession, section, items, filed_at, period_end, url, text_path, text_sha256, tokens) "
                "VALUES (?, ?, '10-K', ?, '7', '', ?, ?, 'https://example.invalid/demo-10k', '', 'demo', 100)",
                (demo_doc_id, cik, f"demo-{tk.lower()}-10k", facts_as_of, facts_as_of),
            )
            demo_fid = conn.execute(
                "INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
                "VALUES (?, 'demo', 0, 'business', 'fact', ?, ?, 1)",
                (demo_doc_id, spec["headline"], demo_quote),
            ).lastrowid
            demo_fref = f"F{demo_fid}"
            conn.execute(
                "INSERT INTO result (analysis_id, name, content) VALUES (?, 'evidence', ?)",
                (
                    aid,
                    json.dumps(
                        {
                            "documents": [demo_doc_id],
                            "facts": [int(demo_fid)],
                            "data": [],
                            "missing": [],
                            "confirmed_empty": [],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO result (analysis_id, name, content) VALUES (?, 'cash_quality', ?)",
                (
                    aid,
                    json.dumps(
                        {
                            "valuable": True,
                            "financial_activity": False,
                            "indicators": [],
                            "excluded_capex": [],
                            "config_version": versions["deep"],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )

            for sig_name, sig_val, sig_detail, sig_col in spec["signals"]:
                conn.execute(
                    "INSERT INTO signal (analysis_id, name, value, as_of, detail, color) VALUES (?, ?, ?, ?, ?, ?)",
                    (aid, sig_name, sig_val, facts_as_of, sig_detail, sig_col),
                )

            # Thesis & antithesis JSON arguments
            thesis_json = {
                "verdict": {"headline": spec["headline"], "conviction": "high" if spec["alert_level"] == 0 else "medium", "evidence": [demo_fref]},
                "business": {"summary": spec["intro"], "moat_type": c("costes de cambio / nicho especializado", "switching costs / specialized niche"), "evidence": [demo_fref]},
                "market_belief": c(
                    "El mercado extrapola debilidad temporal de corto plazo frente a la generación de caja a 5 años.",
                    "The market extrapolates temporary short-term softness against 5-year cash generation.",
                ),
            }
            anti_json = {
                "main_danger": spec["questions"]["q7"],
                "resolution": "risk",
            }
            conn.execute(
                "INSERT INTO argument (analysis_id, kind, content, valid) VALUES (?, 'thesis', ?, 1)",
                (aid, json.dumps(thesis_json, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO argument (analysis_id, kind, content, valid) VALUES (?, 'antithesis', ?, 1)",
                (aid, json.dumps(anti_json, ensure_ascii=False)),
            )

            # Narrative parts (headline, intro, q2..q10): templates mask numeric tokens as demo markers
            def _demo_tpl(txt: str) -> str:
                return re.sub(r"[+-]?\d+(?:[.,]\d+)?%?(?:-[a-zA-Z]+)?", "{D:demo}", txt)

            conn.execute(
                "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, 'headline', ?, ?, 'green', 1)",
                (aid, _demo_tpl(spec["headline"]), spec["headline"]),
            )
            conn.execute(
                "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, 'intro', ?, ?, 'none', 1)",
                (aid, _demo_tpl(spec["intro"]), spec["intro"]),
            )
            for qk, qtxt in spec["questions"].items():
                tone = "amber" if (tk == "KSTR" and qk in ("q7", "q8")) else "green"
                conn.execute(
                    "INSERT INTO narrative (analysis_id, part, template, text, tone, valid) VALUES (?, ?, ?, ?, ?, 1)",
                    (aid, qk, _demo_tpl(qtxt), qtxt, tone),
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
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'llm', 0)",
                (
                    aid,
                    cik,
                    f"{cut}T09:05:00",
                    cut,
                    c("Seguimiento demo", "Demo check"),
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
                "summary": c(
                    f"Plan técnico de demostración para {tk}: precio actual ({spec['price']:.2f} $) por debajo del techo "
                    f"DEEP ({max_price:.2f} $), con zonas de interés escalonadas para limitar el riesgo de entrada.",
                    f"Demo technical plan for {tk}: current price (${spec['price']:.2f}) sits below the DEEP ceiling "
                    f"(${max_price:.2f}), with staged support zones to limit entry risk.",
                ),
                "execution_notes": [
                    c(
                        f"Respetar el precio máximo aceptable DEEP de {max_price:.2f} $ antes de añadir capital.",
                        f"Respect the DEEP maximum acceptable price of ${max_price:.2f} before adding capital.",
                    ),
                    c(
                        f"Zona atractiva orientativa en torno a {bear_mid:.2f} $–{spec['weighted_value'] * 0.85:.2f} $ según volatilidad.",
                        f"Indicative attractive range around ${bear_mid:.2f}–${spec['weighted_value'] * 0.85:.2f} depending on volatility.",
                    ),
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
                    c(f"Posición ficticia de demostración ({tk}).", f"Fictional demo position ({tk})."),
                ),
            ).lastrowid
            open_positions.append((int(pid), spec, buy_date))

            # Split ALDR entry into 2 tranches for realism
            if tk == "ALDR":
                tranches = [
                    (buy_date, 20.0, buy_px, buy_fx, c("Tramo inicial tras análisis DEEP completo.", "Initial tranche after completed DEEP analysis.")),
                    (_trading_date_days_ago(52), 14.0, 96.40, fx_map.get(_trading_date_days_ago(52), fx_now), c("Segundo tramo en apoyo técnico.", "Second tranche at technical support.")),
                ]
            else:
                tranches = [(buy_date, float(spec["shares"]), buy_px, buy_fx, c("Entrada inicial en zona de interés técnico.", "Initial entry inside technical interest zone."))]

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
                        c("4/5 fortalezas cumplidas", "4/5 strengths met"),
                        "intact",
                        0,
                        c("Sin alertas", "No alerts"),
                        json.dumps([r[5] for r in spec["rules"] if r[0] == "base"], ensure_ascii=False),
                        c("Calma · reparto estándar", "Calm · standard allocation"),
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
            "VALUES (?, 'BORL', ?, ?, ?, ?, ?, 'closed', 0.10, ?, ?, 'precio_sobre_valor', ?)",
            (
                borl["cik"], borl["name"], VALUE, borl["sic"], borl["industry"], borl["industry_ff48"],
                closed_buy_d, closed_sell_d,
                c(
                    "Cierre disciplinado tras superar el rango normal; vuelta a Watchlist tras corrección.",
                    "Disciplined exit after exceeding normal range; returned to Watchlist after pullback.",
                ),
            ),
        ).lastrowid
        b_fx = fx_map.get(closed_buy_d, fx_now)
        s_fx = fx_map.get(closed_sell_d, fx_now)
        b_tid = conn.execute(
            "INSERT INTO portfolio_trade "
            "(position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, notes, created_at, cash_delta_eur) "
            "VALUES (?, ?, 'BORL', 'BUY', ?, 30, 74.50, ?, 2.0, ?, ?, ?)",
            (closed_pid, borl["cik"], closed_buy_d, b_fx, c("Entrada inicial histórica (demo).", "Historical initial entry (demo)."), f"{closed_buy_d}T15:00:00", -round((30 * 74.50 + 2.0) / b_fx, 2)),
        ).lastrowid
        conn.execute(
            "INSERT INTO portfolio_trade "
            "(position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, exit_reason, notes, created_at, cash_delta_eur) "
            "VALUES (?, ?, 'BORL', 'SELL', ?, 30, 84.80, ?, 2.0, 'precio_sobre_valor', ?, ?, ?)",
            (closed_pid, borl["cik"], closed_sell_d, s_fx, c("Superó el techo del escenario normal.", "Exceeded the normal scenario ceiling."), f"{closed_sell_d}T16:10:00", round((30 * 84.80 - 2.0) / s_fx, 2)),
        )
        conn.execute(
            "INSERT INTO journal_trade_snapshot "
            "(trade_id, position_id, cik, ticker, strategy_id, trade_date, entry_price_usd, fx_eurusd, "
            "has_deep, analysis_id, deep_cutoff, deep_config_version, strategy_version, thesis_headline, "
            "weighted_value_usd, bear_mid_usd, base_low_usd, base_mid_usd, base_high_usd, bull_mid_usd, "
            "max_acceptable_price_usd, expected_return_at_entry, margin_of_safety_at_entry, discount_rate, "
            "risk_level, strengths_summary, thesis_state_at_entry, alert_level_at_entry, alert_label_at_entry, "
            "milestones_json, macro_context_line, created_at) "
            "VALUES (?, ?, ?, 'BORL', ?, ?, 62.50, ?, 1, ?, ?, ?, ?, ?, 84.8, 61.0, 78.0, 86.5, 95.0, 105.0, 78.0, 0.165, 0.263, 0.09, 'low', ?, 'intact', 0, ?, '[]', ?, ?)",
            (
                b_tid, closed_pid, borl["cik"], VALUE, closed_buy_d, b_fx, analysis_ids["BORL"], fast_cut,
                versions["deep"], versions["fast"][VALUE], borl["headline"],
                c("3/5 fortalezas cumplidas", "3/5 strengths met"),
                c("Sin alertas", "No alerts"),
                c("Calma · reparto estándar", "Calm · standard allocation"),
                f"{closed_buy_d}T15:01:00",
            ),
        )

        # Active Watchlist item for BORL
        conn.execute(
            "INSERT INTO watchlist_item "
            "(cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48, status, target_price, target_weight, notes, added_at) "
            "VALUES (?, 'BORL', ?, ?, ?, ?, ?, 'active', 70.0, 0.10, ?, ?)",
            (
                borl["cik"], borl["name"], VALUE, borl["sic"], borl["industry"], borl["industry_ff48"],
                c(
                    "En zona atractiva por debajo del techo DEEP; lista para dinero nuevo.",
                    "In attractive range below the DEEP ceiling; ready for new capital.",
                ),
                fast_cut,
            ),
        )

        # 6. Journal personal notes
        notes_rows = [
            (specs[0]["cik"], "ALDR", VALUE, open_positions[0][0], _trading_date_days_ago(40), "seguimiento", c(
                "Los consumibles siguen tirando del margen bruto pese a la pausa en pedidos de maquinaria pesada.",
                "Consumables keep supporting gross margin despite the pause in heavy-machinery orders.",
            )),
            (specs[1]["cik"], "VLTR", MID, open_positions[1][0], _trading_date_days_ago(16), "tesis", c(
                "Hito de margen operativo cumplido antes de plazo tras la adopción del módulo analítico.",
                "Operating margin milestone achieved ahead of schedule after adoption of the analytics module.",
            )),
            (specs[2]["cik"], "KSTR", SMALL, open_positions[2][0], _trading_date_days_ago(6), "riesgo", c(
                "Aumento temporal de inventarios en el último 10-Q; no promediar hasta comprobar normalización en el siguiente trimestre.",
                "Temporary inventory rise in the latest 10-Q; do not average down until normalization is confirmed next quarter.",
            )),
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
                c("KSTR · Vigilancia Nivel 1: aumento temporal de inventarios en 10-Q", "KSTR · Watch Level 1: temporary inventory rise in 10-Q"),
                c("Un solo grupo de seguimiento en observación (caja/circulante). La demanda sigue en rango; sin doble confirmación.", "Single tracking group on watch (cash/working capital). Demand stays on track; no dual confirmation."),
                1, "unread",
            ),
            (
                specs[1]["cik"], MID, "VLTR", "milestone_met", "positive", "deep_check",
                (today - timedelta(days=5)).isoformat(), "demo-vltr-ms",
                c("VLTR · Hito DEEP cumplido: margen operativo consolidado por encima del 23 %", "VLTR · DEEP milestone met: operating margin consolidated above 23%"),
                c("El módulo analítico mejora el apalancamiento operativo antes del plazo previsto.", "The analytics module improved operating leverage ahead of schedule."),
                0, "unread",
            ),
            (
                specs[0]["cik"], VALUE, "ALDR", "insider_buy", "positive", "sec_form4",
                (today - timedelta(days=8)).isoformat(), "demo-aldr-f4",
                c("ALDR · Compra en mercado abierto del director financiero (Form 4)", "ALDR · CFO open-market share purchase (Form 4)"),
                c("Adquisición discrecional de acciones en mercado abierto comunicada a la SEC (dato ficticio de demostración).", "Discretionary open-market share purchase reported to the SEC (fictional demo data)."),
                0, "read",
            ),
            (
                borl["cik"], VALUE, "BORL", "watchlist_attractive", "context", "technical",
                (today - timedelta(days=2)).isoformat(), "demo-borl-wl",
                c("BORL · Entrada en zona atractiva de Watchlist bajo techo DEEP", "BORL · Entered Watchlist attractive range below DEEP ceiling"),
                c("Cotización actual (68,40 $) con un 19 % de descuento frente al valor ponderado estimado.", "Current price ($68.40) trades at a 19% discount to estimated weighted value."),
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
            (specs[0]["cik"], "ALDR", (today - timedelta(days=2)).isoformat(), "Industrial Wire (Demo)", c("Alder Precision firma contrato plurianual de consumibles con fabricantes aeroespaciales", "Alder Precision signs multi-year consumables contract with aerospace manufacturers"), c("El acuerdo amplía la cartera recurrente para los próximos cuatro ejercicios.", "The agreement expands recurring backlog over the next four fiscal years."), "demo-news-1"),
            (specs[0]["cik"], "ALDR", (today - timedelta(days=9)).isoformat(), "Market Digest (Demo)", c("Alder Precision amplía su programa de recompra de acciones en 120 M$", "Alder Precision expands share repurchase program by $120M"), c("La compañía mantiene su política de asignar caja excedente con disciplina de valoración.", "The company maintains disciplined deployment of excess cash."), "demo-news-2"),
            (specs[1]["cik"], "VLTR", (today - timedelta(days=3)).isoformat(), "Cloud Journal (Demo)", c("Veltro Cloud presenta nueva suite de automatización con adopción inicial del 18 % de su base", "Veltro Cloud launches new automation suite with 18% initial installed-base adoption"), c("Los clientes actuales amplían módulos sin incremento relevante del coste comercial.", "Existing customers expand modules with minimal incremental sales spend."), "demo-news-3"),
            (specs[1]["cik"], "VLTR", (today - timedelta(days=11)).isoformat(), "Tech Brief (Demo)", c("Veltro renueva contrato marco con tres operadores financieros estadounidenses", "Veltro renews master agreement with three US financial operators"), c("Retención neta estimada estable por encima del 115 %.", "Estimated net retention remains steady above 115%."), "demo-news-4"),
            (specs[2]["cik"], "KSTR", (today - timedelta(days=4)).isoformat(), "MedTech Daily (Demo)", c("Kestrel BioMetrics acumula inventario preventivo ante lanzamiento de nueva línea ambulatoria", "Kestrel BioMetrics builds preventive inventory ahead of new outpatient product launch"), c("La dirección prevé normalizar el circulante en dos trimestres.", "Management expects working capital to normalize within two quarters."), "demo-news-5"),
            (specs[2]["cik"], "KSTR", (today - timedelta(days=12)).isoformat(), "Health Sector (Demo)", c("Dos redes clínicas regionales adoptan los sensores remotos de Kestrel", "Two regional clinic networks adopt Kestrel remote sensors"), c("Incremento de clínicas activas del 22 % interanual.", "Active clinics increased 22% year-over-year."), "demo-news-6"),
            (borl["cik"], "BORL", (today - timedelta(days=5)).isoformat(), "Freight Monitor (Demo)", c("Boreal Logistics mantiene ocupación del 94 % en rutas refrigeradas dedicadas", "Boreal Logistics holds 94% utilization on dedicated cold-chain routes"), c("Los contratos dedicados compensan la debilidad puntual de tarifas spot.", "Dedicated contracts offset temporary softness in spot freight rates."), "demo-news-7"),
        ]
        for cik, tk, pdate, src, hl, sm, dkey in news_items:
            conn.execute(
                "INSERT INTO company_news (cik, ticker, published_at, source, headline, summary, url, category, dedup_key, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '', 'company', ?, ?)",
                (cik, tk, pdate, src, hl, sm, dkey, f"{cut}T09:15:00"),
            )

        cal_events = [
            (specs[0]["cik"], "ALDR", VALUE, "earnings", (today + timedelta(days=5)).isoformat(), "amc", "confirmed", "finnhub", c("Resultados trimestrales de ALDR", "ALDR quarterly earnings"), c("Publicación de resultados al cierre de sesión (demo).", "Earnings release after market close (demo)."), "demo-cal-aldr-earn"),
            (specs[2]["cik"], "KSTR", SMALL, "milestone", (today + timedelta(days=9)).isoformat(), "", "confirmed", "deep_rule", c("Hito DEEP · KSTR (margen bruto ≥ 64 %)", "DEEP milestone · KSTR (gross margin >= 64%)"), c("Comprobar margen bruto tras lanzamiento de sensores.", "Verify gross margin following sensor rollout."), "demo-cal-kstr-ms"),
            (specs[1]["cik"], "VLTR", MID, "milestone", (today + timedelta(days=11)).isoformat(), "", "confirmed", "deep_rule", c("Hito DEEP · VLTR (crecimiento orgánico ≥ 13 %)", "DEEP milestone · VLTR (organic growth >= 13%)"), c("Verificar retención neta y adopción de módulos.", "Check net retention and module adoption."), "demo-cal-vltr-ms"),
            (borl["cik"], "BORL", VALUE, "earnings", (today + timedelta(days=12)).isoformat(), "bmo", "estimated", "sec_cadence", c("Resultados estimados de BORL", "BORL estimated earnings"), c("Fecha estimada según cadencia histórica SEC (demo).", "Estimated date based on historical SEC cadence (demo)."), "demo-cal-borl-earn"),
            (specs[0]["cik"], "ALDR", VALUE, "ex_dividend", (today + timedelta(days=14)).isoformat(), "", "confirmed", "yahoo", c("Ex-dividendo de ALDR (0,42 $/acc.)", "ALDR ex-dividend ($0.42/sh.)"), c("Dividendo trimestral ordinario (demo).", "Regular quarterly dividend (demo)."), "demo-cal-aldr-div"),
            (specs[2]["cik"], "KSTR", SMALL, "earnings", (today + timedelta(days=21)).isoformat(), "amc", "estimated", "sec_cadence", c("Resultados estimados de KSTR", "KSTR estimated earnings"), c("Clave para confirmar normalización de inventarios (demo).", "Key check to confirm inventory normalization (demo)."), "demo-cal-kstr-earn"),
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
            (specs[0]["cik"], VALUE, "ALDR", "price_only", c("Precio actualizado sin nuevos informes SEC.", "Price refreshed with no new SEC filings."), specs[0]["price"], specs[0]["weighted_return"]),
            (specs[1]["cik"], MID, "VLTR", "unchanged", c("Tesis reforzada y dentro de márgenes previstos.", "Thesis strengthened and within expected margins."), specs[1]["price"], specs[1]["weighted_return"]),
            (specs[2]["cik"], SMALL, "KSTR", "deep_required", c("Vigilancia Nivel 1 por inventarios en último 10-Q.", "Watch Level 1 due to inventory rise in latest 10-Q."), specs[2]["price"], specs[2]["weighted_return"]),
            (borl["cik"], VALUE, "BORL", "entry_level_hit", c("Precio en zona atractiva de Watchlist bajo techo DEEP.", "Price inside Watchlist attractive range below DEEP ceiling."), borl["price"], borl["weighted_return"]),
        ]
        for cik, sid, tk, outcome, detail, px, eret in rr_items:
            conn.execute(
                "INSERT INTO review_run_item (review_run_id, cik, strategy_id, ticker, outcome, detail, price_usd, expected_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rr_id, cik, sid, tk, outcome, detail, px, eret),
            )

        # 9. Demo user settings (mechanical mode safe defaults + liquid cash in EUR + selected language)
        user_settings.save(
            conn,
            {
                "ui_language": lang,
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
        "lang": lang,
        "tickers": [s["ticker"] for s in specs],
    }
