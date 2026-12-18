"""Complete deterministic technical profile builder (fixes all 6 empty sections and bugs from old `tecnica`)."""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from src.technical.config import load
from src.technical.indicators import (
    add_all_indicators,
    calculate_drawdowns,
    calculate_market_sensitivity,
    calculate_relative_strength,
    calculate_returns,
    resample_weekly,
)
from src.technical.structure import (
    calculate_zones,
    detect_pivots,
    evaluate_zone_interactions,
    find_confluences,
)


def _num(v: Any, dec: int = 4) -> Optional[float]:
    if v is None or (isinstance(v, float) and np.isnan(v)) or pd.isna(v):
        return None
    return round(float(v), dec)


def calculate_regime(df: pd.DataFrame, rules: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic trend regime with fixed rolling `crosses_window` and explicit supporting/contradictory reasons."""
    if df.empty or len(df) < 200 or "sma200" not in df.columns or pd.isna(df["sma200"].iloc[-1]):
        return {
            "value": "INSUFFICIENT_DATA",
            "reliability": "LOW",
            "supporting_conditions": [],
            "contradictory_conditions": ["Menos de 200 sesiones disponibles"],
        }

    last = df.iloc[-1]
    c = float(last["close"])
    s20 = float(last["sma20"]) if pd.notna(last.get("sma20")) else c
    s50 = float(last["sma50"]) if pd.notna(last.get("sma50")) else c
    s200 = float(last["sma200"])
    atr = float(last["atr14"]) if pd.notna(last.get("atr14")) else 0.0
    atr_pct = float(last["atr14_pct"]) if pd.notna(last.get("atr14_pct")) else 0.0

    eps = float(rules["slope_epsilon"])
    s50_slope = float(last["sma50_slope_20d_ann"]) if pd.notna(last.get("sma50_slope_20d_ann")) else 0.0
    s200_slope = float(last["sma200_slope_63d_ann"]) if pd.notna(last.get("sma200_slope_63d_ann")) else 0.0
    s50_rising, s50_falling = s50_slope > eps, s50_slope < -eps
    s200_rising, s200_falling = s200_slope > eps, s200_slope < -eps
    s200_flat = not s200_rising and not s200_falling

    adx = float(last["adx14"]) if pd.notna(last.get("adx14")) else 0.0
    pdi = float(last["adx14_plus_di"]) if pd.notna(last.get("adx14_plus_di")) else 0.0
    mdi = float(last["adx14_minus_di"]) if pd.notna(last.get("adx14_minus_di")) else 0.0

    # FIXED BUG from old tecnica: count crosses strictly inside the trailing `crosses_window`!
    cw = int(rules["crosses_window"])
    tail = df.tail(cw)
    crosses20, crosses50 = 0, 0
    if len(tail) >= 3:
        s20_signs = np.sign((tail["close"] - tail["sma20"]).dropna())
        s20_signs = s20_signs[s20_signs != 0]
        if len(s20_signs) > 1:
            crosses20 = int((s20_signs.diff().dropna() != 0).sum())
        s50_signs = np.sign((tail["close"] - tail["sma50"]).dropna())
        s50_signs = s50_signs[s50_signs != 0]
        if len(s50_signs) > 1:
            crosses50 = int((s50_signs.diff().dropna() != 0).sum())

    is_strong_up = (c > s20 > s50 > s200) and s50_rising and s200_rising and adx >= rules["adx_strong_trend"] and pdi > mdi
    is_up = (c > s50 > s200) and not s200_falling and not is_strong_up
    is_up_pullback = (s50 > s200) and (s200_rising or s200_flat) and (c < s20) and (c >= s50 - 0.5 * atr)
    is_strong_dn = (c < s20 < s50 < s200) and s50_falling and s200_falling and adx >= rules["adx_strong_trend"] and mdi > pdi
    is_dn = (c < s50 < s200) and not s200_rising and not is_strong_dn
    is_dn_rally = (s50 < s200) and (s200_falling or s200_flat) and (c > s20) and (c <= s200) and not is_up

    regime = "RANGE"
    if is_strong_up:
        regime = "STRONG_UPTREND"
    elif is_strong_dn:
        regime = "STRONG_DOWNTREND"
    elif is_up:
        regime = "UPTREND"
    elif is_dn:
        regime = "DOWNTREND"
    elif is_up_pullback:
        regime = "UPTREND_PULLBACK"
    elif is_dn_rally:
        regime = "DOWNTREND_RALLY"

    if atr_pct > float(rules["high_vol_atr_pct"]) and adx < float(rules["high_vol_adx_below"]):
        regime = "HIGH_VOLATILITY_UNCLEAR"

    supporting: List[str] = []
    contradictory: List[str] = []
    if c > s200:
        supporting.append("Precio por encima de la SMA200")
    else:
        (supporting if "DOWN" in regime else contradictory).append("Precio por debajo de la SMA200")
    if s50 > s200:
        (supporting if "UP" in regime else contradictory).append("SMA50 por encima de SMA200")
    else:
        (supporting if "DOWN" in regime else contradictory).append("SMA50 por debajo de SMA200")
    if adx >= rules["adx_strong_trend"]:
        supporting.append(f"ADX en {adx:.1f} confirma fuerza direccional")
    else:
        contradictory.append(f"ADX bajo ({adx:.1f}) indica poca fuerza direccional")
    if crosses50 >= int(rules["frequent_crossing_threshold"]):
        contradictory.append(f"Cruces frecuentes sobre SMA50 ({crosses50} en {cw} sesiones)")

    rel = "MEDIUM"
    if ("STRONG" in regime) or (s50_rising and s200_rising and c > s200) or (s50_falling and s200_falling and c < s200):
        rel = "HIGH"
    if crosses50 >= int(rules["frequent_crossing_threshold"]) or regime == "HIGH_VOLATILITY_UNCLEAR":
        rel = "LOW"

    return {
        "value": regime,
        "reliability": rel,
        "crosses_sma20_20d": crosses20,
        "crosses_sma50_20d": crosses50,
        "supporting_conditions": supporting,
        "contradictory_conditions": contradictory,
    }


def calculate_extension(df: pd.DataFrame, rules: Dict[str, Any]) -> Dict[str, Any]:
    if df.empty or pd.isna(df["atr14"].iloc[-1]) or float(df["atr14"].iloc[-1]) <= 0:
        return {"extension_status": "INSUFFICIENT_DATA"}
    last = df.iloc[-1]
    c = float(last["close"])
    atr = float(last["atr14"])
    rsi = float(last["rsi14"]) if pd.notna(last.get("rsi14")) else 50.0
    s20 = float(last["sma20"]) if pd.notna(last.get("sma20")) else c
    s50 = float(last["sma50"]) if pd.notna(last.get("sma50")) else c
    d20 = (c - s20) / atr
    d50 = (c - s50) / atr

    hi_ext = int(d20 >= rules["highly_extended_sma20_atr"]) + int(d50 >= rules["highly_extended_sma50_atr"]) + int(rsi >= rules["highly_extended_rsi"])
    ext = int(d20 >= rules["extended_sma20_atr"]) + int(d50 >= rules["extended_sma50_atr"]) + int(rsi >= rules["extended_rsi"])
    deep_os = int(d20 <= rules["deeply_oversold_sma20_atr"]) + int(d50 <= rules["deeply_oversold_sma50_atr"]) + int(rsi <= rules["deeply_oversold_rsi"])

    if hi_ext >= 3:
        status = "HIGHLY_EXTENDED"
    elif ext >= 2:
        status = "EXTENDED"
    elif deep_os >= 2:
        status = "DEEPLY_OVERSOLD"
    elif rsi <= rules["oversold_rsi"]:
        status = "OVERSOLD"
    else:
        status = "NORMAL"

    return {
        "extension_status": status,
        "distance_sma20_atr": round(d20, 2),
        "distance_sma50_atr": round(d50, 2),
        "rsi14": round(rsi, 1),
    }


def calculate_compression_and_expansion(df: pd.DataFrame, comp_rules: Dict[str, Any],
                                        exp_rules: Dict[str, Any]) -> tuple:
    """Real volatility compression AND volatility expansion (replaces the old `NONE` stub)."""
    if len(df) < 60 or "atr14_pct" not in df.columns or pd.isna(df["atr14_pct"].iloc[-1]):
        return (
            {"compression_status": "INSUFFICIENT_DATA"},
            {"expansion_status": "INSUFFICIENT_DATA"},
        )
    atr_pct = df["atr14_pct"]
    m20 = float(atr_pct.rolling(20).mean().iloc[-1])
    m60 = float(atr_pct.rolling(60).mean().iloc[-1])
    atr_ratio = m20 / m60 if m60 > 0 else 1.0

    rv20 = float(df["realized_volatility_20d"].iloc[-1]) if pd.notna(df["realized_volatility_20d"].iloc[-1]) else np.nan
    rv60_m = float(df["realized_volatility_20d"].rolling(60).mean().iloc[-1]) if pd.notna(df["realized_volatility_20d"].rolling(60).mean().iloc[-1]) else np.nan
    rv_ratio = (rv20 / rv60_m) if (not np.isnan(rv20) and not np.isnan(rv60_m) and rv60_m > 0) else 1.0

    if atr_ratio <= comp_rules["atr_compression_ratio"] and rv_ratio <= comp_rules["volatility_compression_threshold"]:
        c_status = "VOLATILITY_COMPRESSION"
    elif atr_ratio <= comp_rules["atr_moderate_ratio"]:
        c_status = "MODERATE"
    else:
        c_status = "NONE"

    if atr_ratio >= exp_rules["strong_expansion_ratio"] or rv_ratio >= exp_rules["strong_expansion_ratio"]:
        e_status = "STRONG_EXPANSION"
    elif atr_ratio >= exp_rules["moderate_expansion_ratio"] or rv_ratio >= exp_rules["moderate_expansion_ratio"]:
        e_status = "MODERATE_EXPANSION"
    else:
        e_status = "NONE"

    return (
        {
            "compression_status": c_status,
            "atr_20_to_60_ratio": round(atr_ratio, 3),
            "rv_20_to_60_ratio": round(rv_ratio, 3),
        },
        {
            "expansion_status": e_status,
            "atr_20_to_60_ratio": round(atr_ratio, 3),
            "rv_20_to_60_ratio": round(rv_ratio, 3),
        },
    )


def calculate_trend_exit(
    df_feat: pd.DataFrame,
    df_weekly: pd.DataFrame,
    pivots: List[Dict[str, Any]],
    supports: List[Dict[str, Any]],
    broken: List[Dict[str, Any]],
    cur_atr: float,
    rules: Dict[str, Any],
    sma_weeks: Optional[int] = None,
    step1_sma_weeks: Optional[int] = None,
) -> Dict[str, Any]:
    """Deterministic end-of-trend detector combining 3 independent pillars:
      1. Structural support breakdown or Lower-High + Lower-Low swing sequence.
      2. Weekly close below the strategy trend moving average (SMA 40w / 50w).
      3. Momentum/distribution deterioration (close < SMA50 with falling SMA50 and bearish DI or distribution volume).

    Returns status in {INTACT, EARLY_WARNING, TREND_BROKEN} plus the exact Option 2 exit references:
      - `structural_support_level` (nearest strong/medium support lower bound - buffer * ATR)
      - `sma_40w`, `sma_50w`, and the active strategy weekly SMA level.
    """
    if df_feat.empty:
        return {"status": "INSUFFICIENT_DATA", "signals_count": 0, "signals": []}

    te = rules.get("trend_exit") or {}
    buf_atr = float(te["support_buffer_atr"])
    dist_vol_th = float(te["distribution_up_down_vol_below"])
    adx_min = float(te["adx_min_trend"])
    slope_neg = float(te["slope_negative_below"])
    active_w = int(sma_weeks or te["default_sma_weeks"])
    s1_w = int(step1_sma_weeks or te.get("default_step1_sma_weeks", 20))

    last = df_feat.iloc[-1]
    c = float(last["close"])
    s50 = float(last["sma50"]) if pd.notna(last.get("sma50")) else None
    s50_slope = float(last["sma50_slope_20d_ann"]) if pd.notna(last.get("sma50_slope_20d_ann")) else 0.0
    adx = float(last["adx14"]) if pd.notna(last.get("adx14")) else 0.0
    pdi = float(last["adx14_plus_di"]) if pd.notna(last.get("adx14_plus_di")) else 0.0
    mdi = float(last["adx14_minus_di"]) if pd.notna(last.get("adx14_minus_di")) else 0.0
    ud_vol = float(last["up_down_volume_ratio_20d"]) if pd.notna(last.get("up_down_volume_ratio_20d")) else 1.0

    # Weekly closes + respected-uptrend moving average detection
    wk_close = None
    sma_40w = None
    sma_50w = None
    wc = pd.Series(dtype=float)
    if df_weekly is not None and not df_weekly.empty and "close" in df_weekly.columns:
        wc = pd.to_numeric(df_weekly["close"], errors="coerce").dropna()
        if not wc.empty:
            wk_close = round(float(wc.iloc[-1]), 2)
            if len(wc) >= 40:
                sma_40w = round(float(wc.tail(40).mean()), 2)
            if len(wc) >= 50:
                sma_50w = round(float(wc.tail(50).mean()), 2)

    # the windows the strategy asks for (Step 1 preventive weekly SMA + Step 2 definitive weekly SMA)
    active_sma = round(float(wc.tail(active_w).mean()), 2) if len(wc) >= active_w else None
    below_active_sma = bool(active_sma is not None and wc.iloc[-1] < wc.tail(active_w).mean())
    step1_sma = round(float(wc.tail(s1_w).mean()), 2) if (s1_w < active_w and len(wc) >= s1_w) else None
    below_step1_sma = bool(step1_sma is not None and wc.iloc[-1] < wc.tail(s1_w).mean())

    # Identify the moving average empirically respected during the uptrend (definitive exit signal)
    cand_ws = sorted({int(w) for w in (te.get("candidate_sma_weeks") or [10, 20, 30, 40, 50])} | {active_w})
    look_w = int(te.get("uptrend_lookback_weeks", 36))
    min_resp_share = float(te.get("min_respected_share", 0.80))
    max_breaches = int(te.get("max_breaches_respected", 2))
    respected_candidates: List[Dict[str, Any]] = []
    if len(wc) >= 12:
        # Exclude the most recent completed week when judging whether the trend respected the MA prior to any break
        hist_wc = wc.iloc[:-1] if len(wc) > 12 else wc
        for w in cand_ws:
            if len(wc) < w + 4:
                continue
            roll_full = wc.rolling(w).mean()
            roll_hist = hist_wc.rolling(w).mean().dropna().tail(look_w)
            if len(roll_hist) < 8:
                continue
            aligned_c = hist_wc.loc[roll_hist.index]
            above_mask = aligned_c >= roll_hist
            share = float(above_mask.mean())
            breaches = int((~above_mask).sum())
            rising = bool(float(roll_hist.iloc[-1]) >= float(roll_hist.iloc[0]) * 0.99)
            cur_lvl = round(float(roll_full.iloc[-1]), 2) if pd.notna(roll_full.iloc[-1]) else None
            if cur_lvl is not None and share >= min_resp_share and breaches <= max_breaches and rising:
                respected_candidates.append({
                    "weeks": w,
                    "level": cur_lvl,
                    "respected_share": round(share, 3),
                    "breaches": breaches,
                    "label": f"SMA {w} semanas",
                })
    # Definitive signal: tightest respected weekly MA of the uptrend (preferring >= 20w if available so 10w can serve as Step 1)
    definitive_ref = None
    if respected_candidates:
        med_or_long = [x for x in respected_candidates if x["weeks"] >= 20]
        definitive_ref = med_or_long[0] if med_or_long else respected_candidates[-1]
    elif active_sma is not None:
        definitive_ref = {
            "weeks": active_w,
            "level": active_sma,
            "respected_share": None,
            "breaches": None,
            "label": f"SMA {active_w} semanas (referencia de estrategia)",
        }

    definitive_level = definitive_ref["level"] if definitive_ref else None
    definitive_label = definitive_ref["label"] if definitive_ref else None
    below_definitive = bool(wk_close is not None and definitive_level is not None and wk_close < definitive_level)

    # Structural support reference (Option 2): prefer nearest STRONG/MEDIUM support below price, else nearest support or last LOW pivot
    strong_sups = [z for z in supports if z.get("strength") in ("STRONG", "MEDIUM")]
    ref_zone = strong_sups[0] if strong_sups else (supports[0] if supports else None)
    low_pivots = [p for p in pivots if p.get("pivot_type") == "LOW"]
    high_pivots = [p for p in pivots if p.get("pivot_type") == "HIGH"]

    if ref_zone is not None:
        struct_sup_lvl = round(max(0.01, float(ref_zone["lower_bound"]) - buf_atr * cur_atr), 2)
        struct_sup_src = f"soporte {ref_zone['lower_bound']:.2f}–{ref_zone['upper_bound']:.2f} $ ({ref_zone.get('strength', 'VALID')}) − {buf_atr:g} ATR"
    elif low_pivots:
        lp = float(low_pivots[-1]["pivot_price"])
        struct_sup_lvl = round(max(0.01, lp - buf_atr * cur_atr), 2)
        struct_sup_src = f"último mínimo relevante {lp:.2f} $ ({low_pivots[-1]['pivot_date']}) − {buf_atr:g} ATR"
    else:
        struct_sup_lvl = None
        struct_sup_src = None

    # Pillar 1: Structural breakdown (broken support zone OR Dow-theory Lower High + Lower Low break)
    broken_sup = next((z for z in broken if (z.get("recently_broken") or {}).get("role") == "BROKEN_SUPPORT"), None)
    lower_high = len(high_pivots) >= 2 and float(high_pivots[-1]["pivot_price"]) < float(high_pivots[-2]["pivot_price"])
    lower_low_break = False
    if lower_high and low_pivots:
        last_low_p = float(low_pivots[-1]["pivot_price"])
        if c < last_low_p - buf_atr * cur_atr:
            lower_low_break = True

    signals: List[str] = []
    pillar_structure = False
    if broken_sup is not None:
        pillar_structure = True
        bdt = broken_sup["recently_broken"]["date"]
        signals.append(
            f"Ruptura reciente de soporte estructural ({broken_sup['lower_bound']:.2f}–{broken_sup['upper_bound']:.2f} $, {bdt})"
        )
    elif lower_low_break:
        pillar_structure = True
        signals.append(
            f"Secuencia de máximos y mínimos decrecientes (pérdida de mínimo relevante {low_pivots[-1]['pivot_price']:.2f} $)"
        )

    # Pillar 2: Weekly close below respected uptrend MA (or strategy weekly SMA fallback)
    pillar_weekly_sma = below_definitive or below_active_sma
    if below_definitive and definitive_ref is not None:
        signals.append(
            f"Cierre semanal ({wk_close:.2f} $) por debajo de la señal respetada en la tendencia: {definitive_ref['label']} ({definitive_level:.2f} $)"
        )
    elif below_active_sma:
        signals.append(
            f"Cierre semanal ({wk_close:.2f} $) por debajo de la SMA {active_w} semanas ({active_sma:.2f} $)"
        )

    # Pillar 3: Momentum & distribution deterioration (below falling SMA50 + bearish DI or distribution volume)
    below_falling_s50 = bool(s50 is not None and c < s50 and s50_slope < slope_neg)
    bearish_pressure = (adx >= adx_min and mdi > pdi) or (ud_vol < dist_vol_th)
    pillar_momentum = below_falling_s50 and bearish_pressure
    if pillar_momentum:
        why = []
        if adx >= adx_min and mdi > pdi:
            why.append(f"presión bajista (-DI {mdi:.1f} > +DI {pdi:.1f}, ADX {adx:.1f})")
        if ud_vol < dist_vol_th:
            why.append(f"distribución en volumen (ratio alza/baja {ud_vol:.2f})")
        signals.append(f"Bajo SMA 50d descendente ({s50:.2f} $) con " + " y ".join(why))

    n_pillars = int(pillar_structure) + int(pillar_weekly_sma) + int(pillar_momentum)
    if n_pillars >= 2 or (below_definitive and (lower_high or (definitive_ref and definitive_ref.get("respected_share") is not None))) or (pillar_weekly_sma and lower_high):
        status = "TREND_BROKEN"
    elif n_pillars == 1 or (lower_high and below_falling_s50):
        status = "EARLY_WARNING"
        if n_pillars == 0:
            signals.append(f"Máximo decreciente con precio bajo SMA 50d descendente ({s50:.2f} $)")
    else:
        status = "INTACT"

    # 2-step calibrated technical exit levels:
    # Step 1 (preventive partial reduction): strategy weekly SMA (e.g. 20w Small Caps, 30w Compounders),
    #   falling back to faster respected MA / structural support only when weekly history is too short.
    # Step 2 (definitive trend break): strategy weekly SMA (e.g. 40w Small Caps, 50w Compounders),
    #   falling back to respected MA / structural support if weekly history is short.
    step2_level = active_sma if active_sma is not None else (definitive_level if definitive_level is not None else struct_sup_lvl)
    step2_ref = (
        f"SMA {active_w} semanas (cierre semanal)"
        if active_sma is not None else (
            f"{definitive_label}" if definitive_level is not None else (struct_sup_src or "soporte estructural")
        )
    )
    step1_level = None
    step1_ref = None
    if step1_sma is not None:
        step1_level = step1_sma
        step1_ref = f"SMA {s1_w} semanas (cierre semanal)"
    else:
        faster_respected = [
            x for x in respected_candidates
            if definitive_ref and x["weeks"] < definitive_ref["weeks"] and (step2_level is None or x["level"] > step2_level * 1.01)
        ]
        if faster_respected:
            fr0 = faster_respected[0]
            step1_level = fr0["level"]
            step1_ref = f"{fr0['label']} (señal previa respetada {fr0['respected_share']:.0%})"
        elif struct_sup_lvl is not None and (step2_level is None or struct_sup_lvl > step2_level * 1.01):
            step1_level = struct_sup_lvl
            step1_ref = struct_sup_src
        elif s50 is not None and (step2_level is None or s50 > step2_level * 1.01):
            step1_level = round(s50, 2)
            step1_ref = "SMA 50 sesiones (tendencia intermedia)"
        elif struct_sup_lvl is not None:
            step1_level = struct_sup_lvl
            step1_ref = struct_sup_src

    if step1_sma is not None:
        step1_triggered = bool(below_step1_sma or below_active_sma)
        if below_step1_sma and not below_active_sma:
            signals.append(
                f"Cierre semanal ({wk_close:.2f} $) por debajo de la SMA {s1_w} semanas ({step1_sma:.2f} $) — escalón 1"
            )
    else:
        step1_triggered = bool(
            status in ("EARLY_WARNING", "TREND_BROKEN")
            or (step1_level is not None and c < step1_level)
        )
    if active_sma is not None:
        step2_triggered = bool(below_active_sma)
    else:
        step2_triggered = bool(status == "TREND_BROKEN" or below_definitive)

    # Keep overall trend-exit status aligned with calibrated 2-step weekly SMA rules when history is available
    if step1_sma is not None and active_sma is not None:
        status = "TREND_BROKEN" if step2_triggered else ("EARLY_WARNING" if step1_triggered else "INTACT")

    return {
        "status": status,
        "signals_count": len(signals),
        "pillars_triggered": n_pillars,
        "signals": signals,
        "weekly_close": wk_close,
        "sma_40w": sma_40w,
        "sma_50w": sma_50w,
        "step1_sma_weeks": s1_w,
        "step1_sma_level": step1_sma,
        "below_step1_sma": below_step1_sma,
        "strategy_sma_weeks": active_w,
        "strategy_sma_level": active_sma,
        "below_strategy_sma": below_active_sma,
        "below_sma_40w": bool(wk_close is not None and sma_40w is not None and wk_close < sma_40w),
        "below_sma_50w": bool(wk_close is not None and sma_50w is not None and wk_close < sma_50w),
        "below_strategy_sma": below_active_sma,
        "respected_trend_signal": definitive_ref,
        "below_definitive_signal": below_definitive,
        "structural_support_level": struct_sup_lvl,
        "structural_support_source": struct_sup_src,
        "step1_level": step1_level,
        "step1_reference": step1_ref,
        "step1_triggered": step1_triggered,
        "step2_level": step2_level,
        "step2_reference": step2_ref,
        "step2_triggered": step2_triggered,
        "lower_high_detected": lower_high,
        "lower_low_break": lower_low_break,
    }


def chart_rows(df: pd.DataFrame, bars: int = 380) -> list:
    """Compact OHLCV and moving averages from the very same sessions as the profile."""
    return [
        [pd.Timestamp(r.datetime).date().isoformat(), round(r.open, 2), round(r.high, 2),
         round(r.low, 2), round(r.close, 2), r.volume,
         _num(r.sma20, 2), _num(r.sma50, 2), _num(r.sma200, 2)]
        for r in (df.tail(bars) if bars > 0 else df).itertuples(index=False)
    ]


def build_technical_profile(
    ticker: str,
    df_daily_raw: pd.DataFrame,
    spy_daily_raw: pd.DataFrame,
    analysis_date: str,
    provider: str = "CACHE",
    spy_provider: str = "CACHE",
    quality_status: str = "VALID",
    quality_warnings: Optional[List[str]] = None,
    cfg: Optional[Dict[str, Any]] = None,
    strategy_id: str = "",
    include_chart: bool = False,
) -> Dict[str, Any]:
    """Builds the complete deterministic technical profile up to `analysis_date` (zero lookahead)."""
    c = cfg or load()
    rules = c["rules"]
    dt = pd.Timestamp(analysis_date)

    df_d = df_daily_raw[pd.to_datetime(df_daily_raw["datetime"]) <= dt].copy().reset_index(drop=True)
    if df_d.empty:
        raise ValueError(f"Sin datos diarios para {ticker} hasta {analysis_date}")
    spy_d = spy_daily_raw[pd.to_datetime(spy_daily_raw["datetime"]) <= dt].copy().reset_index(drop=True) if not spy_daily_raw.empty else pd.DataFrame()

    df_feat = add_all_indicators(df_d, c)
    last = df_feat.iloc[-1]
    close_v = float(last["close"])
    last_dt = pd.Timestamp(last["datetime"]).strftime("%Y-%m-%d")

    df_weekly = resample_weekly(df_d, cutoff=analysis_date)
    spy_weekly = resample_weekly(spy_d, cutoff=analysis_date) if not spy_d.empty else pd.DataFrame()
    last_week = pd.Timestamp(df_weekly["datetime"].iloc[-1]).strftime("%Y-%m-%d") if not df_weekly.empty else None

    # Core blocks
    regime = calculate_regime(df_feat, rules["trend"])
    ext = calculate_extension(df_feat, rules["extension"])
    comp, exp = calculate_compression_and_expansion(df_feat, rules["compression"], rules["expansion"])
    ret_info = calculate_returns(df_feat, rules["returns"])
    dd_info = calculate_drawdowns(df_feat, rules["drawdowns"])
    rs_info = calculate_relative_strength(df_d, spy_d, c["indicators"]["relative_strength_windows"],
                                         c["indicators"]["relative_strength_signal_pct"])
    ms_info = calculate_market_sensitivity(df_weekly, spy_weekly, rules["market_sensitivity"])

    # Pivots, zones, real interactions, broken zones, confluences
    s_rules = rules["structure"]
    cur_atr = float(last["atr14"]) if pd.notna(last.get("atr14")) and float(last["atr14"]) > 0 else max(close_v * c["planning"]["fallback_atr_pct"], 0.01)
    pivots = detect_pivots(df_feat, int(s_rules["pivot_left_window"]), int(s_rules["pivot_right_window"]))
    zones = calculate_zones(pivots, cur_atr, s_rules)
    zones = evaluate_zone_interactions(zones, df_feat, s_rules)

    valid_zones = [z for z in zones if z["available_from"] <= analysis_date and z["status"] == "VALID"]
    close_r = round(close_v, 2)
    supports = sorted(
        [z for z in valid_zones if close_r > z["upper_bound"]],
        key=lambda z: close_r - z["upper_bound"],
    )[:int(s_rules["max_supports"])]
    resistances = sorted(
        [z for z in valid_zones if close_r < z["lower_bound"]],
        key=lambda z: z["lower_bound"] - close_r,
    )[:int(s_rules["max_resistances"])]
    inside = [z for z in valid_zones if z["lower_bound"] <= close_r <= z["upper_bound"]]
    broken = sorted(
        [z for z in valid_zones if z.get("recently_broken")],
        key=lambda z: z["recently_broken"]["date"],
        reverse=True,
    )[:int(s_rules["max_broken"])]
    confluences = find_confluences(valid_zones, last, dd_info, cur_atr, s_rules)
    from src.technical.config import exit_sma_weeks, exit_step1_sma_weeks

    trend_exit = calculate_trend_exit(
        df_feat, df_weekly, pivots, supports, broken, cur_atr, rules,
        sma_weeks=exit_sma_weeks(c, strategy_id),
        step1_sma_weeks=exit_step1_sma_weeks(c, strategy_id),
    )

    # All 6 previously-empty sections now populated cleanly!
    trend_block = {
        "sma20": _num(last.get("sma20"), 2),
        "sma50": _num(last.get("sma50"), 2),
        "sma200": _num(last.get("sma200"), 2),
        "ema20": _num(last.get("ema20"), 2),
        "close_vs_sma20": _num(last.get("close_vs_sma20"), 4),
        "close_vs_sma50": _num(last.get("close_vs_sma50"), 4),
        "close_vs_sma200": _num(last.get("close_vs_sma200"), 4),
        "close_above_sma50": bool(last.get("close_above_sma50")) if pd.notna(last.get("sma50")) else None,
        "close_above_sma200": bool(last.get("close_above_sma200")) if pd.notna(last.get("sma200")) else None,
        "sma50_above_sma200": bool(last.get("sma50_above_sma200")) if (pd.notna(last.get("sma50")) and pd.notna(last.get("sma200"))) else None,
        "sma50_slope_20d_ann": _num(last.get("sma50_slope_20d_ann"), 4),
        "sma50_slope_20d_r2": _num(last.get("sma50_slope_20d_r2"), 3),
        "sma200_slope_63d_ann": _num(last.get("sma200_slope_63d_ann"), 4),
        "sma200_slope_63d_r2": _num(last.get("sma200_slope_63d_r2"), 3),
    }
    momentum_block = {
        "rsi14": _num(last.get("rsi14"), 1),
        "roc20": _num(last.get("roc20"), 4),
        "roc60": _num(last.get("roc60"), 4),
        "adx14": _num(last.get("adx14"), 1),
        "adx14_plus_di": _num(last.get("adx14_plus_di"), 1),
        "adx14_minus_di": _num(last.get("adx14_minus_di"), 1),
    }
    volatility_block = {
        "atr14": _num(last.get("atr14"), 2),
        "atr14_pct": _num(last.get("atr14_pct"), 10),
        "realized_volatility_20d": _num(last.get("realized_volatility_20d"), 4),
        "realized_volatility_60d": _num(last.get("realized_volatility_60d"), 4),
        "realized_volatility_252d": _num(last.get("realized_volatility_252d"), 4),
        "volatility_20d_to_252d": _num(last.get("volatility_20d_to_252d"), 3),
    }
    volume_block = {
        "volume": int(last["volume"]),
        "adv20": _num(last.get("adv20"), 0),
        "relative_volume": _num(last.get("relative_volume"), 2),
        "volume_sma60": _num(last.get("volume_sma60"), 0),
        "dollar_volume_median20": _num(last.get("dollar_volume_median20"), 0),
        "up_down_volume_ratio_20d": _num(last.get("up_down_volume_ratio_20d"), 2),
    }
    gap_risk_block = {
        "gap_daily": _num(last.get("gap_daily"), 4),
        "gap_abs_mean_252d": _num(last.get("gap_abs_mean_252d"), 4),
        "gap_abs_p95_252d": _num(last.get("gap_abs_p95_252d"), 4),
        "gap_worst_neg_252d": _num(last.get("gap_worst_neg_252d"), 4),
    }

    # Contradictions & technical reliability
    from src import i18n as _i18n
    contradictions: List[str] = []
    if "UPTREND" in regime["value"] and rs_info.get("summary") == "UNDERPERFORMING":
        contradictions.append(_i18n.choose(
            "Tendencia alcista en precio pero fuerza relativa débil frente al S&P 500",
            "Price in uptrend but weak relative strength vs S&P 500",
        ))
    if "DOWNTREND" in regime["value"] and ext.get("extension_status") in ("OVERSOLD", "DEEPLY_OVERSOLD"):
        contradictions.append(_i18n.choose(
            "Tendencia bajista activa aunque con sobreventa a corto plazo",
            "Active downtrend though oversold in the short term",
        ))
    if exp.get("expansion_status") == "STRONG_EXPANSION" and regime["reliability"] == "LOW":
        contradictions.append(_i18n.choose(
            "Expansión fuerte de volatilidad con estructura poco clara",
            "Strong volatility expansion with unclear structure",
        ))
    if broken:
        contradictions.append(_i18n.choose(
            f"Zona técnica rota recientemente ({broken[0]['recently_broken']['role']} el {broken[0]['recently_broken']['date']})",
            f"Recently broken technical zone ({broken[0]['recently_broken']['role']} on {broken[0]['recently_broken']['date']})",
        ))

    if quality_status == "INVALID" or len(df_feat) < 200 or regime["reliability"] == "LOW":
        reliability = "LOW"
    elif len(contradictions) >= 2 or quality_status == "VALID_WITH_WARNINGS" or ms_info.get("status") != "VALID":
        reliability = "MEDIUM"
    else:
        reliability = "HIGH"

    return {
        **({"chart_rows": chart_rows(df_feat)} if include_chart else {}),
        "ticker": ticker,
        "analysis_date": analysis_date,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "market_data_as_of": last_dt,
        "latest_complete_session": last_dt,
        "latest_complete_week": last_week,
        "sessions_loaded": int(len(df_feat)),
        "data_sources": {"ohlcv": provider, "benchmark_spy": spy_provider},
        "config_version": c["version"],
        "data_quality": {
            "status": quality_status,
            "warnings": list(quality_warnings or []),
        },
        "current_price": {
            "open": round(float(last["open"]), 2),
            "high": round(float(last["high"]), 2),
            "low": round(float(last["low"]), 2),
            "close": close_v,
            "as_of": last_dt,
        },
        "trend": trend_block,
        "momentum": momentum_block,
        "regime": regime,
        "extension": ext,
        "volatility": volatility_block,
        "compression": comp,
        "volatility_expansion": exp,
        "volume": volume_block,
        "gap_risk": gap_risk_block,
        "relative_strength": rs_info,
        "returns": ret_info,
        "drawdowns": dd_info,
        "market_sensitivity": ms_info,
        "nearest_support_zones": supports,
        "nearest_resistance_zones": resistances,
        "zones_containing_price": inside,
        "recently_broken_zones": broken,
        "confluence_zones": confluences,
        "trend_exit": trend_exit,
        "contradictions": contradictions,
        "technical_reliability": reliability,
    }
