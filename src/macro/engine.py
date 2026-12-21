"""Deterministic market-climate engine and internal FAST/DEEP opportunity comparison.

All thresholds and base weights live in `config/macro.json`.
Output is a clean JSON-serializable snapshot consumed by:
  - the user (plain-Spanish Markdown report),
  - `src/technical/` (VIX / SPY / IWM / QQQ / credit tactical contract),
  - `src/deep/` (2-line light context, never altering fundamental DCF numbers),
  - the optional LLM commentary layer (`src/macro/explain.py`).
"""
from datetime import date, timedelta
import json
import math
from pathlib import Path
import re
import sqlite3
import statistics
from typing import Any, Dict, List, Optional, Tuple

from src.deep import fmt as F
from src.deep.llm import is_llm_enabled as _is_llm_enabled
from src.macro.config import load
from src.macro.fetch import SeriesPoints, fetch_finnhub_general, load_all_series
from src.screening.config.settings import settings


def _value_days_ago(pts: SeriesPoints, n_trading_days: int, is_weekly: bool) -> Optional[float]:
    if not pts:
        return None
    if not is_weekly:
        return pts[-1 - n_trading_days][1] if len(pts) > n_trading_days else None
    last_d = date.fromisoformat(pts[-1][0][:10])
    target = (last_d - timedelta(days=round(n_trading_days * 365.0 / 252.0))).isoformat()
    older = [v for dt, v in pts[:-1] if dt <= target]
    return older[-1] if older else None


def _series_stats(pts: SeriesPoints, windows: Dict[str, int], history_years: int, cutoff: str,
                  min_percentile_years: float = 5.0) -> Dict[str, Any]:
    if not pts:
        return {"value": None, "as_of": None, "n": 0, "short_history": False, "hist_years_span": 0.0}
    last_dt, last_v = pts[-1]
    hist_start = (date.fromisoformat(cutoff) - timedelta(days=365 * history_years)).isoformat()
    hist_pts = [(dt, v) for dt, v in pts if dt >= hist_start]
    hist_vals = [v for _, v in hist_pts]
    pct = None
    if len(hist_vals) >= 20:
        lo = sum(1 for v in hist_vals if v < last_v)
        eq = sum(1 for v in hist_vals if v == last_v)
        pct = round((lo + 0.5 * eq) / len(hist_vals), 3)

    span_years = 0.0
    if len(hist_pts) >= 2:
        d0 = date.fromisoformat(hist_pts[0][0][:10])
        d1 = date.fromisoformat(hist_pts[-1][0][:10])
        span_years = round((d1 - d0).days / 365.25, 1)

    # Detect weekly cadence (e.g. NFCI) so 1m/3m/6m/1y lookbacks stay calendar-accurate
    gaps = [
        (date.fromisoformat(pts[i][0][:10]) - date.fromisoformat(pts[i - 1][0][:10])).days
        for i in range(max(1, len(pts) - 10), len(pts))
    ]
    is_weekly = bool(gaps and statistics.median(gaps) > 3.5)

    changes: Dict[str, Optional[float]] = {}
    for label, n_days in windows.items():
        prev_v = _value_days_ago(pts, n_days, is_weekly)
        changes[f"change_{label}"] = round(last_v - prev_v, 4) if prev_v is not None else None

    return {
        "value": round(last_v, 4),
        "as_of": last_dt,
        "percentile_hist": pct,
        "hist_n": len(hist_vals),
        "hist_years_span": span_years,
        "short_history": bool(pct is not None and span_years < min_percentile_years),
        "hist_min": round(min(hist_vals), 4) if hist_vals else None,
        "hist_max": round(max(hist_vals), 4) if hist_vals else None,
        **changes,
    }


def _series_specs(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {**cfg["fred"]["series"], **cfg["yahoo"]["series"]}


def _expected_observation(spec: Dict[str, Any], ref: date) -> Tuple[Optional[date], Optional[date], Optional[date]]:
    """(latest observation the source's own calendar makes available at `ref`, the date that observation is
    published, the date the next one is due). Daily series follow US equity sessions; weekly series are dated
    on Friday; quarterly ones on the first day of the quarter."""
    from src.fetch.sessions import add_sessions, session_on_or_before

    freq = spec.get("frequency")
    if freq == "daily":
        lag = int(spec.get("publication_lag_sessions", 0))
        obs = add_sessions(session_on_or_before(ref), -lag)
        return obs, add_sessions(obs, lag), add_sessions(obs, 1 + lag)
    if freq == "weekly":
        lag = timedelta(days=int(spec.get("publication_lag_days", 0)))
        fri = ref - timedelta(days=(ref.weekday() - 4) % 7)
        while fri + lag > ref:
            fri -= timedelta(days=7)
        return fri, fri + lag, fri + timedelta(days=7) + lag
    if freq == "quarterly":
        lag = timedelta(days=int(spec.get("release_lag_days", 0)))
        q = date(ref.year, 3 * ((ref.month - 1) // 3) + 1, 1)
        while q + lag > ref:
            q = date(q.year - (q.month == 1), 12 if q.month == 1 else q.month - 3, 1)
        nq = date(q.year + (q.month == 10), 1 if q.month == 10 else q.month + 3, 1)
        return q, q + lag, nq + lag
    return None, None, None


def _publication_date(spec: Dict[str, Any], obs: date) -> date:
    """Estimated date an observation became available (its source's publication lag)."""
    from src.fetch.sessions import add_sessions

    freq = spec.get("frequency")
    if freq == "daily":
        lag = int(spec.get("publication_lag_sessions", 0))
        return add_sessions(obs, lag) if lag else obs
    days = spec.get("publication_lag_days" if freq == "weekly" else "release_lag_days", 0)
    return obs + timedelta(days=int(days))


def series_freshness(series: Dict[str, SeriesPoints], cutoff: str, cfg: Dict[str, Any],
                     downloads: Optional[Dict[str, Optional[str]]] = None,
                     now: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
    """Per series: observation date, estimated publication, download time, expected observation at the cutoff,
    next expected publication and a status: `current`, `stale` (source behind its own calendar beyond the
    tolerance), `missing` (no observation) or `market_closed` (current; the cutoff is a weekend or holiday)."""
    from src.fetch.sessions import is_session, last_closed_session, sessions_between

    cut = date.fromisoformat(cutoff[:10])
    ref = min(cut, last_closed_session(now))
    out: Dict[str, Dict[str, Any]] = {}
    decisive = set(cfg["freshness"]["decisive_series"])
    for key, spec in _series_specs(cfg).items():
        if key not in series and key not in decisive:
            continue
        pts = series.get(key) or []
        obs = date.fromisoformat(pts[-1][0][:10]) if pts else None
        expected, _, next_pub = _expected_observation(spec, ref)
        row: Dict[str, Any] = {
            "frequency": spec.get("frequency"),
            "observed": obs.isoformat() if obs else None,
            "expected": expected.isoformat() if expected else None,
            "next_publication": next_pub.isoformat() if next_pub else None,
            "downloaded_at": (downloads or {}).get(key),
        }
        row["published"] = _publication_date(spec, obs).isoformat() if obs else None
        if obs is None:
            status, behind = "missing", None
        elif expected is None:
            status, behind = "current", None
        elif spec.get("frequency") == "daily":
            behind = sessions_between(obs, expected)
            status = "stale" if behind > int(spec.get("tolerance_sessions", 0)) else "current"
        else:
            behind = max(0, (expected - obs).days)
            status = "stale" if behind > int(spec.get("tolerance_days", 0)) else "current"
        if status == "current" and spec.get("frequency") == "daily" and not is_session(cut):
            status = "market_closed"
        row["status"] = status
        row["behind"] = behind
        out[key] = row
    return out


def completeness(freshness: Dict[str, Dict[str, Any]], cfg: Dict[str, Any]) -> List[str]:
    """Decisive series whose current value cannot be proven (stale or missing): empty when complete."""
    return [k for k in cfg["freshness"]["decisive_series"]
            if (freshness.get(k) or {}).get("status") in ("stale", "missing", None)]


def _rate_trend(chg_3m: Optional[float], threshold: float) -> str:
    if chg_3m is None:
        return "sin_dato"
    if chg_3m >= threshold:
        return "subiendo"
    if chg_3m <= -threshold:
        return "bajando"
    return "estables"


def _evaluate_rates(us2y: Dict[str, Any], us10y: Dict[str, Any], real10y: Dict[str, Any],
                    cfg: Dict[str, Any]) -> Dict[str, Any]:
    th = cfg["thresholds"]["rates"]
    hurdle = cfg["thresholds"]["equity_hurdle_rate_pct"]
    # Each strategy's required return is its DEEP discount rate (config/deep_strategies/), not a copy here.
    from src.deep.run import policy
    from src.strategy_registry import all_strategies
    active_ids = list(dict.fromkeys([*cfg["allocation"]["base_weights"].keys(), *(s.strategy_id for s in all_strategies())]))
    strat_hurdles: Dict[str, float] = {}
    for sid in active_ids:
        try:
            strat_hurdles[sid] = round(policy(sid).discount_rate * 100.0, 2)
        except KeyError:
            strat_hurdles[sid] = float(hurdle)
    v_2y, v_nom, v_real = us2y.get("value"), us10y.get("value"), real10y.get("value")

    if v_real is not None:
        level = "altos" if v_real >= th["real_high"] else ("bajos" if v_real <= th["real_low"] else "moderados")
    elif v_nom is not None:
        level = "altos" if v_nom >= th["nominal_high"] else ("bajos" if v_nom <= th["nominal_low"] else "moderados")
    else:
        level = "sin_dato"

    if v_2y is None:
        us2y_level = "sin_dato"
    elif v_2y >= th["short_high"]:
        us2y_level = "altos"
    elif v_2y <= th["short_low"]:
        us2y_level = "bajos"
    else:
        us2y_level = "moderados"

    trend = _rate_trend(us10y.get("change_3m"), th["trend_3m_change_pts"])
    real_trend = _rate_trend(real10y.get("change_3m"), th["trend_3m_change_pts"])
    us2y_trend = _rate_trend(us2y.get("change_3m"), th["trend_3m_change_pts"])

    spread_vs_hurdle = round(hurdle - v_nom, 2) if v_nom is not None else None
    strat_spreads = {
        sid: (round(float(h) - v_nom, 2) if v_nom is not None else None)
        for sid, h in strat_hurdles.items()
    }

    from src import i18n
    c = i18n.choose
    if level == "altos":
        implication = c(
            "Los tipos reales altos exigen disciplina de valoración en small caps prerrentables y benefician a value; "
            "los compounders autofinanciados con caja neta no sufren por el nivel, sino por subidas rápidas de tipos.",
            "High real yields demand valuation discipline in pre-profitable small caps and favor value; "
            "self-funded compounders with net cash are less sensitive to the level than to rapid yield spikes.",
        )
    elif level == "bajos":
        implication = c(
            "El dinero barato facilita la financiación, aunque suele inflar múltiplos en growth y small caps: "
            "conviene apoyarse en el termómetro interno de valoración (FAST/DEEP) para no pagar euforia.",
            "Cheap money eases financing, though it tends to inflate growth and small-cap multiples: "
            "rely on the internal valuation thermometer (FAST/DEEP) to avoid paying euphoric prices.",
        )
    else:
        implication = c(
            "Coste del dinero en zona intermedia: ni castiga de forma extrema al crecimiento ni regala liquidez; "
            "manda la selección empresa por empresa.",
            "Cost of capital sits in a neutral zone: neither severely punishing growth nor handing out free liquidity; "
            "bottom-up company selection drives outcomes.",
        )
    if us2y_trend == "bajando" or real_trend == "bajando":
        implication += c(
            " Los tipos (2A/real 10A) caen con fuerza en 3 meses: alivio directo para múltiplos y deuda flotante.",
            " Yields (2Y / real 10Y) fell sharply over 3 months: direct relief for multiples and floating-rate debt.",
        )
    elif us2y_trend == "subiendo" or real_trend == "subiendo":
        implication += c(
            " Los tipos (2A/real 10A) suben con rapidez en 3 meses: presión a corto plazo sobre múltiplos de compounders y financiación de small caps.",
            " Yields (2Y / real 10Y) rose rapidly over 3 months: near-term pressure on compounder multiples and small-cap financing.",
        )

    return {
        "level": level,
        "trend_3m": trend,
        "real_trend_3m": real_trend,
        "us2y": us2y,
        "us2y_level": us2y_level,
        "us2y_trend_3m": us2y_trend,
        "us10y": us10y,
        "us10y_real": real10y,
        "hurdle_rate_pct": hurdle,
        "strategy_hurdle_rates_pct": strat_hurdles,
        "spread_vs_hurdle_pts": spread_vs_hurdle,
        "strategy_spreads_vs_10y_pts": strat_spreads,
        "implication": implication,
    }


def _evaluate_credit(hy: Dict[str, Any], bbb: Dict[str, Any], ccc: Dict[str, Any],
                     nfci: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    th = cfg["thresholds"]["credit"]
    v_hy, v_bbb, v_ccc, v_nfci = hy.get("value"), bbb.get("value"), ccc.get("value"), nfci.get("value")
    jump_1m, jump_3m = hy.get("change_1m"), hy.get("change_3m")
    ccc_3m = ccc.get("change_3m")

    if v_hy is None:
        state = "sin_dato"
    elif v_hy >= th["hy_stress"] or (v_bbb is not None and v_bbb >= th["bbb_stress"]):
        state = "estres"
    elif v_hy >= th["hy_tense"] or (v_bbb is not None and v_bbb >= th["bbb_tense"]):
        state = "tenso"
    elif v_hy <= th["hy_relaxed"]:
        state = "relajado"
    else:
        state = "normal"

    if v_ccc is None:
        ccc_state = "sin_dato"
    elif v_ccc >= th["ccc_stress"]:
        ccc_state = "estres"
    elif v_ccc >= th["ccc_tense"]:
        ccc_state = "tenso"
    else:
        ccc_state = "normal"

    if v_nfci is None:
        nfci_state = "sin_dato"
    elif v_nfci >= th["nfci_stress"]:
        nfci_state = "estres"
    elif v_nfci >= th["nfci_tight"]:
        nfci_state = "restrictivas"
    else:
        nfci_state = "acomodaticias"

    dir_3m = th["hy_direction_3m_pts"]
    dir_1m = th["hy_direction_1m_pts"]
    if (jump_3m is not None and jump_3m >= dir_3m) or (jump_1m is not None and jump_1m >= dir_1m):
        direction = "ensanchandose"
    elif (jump_3m is not None and jump_3m <= -dir_3m) or (jump_1m is not None and jump_1m <= -dir_1m):
        direction = "estrechandose"
    elif jump_3m is not None or jump_1m is not None:
        direction = "estable"
    else:
        direction = "sin_dato"

    sharp_1m = bool(jump_1m is not None and jump_1m >= th["hy_jump_1m_alert"])
    sharp_3m = bool(jump_3m is not None and jump_3m >= th["hy_jump_3m_alert"])
    ccc_sharp_3m = bool(ccc_3m is not None and ccc_3m >= th["ccc_jump_3m_alert"])
    sharp_any = sharp_1m or sharp_3m or ccc_sharp_3m

    from src import i18n
    c = i18n.choose
    if state == "estres":
        if direction == "estrechandose":
            implication = c(
                "Estrés de crédito cediendo (diferenciales estrechándose desde niveles altos): históricamente la mejor "
                "ventana asimétrica para desplegar en small caps con caja neta y calidad castigada.",
                "Credit stress easing (spreads tightening from elevated levels): historically the strongest "
                "asymmetric window for net-cash small caps and beaten-down quality.",
            )
        else:
            implication = c(
                "Estrés severo de crédito: la financiación se encarece fuerte. Máxima cautela en empresas endeudadas y small caps "
                "frágiles; primar caja neta y tramos escalonados.",
                "Severe credit stress: financing costs surge. Exercise maximum caution on leveraged firms and fragile small caps; "
                "favor net cash and staged tranches.",
            )
    elif state == "tenso":
        if direction == "estrechandose":
            implication = c(
                "Crédito aún tenso pero mejorando (diferenciales a la baja): el mercado empieza a reabrir financiación, "
                "contexto constructivo para small caps y calidad con balance sano.",
                "Credit still tense but improving (spreads narrowing): financing markets are reopening, "
                "a constructive backdrop for healthy-balance-sheet small caps and quality.",
            )
        else:
            implication = c(
                "Crédito tenso: los bonistas piden más prima por prestar. Conviene primar balances sólidos "
                "y evitar compañías que dependan de refinanciarse pronto.",
                "Tense credit: bondholders demand wider spreads. Favor strong balance sheets "
                "and avoid businesses facing near-term refinancing needs.",
            )
    elif state == "relajado":
        implication = c(
            "Crédito muy relajado (poca prima por riesgo): financiación abierta para small caps, pero con riesgo de "
            "complacencia: exigir margen de seguridad y asimetría real en DEEP.",
            "Very relaxed credit (tight risk premium): open financing for small caps, but complacency risk is high: "
            "demand full margin of safety and real asymmetry in DEEP.",
        )
    else:
        implication = c(
            "Crédito en zona normal en nivel absoluto: la financiación corporativa no está en estrés.",
            "Credit sits in a normal absolute range: corporate financing shows no stress.",
        )

    if ccc_state in ("tenso", "estres") and state in ("normal", "relajado"):
        implication += c(
            " Ojo: el tramo más débil (CCC) sí muestra tensión, primer aviso para small/micro caps frágiles.",
            " Watch out: the weakest tier (CCC) shows tension, an early warning for fragile small/micro caps.",
        )
    if sharp_any and state in ("normal", "relajado"):
        horiz = c("el último mes", "the past month") if sharp_1m else c("los últimos 3 meses", "the past 3 months")
        implication += c(
            f" Alerta temprana: los diferenciales de crédito (HY/CCC) se han ensanchado rápido en {horiz}; "
            "evitar empresas endeudadas y revisar la watchlist.",
            f" Early warning: credit spreads (HY/CCC) widened rapidly over {horiz}; "
            "avoid leveraged firms and review the Watchlist.",
        )

    return {
        "state": state,
        "direction": direction,
        "ccc_state": ccc_state,
        "nfci_state": nfci_state,
        "sharp_widening_1m": sharp_1m,
        "sharp_widening_3m": sharp_3m,
        "ccc_sharp_widening_3m": ccc_sharp_3m,
        "sharp_widening": sharp_any,
        "hy_oas": hy,
        "bbb_oas": bbb,
        "ccc_oas": ccc,
        "nfci": nfci,
        "implication": implication,
    }


def _evaluate_curve(curve_pts: SeriesPoints, curve_stats: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    th = cfg["thresholds"]["curve"]
    v = curve_stats.get("value")
    lookback = th["recent_inversion_lookback_days"]
    recent_vals = [val for _, val in curve_pts[-lookback:]] if curve_pts else []
    was_inverted = any(val < th["inverted_below"] for val in recent_vals[:-1]) if len(recent_vals) > 1 else False

    from src import i18n
    c = i18n.choose
    if v is None:
        state = "sin_dato"
        note = c("Sin datos suficientes de la curva de tipos.", "Insufficient yield-curve data.")
    elif v < th["inverted_below"]:
        state = "invertida"
        note = c(
            "Curva invertida (solo contexto: históricamente anticipa enfriamiento con 12–18 meses de antelación, nunca como señal inmediata).",
            "Inverted curve (context only: historically precedes slowdowns 12–18 months ahead, never an immediate timing signal).",
        )
    elif was_inverted:
        state = "empinandose_tras_inversion"
        note = c(
            "Curva volviendo a terreno positivo tras haber estado invertida en el último año (contexto de fase avanzada de ciclo).",
            "Curve un-inverting back to positive slope after inversion over the past year (late-cycle context).",
        )
    else:
        state = "normal"
        note = c("Curva con pendiente positiva normal (solo contexto informativo).", "Normal positive yield curve slope (informational context only).")

    return {"state": state, "was_inverted_last_12m": was_inverted, "curve_10y_2y": curve_stats, "note": note}


def _evaluate_index(pts: SeriesPoints, stats: Dict[str, Any], th_idx: Dict[str, Any]) -> Dict[str, Any]:
    sma_w = th_idx["sma_window"]
    val = stats.get("value")
    sma200 = math.fsum(v for _, v in pts[-sma_w:]) / sma_w if len(pts) >= sma_w else None
    above = (pts[-1][1] >= sma200) if (val is not None and sma200 is not None) else None
    high_52w = max((v for _, v in pts[-252:]), default=None) if pts else None
    dd = round(pts[-1][1] / high_52w - 1.0, 12) if (val is not None and high_52w and high_52w > 0) else None
    if dd is not None and dd <= th_idx["bear_drawdown"]:
        state = "mercado_bajista"
    elif dd is not None and dd <= th_idx["pullback_drawdown"]:
        state = "correccion"
    elif above is False:
        state = "bajo_media_200"
    elif above is True:
        state = "alcista"
    else:
        state = "sin_dato"
    return {"sma200": round(sma200, 2) if sma200 is not None else None, "above_sma200": above, "drawdown_52w": dd, "state": state}


def _relative_return(a_pts: SeriesPoints, b_pts: SeriesPoints, n_days: int) -> Optional[float]:
    a, b = dict(a_pts), dict(b_pts)
    common = sorted(a.keys() & b.keys())
    if len(common) <= n_days:
        return None
    start, end = common[-1 - n_days], common[-1]
    a0, a1 = a[start], a[end]
    b0, b1 = b[start], b[end]
    if a0 <= 0 or b0 <= 0 or b1 <= 0:
        return None
    return round((a1 / a0) / (b1 / b0) - 1.0, 4)


ALERT_LABELS = {0: None, 1: "Vigilancia", 2: "Tensión", 3: "Pánico"}
ALERT_LABELS_EN = {0: None, 1: "Watch", 2: "Tension", 3: "Panic"}

_ALLOCATION_REASON_PAIRS: Dict[str, Tuple[str, str]] = {
    "high_real_rates": (
        "Tipos reales altos → algo más de peso a Value y disciplina en Small Caps que aún no ganan dinero (sin penalizar Compounders que se financian solos).",
        "High real yields → slightly more weight to Value and valuation discipline in pre-profitable Small Caps (without penalizing self-funded Compounders).",
    ),
    "low_real_rates": (
        "Tipos reales bajos → ligero apoyo a Compounders, vigilando que no estén caras.",
        "Low real yields → slight tailwind for Compounders, while watching valuation multiples.",
    ),
    "rates_falling_fast": (
        "Tipos (2A / 10A / real 10A) cayendo rápido en 3 meses → viento a favor para Compounders y Small Caps.",
        "Yields (2Y / 10Y / 10Y real) falling fast over 3 months → tailwind for Compounders and Small Caps.",
    ),
    "rates_rising_fast": (
        "Tipos (2A / 10A / real 10A) subiendo rápido en 3 meses → presión sobre múltiplos de Compounders y deuda flotante de Small Caps.",
        "Yields (2Y / 10Y / 10Y real) rising fast over 3 months → pressure on Compounder multiples and floating-rate Small Cap debt.",
    ),
    "credit_widening": (
        "Crédito (HY/CCC) ensanchándose o condiciones financieras en estrés → cautela en Small Caps y prioridad a caja neta.",
        "Credit spreads (HY/CCC) widening or financial conditions under stress → caution in Small Caps and priority to net-cash balance sheets.",
    ),
    "credit_easing_from_tension": (
        "Crédito tenso pero estrechándose → ventana histórica favorable para Small Caps con balance sólido.",
        "Tense credit easing (spreads narrowing) → historically favorable window for financially solid Small Caps.",
    ),
    "credit_stress": (
        "Estrés de crédito High Yield sin giro a la baja → moderar exposición nueva a Small Caps.",
        "High Yield credit stress without tightening yet → moderate new exposure to Small Caps.",
    ),
    "credit_tense": (
        "Crédito tenso (HY o tramo CCC) → priorizar balances sólidos y moderar Small Caps.",
        "Tense credit (HY or CCC tier) → prioritize strong balance sheets and moderate Small Caps.",
    ),
    "credit_relaxed_and_normal_rates": (
        "Crédito relajado sin tipos altos → entorno constructivo para añadir Small Caps con disciplina de precio.",
        "Relaxed credit without high real yields → constructive backdrop to add Small Caps with price discipline.",
    ),
    "vix_panic": (
        "VIX en pánico → entrar solo por tramos y primar calidad con liquidez (Value / Compounders).",
        "VIX in panic zone → enter strictly in staged tranches and favor liquid quality (Value / Compounders).",
    ),
    "iwm_pullback_opportunity": (
        "Corrección en Small Caps (IWM ≥ 10 % bajo máximos sin crisis de crédito abriéndose) → oportunidad contraria por tramos en Small Caps.",
        "Small Caps pullback (IWM ≥ 10% off highs without an active credit crisis) → contrarian staged opportunity in Small Caps.",
    ),
    "qqq_pullback_opportunity": (
        "Corrección en Growth (QQQ ≥ 15 % bajo máximos) → oportunidad contraria para Compounders de calidad.",
        "Growth pullback (QQQ ≥ 15% off highs) → contrarian opportunity for quality Compounders.",
    ),
}
_ALLOCATION_REASON_ES_TO_EN: Dict[str, str] = {es: en for es, en in _ALLOCATION_REASON_PAIRS.values()}
_ALLOCATION_REASON_EN_TO_ES: Dict[str, str] = {en: es for es, en in _ALLOCATION_REASON_PAIRS.values()}


_MACRO_TEXT_PAIRS: Tuple[Tuple[str, str], ...] = (
    # Rates implications
    (
        "Los tipos reales altos exigen disciplina de valoración en small caps prerrentables y benefician a value; "
        "los compounders autofinanciados con caja neta no sufren por el nivel, sino por subidas rápidas de tipos.",
        "High real yields demand valuation discipline in pre-profitable small caps and favor value; "
        "self-funded compounders with net cash are less sensitive to the level than to rapid yield spikes.",
    ),
    (
        "El dinero barato facilita la financiación, aunque suele inflar múltiplos en growth y small caps: "
        "conviene apoyarse en el termómetro interno de valoración (FAST/DEEP) para no pagar euforia.",
        "Cheap money eases financing, though it tends to inflate growth and small-cap multiples: "
        "rely on the internal valuation thermometer (FAST/DEEP) to avoid paying euphoric prices.",
    ),
    (
        "Coste del dinero en zona intermedia: ni castiga de forma extrema al crecimiento ni regala liquidez; "
        "manda la selección empresa por empresa.",
        "Cost of capital sits in a neutral zone: neither severely punishing growth nor handing out free liquidity; "
        "bottom-up company selection drives outcomes.",
    ),
    (
        "Los tipos (2A/real 10A) caen con fuerza en 3 meses: alivio directo para múltiplos y deuda flotante.",
        "Yields (2Y / real 10Y) fell sharply over 3 months: direct relief for multiples and floating-rate debt.",
    ),
    (
        "Los tipos (2A/real 10A) suben con rapidez en 3 meses: presión a corto plazo sobre múltiplos de compounders y financiación de small caps.",
        "Yields (2Y / real 10Y) rose rapidly over 3 months: near-term pressure on compounder multiples and small-cap financing.",
    ),
    # Credit implications
    (
        "Estrés de crédito cediendo (diferenciales estrechándose desde niveles altos): históricamente la mejor "
        "ventana asimétrica para desplegar en small caps con caja neta y calidad castigada.",
        "Credit stress easing (spreads tightening from elevated levels): historically the strongest "
        "asymmetric window for net-cash small caps and beaten-down quality.",
    ),
    (
        "Estrés severo de crédito: la financiación se encarece fuerte. Máxima cautela en empresas endeudadas y small caps "
        "frágiles; primar caja neta y tramos escalonados.",
        "Severe credit stress: financing costs surge. Exercise maximum caution on leveraged firms and fragile small caps; "
        "favor net cash and staged tranches.",
    ),
    (
        "Crédito aún tenso pero mejorando (diferenciales a la baja): el mercado empieza a reabrir financiación, "
        "contexto constructivo para small caps y calidad con balance sano.",
        "Credit still tense but improving (spreads narrowing): financing markets are reopening, "
        "a constructive backdrop for healthy-balance-sheet small caps and quality.",
    ),
    (
        "Crédito tenso: los bonistas piden más prima por prestar. Conviene primar balances sólidos "
        "y evitar compañías que dependan de refinanciarse pronto.",
        "Tense credit: bondholders demand wider spreads. Favor strong balance sheets "
        "and avoid businesses facing near-term refinancing needs.",
    ),
    (
        "Crédito muy relajado (poca prima por riesgo): financiación abierta para small caps, pero con riesgo de "
        "complacencia: exigir margen de seguridad y asimetría real en DEEP.",
        "Very relaxed credit (tight risk premium): open financing for small caps, but complacency risk is high: "
        "demand full margin of safety and real asymmetry in DEEP.",
    ),
    (
        "Crédito en zona normal en nivel absoluto: la financiación corporativa no está en estrés.",
        "Credit sits in a normal absolute range: corporate financing shows no stress.",
    ),
    (
        "Ojo: el tramo más débil (CCC) sí muestra tensión, primer aviso para small/micro caps frágiles.",
        "Watch out: the weakest tier (CCC) shows tension, an early warning for fragile small/micro caps.",
    ),
    (
        "Alerta temprana: los diferenciales de crédito (HY/CCC) se han ensanchado rápido en el último mes; "
        "evitar empresas endeudadas y revisar la watchlist.",
        "Early warning: credit spreads (HY/CCC) widened rapidly over the past month; "
        "avoid leveraged firms and review the Watchlist.",
    ),
    (
        "Alerta temprana: los diferenciales de crédito (HY/CCC) se han ensanchado rápido en los últimos 3 meses; "
        "evitar empresas endeudadas y revisar la watchlist.",
        "Early warning: credit spreads (HY/CCC) widened rapidly over the past 3 months; "
        "avoid leveraged firms and review the Watchlist.",
    ),
    # Curve notes
    ("Sin datos suficientes de la curva de tipos.", "Insufficient yield-curve data."),
    (
        "Curva invertida (solo contexto: históricamente anticipa enfriamiento con 12–18 meses de antelación, nunca como señal inmediata).",
        "Inverted curve (context only: historically precedes slowdowns 12–18 months ahead, never an immediate timing signal).",
    ),
    (
        "Curva volviendo a terreno positivo tras haber estado invertida en el último año (contexto de fase avanzada de ciclo).",
        "Curve un-inverting back to positive slope after inversion over the past year (late-cycle context).",
    ),
    (
        "Curva con pendiente positiva normal (solo contexto informativo).",
        "Normal positive yield curve slope (informational context only).",
    ),
    # Tactical notes (bodies)
    (
        "Se aplican tramos prudentes. Mantén la disciplina de precio y revisa la tesis de cada empresa.",
        "Prudent tranches apply. The market alert leaves the thesis and DEEP ceiling unchanged.",
    ),
    (
        "Revisa la Watchlist: empresas con tesis intacta en DEEP pueden estar cayendo arrastradas. "
        "Las entradas pasan a tramos prudentes para guardar liquidez ante caídas adicionales.",
        "Review the Watchlist: companies with intact DEEP theses may be pulled down with the market. "
        "Entries switch to prudent tranches to preserve cash for deeper pullbacks.",
    ),
    (
        "Las caídas de las small caps bajo su media de 200 sesiones suelen abrir ventanas por tramos en small caps con caja neta.",
        "Small-cap pullbacks below their 200-day SMA often open staged entry windows in net-cash small caps.",
    ),
    (
        "Revisa los compounders de la Watchlist con tesis intacta que hayan corregido valoración.",
        "Review Watchlist compounders with intact theses whose valuations pulled back.",
    ),
    (
        "Revisa las empresas con balance sólido y tesis intacta que puedan estar cayendo arrastradas.",
        "Review strong-balance-sheet companies with intact theses that may be dragged down.",
    ),
    (
        "Revisa si alguna empresa vigilada con tesis intacta está cayendo arrastrada por el mercado.",
        "Check whether any watched company with an intact thesis is being pulled down by the market.",
    ),
    (
        "Los tramos de entrada siguen siendo los habituales.",
        "Standard entry tranches remain active.",
    ),
    (
        "Complacencia (VIX bajo): evitar perseguir subidas y exigir el margen de seguridad completo antes de abrir tramos.",
        "Complacency (low VIX): avoid chasing rallies and require full margin of safety before opening tranches.",
    ),
    (
        "Volatilidad en zona de cautela: conviene escalonar entradas en soportes definidos por el módulo técnico y respetar los límites de DEEP.",
        "Volatility in caution zone: stage entries near technical support levels and respect DEEP valuation ceilings.",
    ),
    (
        "Volatilidad y tendencia de los índices en zona normal: operar según el plan habitual de cada empresa.",
        "Index volatility and trend are in normal range: follow each company's standard entry plan.",
    ),
    (
        "Falta el VIX. Sin alerta con los datos disponibles.",
        "VIX missing. No alert from the available observations.",
    ),
    (
        "Cambio automático a tramos prudentes desactivado en Ajustes.",
        "Automatic switch to prudent tranches disabled in Settings.",
    ),
    (
        "(bajo media 200 sin caída profunda todavía): aún no es zona de ganga; escalonar tramos pequeños y vigilar la dirección del crédito y de los tipos.",
        "(below 200-day SMA without deep drawdown yet): not bargain territory yet; use smaller staged tranches and monitor credit and yield direction.",
    ),
    # Alert reasons fragments
    ("volatilidad a corto plazo por encima de la de 3 meses", "short-term volatility exceeds three-month volatility"),
    ("Volatilidad a corto plazo por encima de la de 3 meses", "Short-term volatility exceeds three-month volatility"),
    ("crédito HY y CCC ensanchándose rápido", "rapid HY and CCC spread widening"),
    ("Crédito HY y CCC ensanchándose rápido", "Rapid HY and CCC spread widening"),
    ("crédito High Yield ensanchándose rápido", "rapid High Yield spread widening"),
    ("Crédito High Yield ensanchándose rápido", "Rapid High Yield spread widening"),
    ("crédito CCC ensanchándose rápido", "rapid CCC spread widening"),
    ("Crédito CCC ensanchándose rápido", "Rapid CCC spread widening"),
    ("corrección en ", "pullback in "),
    ("Corrección en ", "Pullback in "),
    ("Debilidad incipiente en ", "Early weakness in "),
)


def _translate_macro_text(text: Any, target: str) -> str:
    import re as _re

    s = str(text or "")
    if not s:
        return s
    for es_s, en_s in _MACRO_TEXT_PAIRS:
        src_s, dst_s = (es_s, en_s) if target == "en" else (en_s, es_s)
        if src_s in s:
            s = s.replace(src_s, dst_s)
    if target == "en":
        s = _re.sub(r"VIX en (\d+),(\d+)", r"VIX at \1.\2", s)
        s = _re.sub(r"S&P 500 ([+-]?\d+),(\d+) % desde máximos", r"S&P 500 \1.\2% from peak", s)
        s = s.replace("Small Caps/IWM y Compounders/QQQ", "Small Caps/IWM and Compounders/QQQ")
    else:
        s = _re.sub(r"VIX at (\d+)\.(\d+)", r"VIX en \1,\2", s)
        s = _re.sub(r"S&P 500 ([+-]?\d+)\.(\d+)% from peak", r"S&P 500 \1,\2 % desde máximos", s)
        s = s.replace("Small Caps/IWM and Compounders/QQQ", "Small Caps/IWM y Compounders/QQQ")
    return s


def localize_macro_snapshot(snap: Dict[str, Any], lang: Optional[str] = None) -> Dict[str, Any]:
    """Localizes all deterministic text fields of a stored Macro snapshot bidirectionally (ES <-> EN)."""
    if not isinstance(snap, dict):
        return snap
    from src import i18n

    target = i18n.active_lang(lang)
    alloc = snap.get("allocation")
    if isinstance(alloc, dict) and isinstance(alloc.get("reasons"), list):
        lookup = _ALLOCATION_REASON_ES_TO_EN if target == "en" else _ALLOCATION_REASON_EN_TO_ES
        alloc["reasons"] = [lookup.get(r, r) for r in alloc["reasons"]]
    for blk_key, field in (("rates", "implication"), ("credit", "implication"), ("curve", "note")):
        blk = snap.get(blk_key)
        if isinstance(blk, dict) and blk.get(field):
            blk[field] = _translate_macro_text(blk[field], target)
    tac = snap.get("tactical")
    if isinstance(tac, dict):
        if tac.get("alert_level"):
            lbl = alert_label_for(int(tac["alert_level"]), lang=target)
            if lbl:
                tac["alert_label"] = lbl
        if tac.get("note"):
            tac["note"] = _translate_macro_text(tac["note"], target)
        if isinstance(tac.get("alert_reasons"), list):
            tac["alert_reasons"] = [_translate_macro_text(r, target) for r in tac["alert_reasons"]]
    return snap


def alert_label_for(level: int, lang: Optional[str] = None) -> Optional[str]:
    from src import i18n

    table = ALERT_LABELS_EN if i18n.active_lang(lang) == "en" else ALERT_LABELS
    return table.get(int(level or 0))


def _alert_level(vix: Optional[float], backwardation: bool, credit_widening: bool, spy_dd: Optional[float],
                 spy_pullback: bool, qqq_pullback: bool, iwm_pullback: bool,
                 th: Dict[str, Any]) -> Tuple[int, List[str]]:
    """Market alert level 0-3 and the reasons for it (thresholds in config/macro.json alert_levels)."""
    from src.i18n import choose
    pullbacks = [lbl for lbl, hit in (("S&P 500", spy_pullback), ("Nasdaq-100", qqq_pullback),
                                      ("Russell 2000", iwm_pullback)) if hit]
    pull_txt = choose("corrección en ", "pullback in ") + ", ".join(pullbacks) if pullbacks else ""
    vix_txt = choose(f"VIX en {vix:.1f}".replace(".", ","), f"VIX at {vix:.1f}") if vix is not None else ""
    credit_txt = choose("crédito High Yield ensanchándose rápido", "rapid High Yield spread widening")
    pn, tn, wt = th["panic"], th["tension"], th["watch"]
    spy_txt = choose(f"S&P 500 {spy_dd * 100:+.1f} % desde máximos".replace(".", ","),
                     f"S&P 500 {spy_dd:+.1%} from peak") if spy_dd is not None else ""
    if vix is not None and vix >= pn["vix_from"]:
        return 3, [vix_txt]
    if vix is not None and spy_dd is not None and spy_dd <= pn["spy_drawdown"] and vix >= pn["spy_drawdown_with_vix_from"]:
        return 3, [spy_txt, vix_txt]
    reasons: List[str] = []
    if vix is not None and vix >= tn["vix_from"]:
        reasons.append(vix_txt)
    if backwardation:
        reasons.append(choose("volatilidad a corto plazo por encima de la de 3 meses", "short-term volatility exceeds three-month volatility"))
    if credit_widening and pullbacks:
        reasons += [credit_txt, pull_txt]
    if reasons:
        return 2, reasons
    if vix is not None and vix >= wt["vix_from"]:
        reasons.append(vix_txt)
    if credit_widening:
        reasons.append(credit_txt)
    if pullbacks:
        reasons.append(pull_txt)
    return (1, reasons) if reasons else (0, [])


def _evaluate_tactical(vix_s: Dict[str, Any], vix3m_s: Dict[str, Any],
                       spy_pts: SeriesPoints, spy_s: Dict[str, Any],
                       qqq_pts: SeriesPoints, qqq_s: Dict[str, Any],
                       iwm_pts: SeriesPoints, iwm_s: Dict[str, Any],
                       credit: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    th_v = cfg["thresholds"]["vix"]
    th_s = cfg["thresholds"]["spy"]
    th_q = cfg["thresholds"]["qqq"]
    th_i = cfg["thresholds"]["iwm"]
    v_vix, v_vix3m = vix_s.get("value"), vix3m_s.get("value")

    if v_vix is None:
        vix_state = "sin_dato"
    elif v_vix >= th_v["panic_from"]:
        vix_state = "panico"
    elif v_vix >= th_v["caution_from"]:
        vix_state = "cautela"
    elif v_vix < th_v["complacency_below"]:
        vix_state = "complacencia"
    else:
        vix_state = "normal"

    vix_ratio = (v_vix / v_vix3m if v_vix is not None and v_vix3m and v_vix3m > 0
                 and vix_s.get("as_of") == vix3m_s.get("as_of") else None)
    backwardation = bool(vix_ratio is not None and vix_ratio >= th_v["backwardation_ratio"])

    spy_ev = _evaluate_index(spy_pts, spy_s, th_s)
    qqq_ev = _evaluate_index(qqq_pts, qqq_s, th_q)
    iwm_ev = _evaluate_index(iwm_pts, iwm_s, th_i)
    iwm_to_spy_3m = _relative_return(iwm_pts, spy_pts, cfg["windows_trading_days"]["3m"])

    spy_pullback = bool(spy_ev["drawdown_52w"] is not None and spy_ev["drawdown_52w"] <= th_s["pullback_drawdown"])
    qqq_pullback = bool(qqq_ev["drawdown_52w"] is not None and qqq_ev["drawdown_52w"] <= th_q["pullback_drawdown"])
    iwm_pullback = bool(iwm_ev["drawdown_52w"] is not None and iwm_ev["drawdown_52w"] <= th_i["pullback_drawdown"])

    level, reasons = _alert_level(v_vix, backwardation, bool(credit.get("sharp_widening")),
                                  spy_ev["drawdown_52w"], spy_pullback, qqq_pullback, iwm_pullback,
                                  cfg["thresholds"]["alert_levels"])
    from src import i18n
    c = i18n.choose
    if credit.get("ccc_sharp_widening_3m"):
        label = c("HY y CCC", "HY and CCC") if credit.get("sharp_widening_1m") or credit.get("sharp_widening_3m") else "CCC"
        reasons = [reason.replace("High Yield", label) for reason in reasons]
    joined = "; ".join(reasons)
    cause = (joined[:1].upper() + joined[1:] + ". ") if joined else ""
    if level == 3:
        tactical_note = c(
            f"{cause}Se aplican tramos prudentes. Mantén la disciplina de precio y revisa la tesis de cada empresa.",
            f"{cause}Prudent tranches apply. The market alert leaves the thesis and DEEP ceiling unchanged.",
        )
    elif level == 2:
        tactical_note = c(
            f"{cause}Revisa la Watchlist: empresas con tesis intacta en DEEP pueden "
            "estar cayendo arrastradas. Las entradas pasan a tramos prudentes para guardar liquidez ante caídas adicionales.",
            f"{cause}Review the Watchlist: companies with intact DEEP theses may be pulled down with the market. "
            "Entries switch to prudent tranches to preserve cash for deeper pullbacks.",
        )
    elif level == 1:
        if iwm_pullback and not spy_pullback:
            extra = c(
                "Las caídas de las small caps bajo su media de 200 sesiones suelen abrir ventanas por tramos en small caps con caja neta.",
                "Small-cap pullbacks below their 200-day SMA often open staged entry windows in net-cash small caps.",
            )
        elif qqq_pullback and not spy_pullback:
            extra = c(
                "Revisa los compounders de la Watchlist con tesis intacta que hayan corregido valoración.",
                "Review Watchlist compounders with intact theses whose valuations pulled back.",
            )
        elif credit.get("sharp_widening"):
            extra = c(
                "Revisa las empresas con balance sólido y tesis intacta que puedan estar cayendo arrastradas.",
                "Review strong-balance-sheet companies with intact theses that may be dragged down.",
            )
        else:
            extra = c(
                "Revisa si alguna empresa vigilada con tesis intacta está cayendo arrastrada por el mercado.",
                "Check whether any watched company with an intact thesis is being pulled down by the market.",
            )
        tactical_note = f"{cause}{extra} " + c(
            "Los tramos de entrada siguen siendo los habituales.",
            "Standard entry tranches remain active.",
        )
    elif iwm_ev["state"] == "bajo_media_200" or qqq_ev["state"] == "bajo_media_200":
        weak = [lbl for lbl, st in (("Small Caps/IWM", iwm_ev["state"]), ("Compounders/QQQ", qqq_ev["state"])) if st == "bajo_media_200"]
        tactical_note = c(
            f"Debilidad incipiente en {' y '.join(weak)} (bajo media 200 sin caída profunda todavía): aún no es zona de ganga; "
            "escalonar tramos pequeños y vigilar la dirección del crédito y de los tipos.",
            f"Early weakness in {' and '.join(weak)} (below 200-day SMA without deep drawdown yet): not bargain territory yet; "
            "use smaller staged tranches and monitor credit and yield direction.",
        )
    elif vix_state == "complacencia":
        tactical_note = c(
            "Complacencia (VIX bajo): evitar perseguir subidas y exigir el margen de seguridad completo antes de abrir tramos.",
            "Complacency (low VIX): avoid chasing rallies and require full margin of safety before opening tranches.",
        )
    elif vix_state == "cautela":
        tactical_note = c(
            "Volatilidad en zona de cautela: conviene escalonar entradas en soportes definidos por el módulo técnico y respetar los límites de DEEP.",
            "Volatility in caution zone: stage entries near technical support levels and respect DEEP valuation ceilings.",
        )
    else:
        tactical_note = c(
            "Volatilidad y tendencia de los índices en zona normal: operar según el plan habitual de cada empresa.",
            "Index volatility and trend are in normal range: follow each company's standard entry plan.",
        )

    if v_vix is None and not level:
        tactical_note = c("Falta el VIX. Sin alerta con los datos disponibles.",
                          "VIX missing. No alert from the available observations.")
    elif level >= cfg["thresholds"]["alert_levels"]["stressed_tranches_from_level"]:
        from src import user_settings
        if user_settings.value("macro_auto_prudent_tranches") != "on":
            tactical_note = cause + c("Cambio automático a tramos prudentes desactivado en Ajustes.",
                                      "Automatic switch to prudent tranches disabled in Settings.")

    return {
        "vix_state": vix_state,
        "vix": vix_s,
        "vix3m": vix3m_s,
        "vix_to_vix3m": vix_ratio,
        "vix_backwardation": backwardation,
        "spy": spy_s,
        "spy_sma200": spy_ev["sma200"],
        "spy_above_sma200": spy_ev["above_sma200"],
        "spy_drawdown_52w": spy_ev["drawdown_52w"],
        "spy_state": spy_ev["state"],
        "qqq": qqq_s,
        "qqq_sma200": qqq_ev["sma200"],
        "qqq_above_sma200": qqq_ev["above_sma200"],
        "qqq_drawdown_52w": qqq_ev["drawdown_52w"],
        "qqq_state": qqq_ev["state"],
        "iwm": iwm_s,
        "iwm_sma200": iwm_ev["sma200"],
        "iwm_above_sma200": iwm_ev["above_sma200"],
        "iwm_drawdown_52w": iwm_ev["drawdown_52w"],
        "iwm_state": iwm_ev["state"],
        "iwm_to_spy_3m": iwm_to_spy_3m,
        "alert_level": level,
        "alert_label": alert_label_for(level),
        "alert_reasons": reasons,
        "note": tactical_note,
    }


def internal_strategies(cutoff: str) -> Dict[str, Dict[str, Any]]:
    """Bottom-up thermometer from SQLite (`fast_run` + `fast_company_result` and `analysis`)."""
    out: Dict[str, Dict[str, Any]] = {}
    from src import db

    if not db.db_path().is_file():
        return out

    deep_by_strat: Dict[str, List[Dict[str, Any]]] = {}
    fast_by_strat: Dict[str, Dict[str, Any]] = {}
    try:
        from src.db import connect as _db_connect
        from src.deep.current import current_analyses

        conn = _db_connect()
        try:
            for r in conn.execute(
                "SELECT id, run_name, strategy_id, strategy_version, data_cutoff, summary_json "
                "FROM fast_run WHERE is_control = 0 AND data_cutoff <= ? "
                "ORDER BY data_cutoff DESC, id DESC",
                (cutoff,),
            ).fetchall():
                sid = str(r["strategy_id"] or "")
                if not sid or sid in fast_by_strat:
                    continue
                rows = conn.execute(
                    "SELECT ticker, quality, valuation, combined, gate, selected "
                    "FROM fast_company_result WHERE fast_run_id = ? AND passed_filter = 1 "
                    "ORDER BY rank ASC",
                    (r["id"],),
                ).fetchall()
                if not rows:
                    continue
                fast_by_strat[sid] = {"run": dict(r), "rows": [dict(x) for x in rows]}

            for a in current_analyses(conn, cutoff=cutoff, exclude_controls=True):
                r = conn.execute(
                    "SELECT content FROM result WHERE analysis_id=? AND name='numbers'",
                    (a["id"],),
                ).fetchone()
                num = json.loads(r["content"]) if r and r["content"] else {}
                w_ret = num.get("weighted_return")
                mos = (num.get("margin_of_safety") or {}).get("weighted")
                asym = (num.get("comparison") or {}).get("asymmetry")
                deep_by_strat.setdefault(a["strategy_id"], []).append({
                    "ticker": a["ticker"],
                    "cutoff": a["cutoff"],
                    "mode": a["mode"],
                    "weighted_return": w_ret,
                    "margin_of_safety": mos,
                    "asymmetry": asym,
                })
        finally:
            conn.close()
    except Exception:
        return out

    for sid in sorted(set(fast_by_strat) | set(deep_by_strat)):
        d_rows = deep_by_strat.get(sid) or []
        d_rets = [x["weighted_return"] for x in d_rows if x.get("weighted_return") is not None]
        d_asyms = [x["asymmetry"] for x in d_rows if x.get("asymmetry") is not None]
        finfo = fast_by_strat.get(sid)
        if finfo:
            rmeta = finfo["run"]
            comps = finfo["rows"]
            summary = json.loads(rmeta.get("summary_json") or "{}")
            sel_auto = [c for c in comps if c["gate"] == "auto" or c["selected"]]
            sel_man = [c for c in comps if c["gate"] == "manual"]
            top15 = sorted(comps, key=lambda x: -(x.get("combined") or 0.0))[:15]
            top_vals = [float(x["valuation"]) for x in top15 if x.get("valuation") is not None]
            top_quals = [float(x["quality"]) for x in top15 if x.get("quality") is not None]
            out[sid] = {
                "strategy_version": rmeta.get("strategy_version"),
                "data_cutoff": rmeta.get("data_cutoff"),
                "universe_size": summary.get("universe"),
                "survivors": summary.get("survivors") or summary.get("mandate_passed") or len(comps),
                "selected_count": len(sel_auto),
                "manual_eligible_count": len(sel_man),
                "selected_quality_median": round(statistics.median(top_quals), 1) if top_quals else None,
                "selected_valuation_median": round(statistics.median(top_vals), 1) if top_vals else None,
                "selected_yields_median": {},
                "deep_analysed": len(d_rows),
                "deep_weighted_return_median": round(statistics.median(d_rets), 4) if d_rets else None,
                "deep_asymmetry_median": round(statistics.median(d_asyms), 4) if d_asyms else None,
                "deep_tickers": sorted(x["ticker"] for x in d_rows),
            }
        else:
            out[sid] = {
                "strategy_version": None,
                "data_cutoff": None,
                "universe_size": None,
                "survivors": None,
                "selected_count": None,
                "manual_eligible_count": None,
                "selected_quality_median": None,
                "selected_valuation_median": None,
                "selected_yields_median": {},
                "deep_analysed": len(d_rows),
                "deep_weighted_return_median": round(statistics.median(d_rets), 4) if d_rets else None,
                "deep_asymmetry_median": round(statistics.median(d_asyms), 4) if d_asyms else None,
                "deep_tickers": sorted(x["ticker"] for x in d_rows),
            }
    return out


def suggest_allocation(rates: Dict[str, Any], credit: Dict[str, Any], tactical: Dict[str, Any],
                       internal: Dict[str, Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Computes soft, bounded new-money orientation across strategies with explicit plain-Spanish reasons."""
    from src.strategy_registry import all_strategies, macro_profile_of, strategy_label

    acfg = cfg["allocation"]
    base_weights = dict(acfg["base_weights"])
    for s in all_strategies():
        base_weights.setdefault(s.strategy_id, 0.0)
    labels = {sid: strategy_label(sid) for sid in base_weights}
    # Strategies with explicit positive base weight participate in Macro tilts & simplex clamping;
    # newly added strategies with 0 % base weight remain at 0 % until the user allocates them in Ajustes.
    weights = {sid: float(w) for sid, w in base_weights.items() if float(w) > 0.0}
    zero_sids = [sid for sid, w in base_weights.items() if float(w) <= 0.0]
    tilts = acfg["tilts"]
    reasons: List[str] = []

    def _apply(tilt_key: str, why: str) -> None:
        tmap = tilts.get(tilt_key) or {}
        for sid in weights:
            if sid in tmap:
                weights[sid] += tmap[sid]
            else:
                prof = macro_profile_of(sid)
                if prof in tmap:
                    weights[sid] += tmap[prof]
        reasons.append(why)

    def _shift_one(target_sid: str, delta: float, why: str) -> None:
        if target_sid not in weights or abs(delta) < 1e-9:
            return
        others = [k for k in weights if k != target_sid]
        weights[target_sid] += delta
        if others:
            share = -delta / len(others)
            for k in others:
                weights[k] += share
        reasons.append(why)

    from src import i18n
    c = i18n.choose

    # 1. Rates: level (no penalty on self-funded compounders) + velocity of 2Y / 10Y / real 10Y
    if rates["level"] == "altos":
        _apply("high_real_rates", c(*_ALLOCATION_REASON_PAIRS["high_real_rates"]))
    elif rates["level"] == "bajos":
        _apply("low_real_rates", c(*_ALLOCATION_REASON_PAIRS["low_real_rates"]))

    trend_keys = {"us2y_trend_3m": c("2 años", "2Y"), "trend_3m": c("10 años nominal", "10Y nominal"),
                  "real_trend_3m": c("10 años real", "10Y real")}
    falling = [lbl for k, lbl in trend_keys.items() if rates.get(k) == "bajando"]
    rising = [lbl for k, lbl in trend_keys.items() if rates.get(k) == "subiendo"]
    rate_conflict = bool(falling and rising)
    if falling:
        _apply("rates_falling_fast", c(*_ALLOCATION_REASON_PAIRS["rates_falling_fast"]))
        if rate_conflict:
            # Opposite fast moves: the fall keeps its priority (approved rule) and the contradiction is shown.
            reasons.append(c(
                f"Direcciones opuestas: baja rápido {', '.join(falling)} y sube rápido {', '.join(rising)}; "
                "se mantiene la prioridad de la bajada.",
                f"Opposite directions: {', '.join(falling)} falling fast while {', '.join(rising)} rising fast; "
                "the fall keeps priority.",
            ))
    elif rising:
        _apply("rates_rising_fast", c(*_ALLOCATION_REASON_PAIRS["rates_rising_fast"]))

    # 2. Credit: direction + weakest tier (CCC/NFCI) separated from static level
    c_dir = credit.get("direction")
    c_state = credit["state"]
    if c_dir == "ensanchandose" or credit.get("sharp_widening") or credit.get("nfci_state") == "estres":
        _apply("credit_widening", c(*_ALLOCATION_REASON_PAIRS["credit_widening"]))
    elif c_state in ("estres", "tenso") and c_dir == "estrechandose":
        _apply("credit_easing_from_tension", c(*_ALLOCATION_REASON_PAIRS["credit_easing_from_tension"]))
    elif c_state == "estres":
        _apply("credit_stress", c(*_ALLOCATION_REASON_PAIRS["credit_stress"]))
    elif c_state == "tenso" or credit.get("ccc_state") in ("tenso", "estres"):
        _apply("credit_tense", c(*_ALLOCATION_REASON_PAIRS["credit_tense"]))
    elif c_state == "relajado" and rates["level"] != "altos":
        _apply("credit_relaxed_and_normal_rates", c(*_ALLOCATION_REASON_PAIRS["credit_relaxed_and_normal_rates"]))

    # 3. Volatility & strategy-specific index pullbacks (contrarian when credit is not blowing up)
    credit_expanding = bool(c_dir == "ensanchandose" or credit.get("sharp_widening"))
    if tactical["vix_state"] == "panico":
        _apply("vix_panic", c(*_ALLOCATION_REASON_PAIRS["vix_panic"]))
    if tactical.get("iwm_state") in ("correccion", "mercado_bajista") and not credit_expanding:
        _apply("iwm_pullback_opportunity", c(*_ALLOCATION_REASON_PAIRS["iwm_pullback_opportunity"]))
    if tactical.get("qqq_state") in ("correccion", "mercado_bajista") and not credit_expanding:
        _apply("qqq_pullback_opportunity", c(*_ALLOCATION_REASON_PAIRS["qqq_pullback_opportunity"]))

    # 4. Internal FAST/DEEP valuation thermometer (disabled by default in config/macro.json v2.3.0)
    itcfg = acfg["internal_thermometer"]
    thermometer_on = bool(itcfg.get("enabled", False))
    min_deep = int(itcfg["min_deep_analysed"])
    att_ex = float(itcfg["attractive_excess_return_pts"])
    str_ex = float(itcfg["stretched_excess_return_pts"])
    att_tilt = float(itcfg["attractive_tilt"])
    str_tilt = float(itcfg["stretched_tilt"])
    fast_att = float(itcfg["fast_val_attractive"])
    fast_str = float(itcfg["fast_val_stretched"])
    fast_tilt = float(itcfg["fast_val_tilt"])
    scar_tilt = float(itcfg["scarcity_tilt"])
    hurdles = rates["strategy_hurdle_rates_pct"]

    for sid in (list(weights) if thermometer_on else []):
        info = internal.get(sid)
        if not info:
            continue
        lbl = labels.get(sid, sid).split(" (")[0]
        hurdle_dec = float(hurdles.get(sid, cfg["thresholds"]["equity_hurdle_rate_pct"])) / 100.0
        d_ret = info.get("deep_weighted_return_median")
        val_med = info.get("selected_valuation_median")
        if (info.get("deep_analysed") or 0) >= min_deep and d_ret is not None:
            excess = d_ret - hurdle_dec
            if excess >= att_ex:
                _shift_one(
                    sid, att_tilt,
                    f"Termómetro interno ({lbl}): la rentabilidad esperada mediana de sus análisis DEEP es del {F.pct(d_ret)} "
                    f"({F.num(excess * 100, 1)} puntos sobre la exigida del {F.pct(hurdle_dec, 0)}) → algo más de peso.",
                )
            elif excess < str_ex:
                _shift_one(
                    sid, str_tilt,
                    f"Termómetro interno ({lbl}): la rentabilidad esperada mediana de sus análisis DEEP ({F.pct(d_ret)}) "
                    f"queda por debajo de la exigida ({F.pct(hurdle_dec, 0)}) → algo menos de peso: hoy está cara.",
                )
        elif info.get("selected_count") is not None and info.get("manual_eligible_count") is not None and (info["selected_count"] + info["manual_eligible_count"]) == 0:
            _shift_one(
                sid, scar_tilt,
                f"Termómetro interno ({lbl}): ninguna empresa de FAST supera el umbral para DEEP → algo menos de peso por falta de oportunidades.",
            )
        elif val_med is not None:
            if val_med >= fast_att:
                _shift_one(
                    sid, fast_tilt,
                    f"Termómetro interno ({lbl}): las 15 mejores empresas de FAST cotizan baratas (puntuación de valoración "
                    f"mediana {F.num(val_med, 1)} sobre 100; más alta = más barata) → algo más de peso.",
                )
            elif val_med < fast_str:
                _shift_one(
                    sid, -fast_tilt,
                    f"Termómetro interno ({lbl}): las 15 mejores empresas de FAST cotizan caras (puntuación de valoración "
                    f"mediana {F.num(val_med, 1)} sobre 100) → algo menos de peso para no pagar múltiplos altos.",
                )

    lo = min(acfg["min_weight"], 1.0 / len(weights)) if weights else acfg["min_weight"]
    hi = acfg["max_weight"]
    # Project weights onto the bounded simplex [lo, hi] summing strictly to 1.0
    w = {k: max(lo, min(hi, v)) for k, v in weights.items()}
    for _ in range(10):
        rem = 1.0 - sum(w.values())
        if abs(rem) < 1e-9:
            break
        free = [k for k, v in w.items() if (rem > 0 and v < hi - 1e-9) or (rem < 0 and v > lo + 1e-9)]
        if not free:
            break
        step = rem / len(free)
        for k in free:
            w[k] = max(lo, min(hi, w[k] + step))
    final_w = {k: round(v, 3) for k, v in w.items()}
    diff = round(1.0 - sum(final_w.values()), 3)
    if diff != 0 and final_w:
        adj_k = max(final_w, key=lambda k: final_w[k] if diff < 0 else (hi - final_w[k]))
        final_w[adj_k] = round(final_w[adj_k] + diff, 3)
    for zsid in zero_sids:
        final_w[zsid] = 0.0

    if not reasons:
        reasons.append("Clima equilibrado sin extremos claros: se mantiene el reparto base.")

    active_ids = [sid for sid in final_w if sid in internal] if thermometer_on else []
    internal_note = (
        f"Estrategias con termómetro interno activo: {', '.join(active_ids)}."
        if active_ids else (
            "Termómetro interno desactivado en configuración: orientación basada únicamente en variables de mercado."
            if not thermometer_on
            else "Sin ejecuciones FAST/DEEP locales cargadas; orientación basada solo en clima de mercado."
        )
    )

    return {
        "base_weights": base_weights,
        "suggested_weights": final_w,
        "labels": labels,
        "reasons": reasons,
        "rate_direction_conflict": rate_conflict,
        "internal_note": internal_note,
    }


def deep_context_line(snap: Dict[str, Any]) -> str:
    """Compact 1–2 line market-climate note safe to show as light context in DEEP (never alters DCF)."""
    r = snap["rates"]
    c = snap["credit"]
    t = snap["tactical"]
    nom = r["us10y"]["value"]
    real = r["us10y_real"]["value"]
    r2 = (r.get("us2y") or {}).get("value")
    hy = c["hy_oas"]["value"]
    vix = t["vix"]["value"]
    iwm_dd = t.get("iwm_drawdown_52w")
    bits = []
    if nom is not None:
        r_s = f" (real {real:.2f} %)" if real is not None else ""
        r2_s = f", 2A al {r2:.2f} %" if r2 is not None else ""
        bits.append(f"bono EE. UU. 10A al {nom:.2f} %{r_s}{r2_s}")
    if hy is not None:
        d_s = f", {c['direction']}" if c.get("direction") not in (None, "sin_dato", "estable") else ""
        bits.append(f"crédito High Yield en {hy:.2f} % ({c['state']}{d_s})")
    if vix is not None:
        bits.append(f"VIX en {vix:.1f} ({t['vix_state']})")
    if iwm_dd is not None:
        bits.append(f"IWM {iwm_dd * 100:+.1f} % desde máximos")
    return f"Contexto de mercado a {snap['cutoff']}: " + "; ".join(bits) + "." if bits else ""


def evaluate(series: Dict[str, SeriesPoints], cutoff: str,
             internal: Optional[Dict[str, Dict[str, Any]]] = None,
             cfg: Optional[Dict[str, Any]] = None,
             downloads: Optional[Dict[str, Optional[str]]] = None,
             now: Optional[Any] = None) -> Dict[str, Any]:
    """Pure deterministic evaluation from pre-loaded series (easy to unit-test without network).

    `freshness` dates every series against its own calendar; without proof that every decisive series is
    current the snapshot is `complete: False` and consumers keep the last complete reading."""
    c = cfg or load()
    win = c["windows_trading_days"]
    hyrs = c["history_years"]
    min_pyrs = float(c["min_percentile_years"])

    keys = ("us2y", "us10y", "us10y_real", "curve_10y_2y", "hy_oas", "bbb_oas", "ccc_oas", "nfci",
            "vix", "vix3m", "spy", "qqq", "iwm")
    # Keep the last revision of a date, never a later observation.
    from src.fetch.sessions import last_closed_session

    ref = min(date.fromisoformat(cutoff), last_closed_session(now))
    specs = _series_specs(c)
    present = [k for k in specs if k in keys or series.get(k)]
    available = {k: (_expected_observation(specs[k], ref)[0] or ref).isoformat() for k in present}
    series = {k: sorted({d: v for d, v in series.get(k) or []
                         if d <= available[k] and math.isfinite(v)}.items()) for k in present}
    freshness = series_freshness(series, cutoff, c, downloads, now)
    unproven = completeness(freshness, c)
    stats = {k: _series_stats(series.get(k) or [], win, hyrs, cutoff, min_pyrs) for k in keys}
    rates = _evaluate_rates(stats["us2y"], stats["us10y"], stats["us10y_real"], c)
    credit = _evaluate_credit(stats["hy_oas"], stats["bbb_oas"], stats["ccc_oas"], stats["nfci"], c)
    curve = _evaluate_curve(series.get("curve_10y_2y") or [], stats["curve_10y_2y"], c)
    tactical = _evaluate_tactical(
        stats["vix"], stats["vix3m"],
        series.get("spy") or [], stats["spy"],
        series.get("qqq") or [], stats["qqq"],
        series.get("iwm") or [], stats["iwm"],
        credit, c,
    )
    int_data = internal if internal is not None else internal_strategies(cutoff)
    alloc = suggest_allocation(rates, credit, tactical, int_data, c)

    snap = {
        "macro_config_version": c["version"],
        "cutoff": cutoff,
        "rates": rates,
        "credit": credit,
        "curve": curve,
        "tactical": tactical,
        "internal_strategies": int_data,
        "allocation": alloc,
        "technical_contract": {
            "vix": tactical["vix"]["value"],
            "vix_state": tactical["vix_state"],
            "vix_backwardation": tactical["vix_backwardation"],
            "spy_above_sma200": tactical["spy_above_sma200"],
            "spy_drawdown_52w": tactical["spy_drawdown_52w"],
            "qqq_above_sma200": tactical["qqq_above_sma200"],
            "qqq_drawdown_52w": tactical["qqq_drawdown_52w"],
            "iwm_above_sma200": tactical["iwm_above_sma200"],
            "iwm_drawdown_52w": tactical["iwm_drawdown_52w"],
            "credit_state": credit["state"],
            "credit_direction": credit["direction"],
            "ccc_state": credit["ccc_state"],
            "nfci_state": credit["nfci_state"],
            "hy_sharp_widening_1m": credit["sharp_widening_1m"],
            "hy_sharp_widening_3m": credit["sharp_widening_3m"],
            "hy_sharp_widening": credit["sharp_widening"],
            "us2y": rates["us2y"]["value"],
            "alert_level": tactical["alert_level"],
            "alert_label": tactical["alert_label"],
            "stressed_tranches": tactical["alert_level"] >= c["thresholds"]["alert_levels"]["stressed_tranches_from_level"],
        },
    }
    snap["freshness"] = freshness
    snap["complete"] = not unproven
    snap["incomplete_series"] = unproven
    snap["deep_context_line"] = deep_context_line(snap) if not unproven else ""
    return snap



def _keep_same_day_reading(snap: Dict[str, Any]) -> None:
    """A run without a new reading (update from Home or at startup, assistant without answer) replaces the day's
    snapshot: it keeps the LLM reading already published for that cutoff while the figures and states it was
    written on are still the same."""
    import json as _json

    from src.db import connect as _db_connect, db_path as _db_path
    from src.macro.explain import basis as _explain_basis

    if not _db_path().is_file():
        return
    conn = _db_connect()
    try:
        row = conn.execute("SELECT payload_json FROM macro_snapshot WHERE cutoff = ?", (snap["cutoff"],)).fetchone()
    finally:
        conn.close()
    prev = _json.loads(row["payload_json"]) if row and row["payload_json"] else {}
    if prev.get("explain_status") != "done" or not prev.get("llm_commentary") or not prev.get("explain_basis"):
        return
    if prev["explain_basis"] != _explain_basis(snap):
        return
    for k in ("explain_status", "explain_llm_key", "llm_commentary", "explain_basis", "news_count"):
        if k in prev:
            snap[k] = prev[k]

def run(cutoff: Optional[str] = None, online: bool = True,
        explain: bool = False, include_tracked: bool = False) -> Tuple[Dict[str, Any], Path, Path]:
    """Fetches/reads series up to `cutoff`, evaluates market climate, persists snapshot to SQLite
    (`macro_snapshot`) and optionally runs the full tracked-companies check (point 51).
    """
    from src.db import connect as _db_connect
    from src.macro.report import render_markdown
    from src import state as _state

    cut = cutoff or date.today().isoformat()
    series = load_all_series(cut, online=online)
    from src.macro.fetch import series_downloads
    snap = evaluate(series, cut, downloads=series_downloads())

    if not snap["complete"]:
        snap["explain_status"] = "incomplete"
    elif explain:
        if not _is_llm_enabled():
            snap["explain_status"] = "skipped_no_llm"
        else:
            from src.macro.explain import run_explain

            headlines = fetch_finnhub_general(cut, online=online)
            snap["news_count"] = len(headlines)
            conn_ex = _db_connect()
            try:
                key, commentary, errors = run_explain(conn_ex, snap, headlines)
            finally:
                conn_ex.close()
            if commentary is not None:
                from src.macro.explain import basis as _explain_basis

                snap["explain_status"] = "done"
                snap["explain_llm_key"] = key
                snap["llm_commentary"] = commentary
                snap["explain_basis"] = _explain_basis(snap)
            elif errors:
                snap["explain_status"] = "invalid"
                snap["explain_llm_key"] = key
                snap["explain_errors"] = errors
            else:
                snap["explain_status"] = "waiting"
                snap["explain_queue_key"] = key
    else:
        snap["explain_status"] = "off"
    if snap["complete"] and not snap.get("llm_commentary"):
        _keep_same_day_reading(snap)

    conn_m = _db_connect()
    try:
        _state.save_macro_snapshot(conn_m, snap)
        if include_tracked:
            from src.monitoring.update import run_full_update

            tracked_res = run_full_update(
                cutoff=cut,
                online=online,
                force_refresh=online,
                refresh_macro=False,
                conn=conn_m,
                review_kind="macro_general",
            )
            snap["tracked_summary"] = {
                "targets": tracked_res["monitoring"]["targets"],
                "price_only": tracked_res["monitoring"].get("price_only", []),
                "entry_level_hit": tracked_res["monitoring"].get("entry_level_hit", []),
                "deep_required": tracked_res["monitoring"].get("deep_required", []),
                "review_run_id": tracked_res["monitoring"].get("review_run_id"),
            }
            _state.save_macro_snapshot(conn_m, snap)
    finally:
        conn_m.close()

    out_dir = settings.DATA_DIR / "macro"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{cut}.json"
    md_path = out_dir / f"{cut}.md"
    json_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(snap), encoding="utf-8")
    return snap, json_path, md_path
