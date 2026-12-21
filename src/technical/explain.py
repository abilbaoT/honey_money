"""Optional LLM explanation layer for `federales technical --explain`.

Uses the same SQLite cache (`llm_call`) and `deep-llm` skill queue (`data/deep/queue/`) as DEEP and `macro`.
Every figure/price/percentage MUST use a Python `{T:...}` marker; zero stray hand-written numbers or advice words.
"""
import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.deep import llm as deep_llm
from src.technical.config import load, prompt

MARKER = re.compile(r"\{(T:[a-z0-9_]+)\}")
MONTHS_ES = "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre"
ALLOWED = [
    r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b",
    rf"\b\d{{1,2}} de (?:{MONTHS_ES})(?: de (?:19|20)\d{{2}})?",
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s+(?:19|20)\d{2})?\b",
    r"\b(?:19|20)\d{2}\b",
    r"\bS&P\s*500\b",
    r"\b(?:SMA|EMA)\s*(?:20|50|200)\b",
    r"\b(?:RSI|ATR|ADX)-?14\b",
    r"\b(?:52[-\s]*(?:semanas|weeks?)|52s|52w|2[-\s]*(?:años|years?)|3[-\s]*(?:años|years?)|(?:3|6|12)[-\s]*(?:meses|months?)|20[-\s]*(?:sesiones|sessions?))\b",
    r"\b(?:nivel|level)\s*[0-4]\b",
    r"\b(?:alerta|alert)\s*[0-4]\b",
    r"\b(?:tramo|tranche)\s*[1-3]\b",
    r"\b(?:soporte|support)\s*[1-3]\b",
    r"\b(?:resistencia|resistance)\s*[1-3]\b",
]


def _usd(v: Optional[float]) -> Optional[str]:
    from src import i18n

    return i18n.fmt_price_usd(v, 2)


def _pct(v: Optional[float], dec: int = 1, signed: bool = False) -> Optional[str]:
    from src import i18n

    return i18n.fmt_pct(v, dec, signed)


def _num(v: Optional[float], dec: int = 2) -> Optional[str]:
    from src import i18n

    return i18n.fmt_num(v, dec)


def markers(profile: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, str]:
    align = plan["price_valuation_alignment"]
    fc = plan["fundamental_context"]
    mc = plan["macro_context"]
    tr = profile["trend"]
    mo = profile["momentum"]
    vo = profile["volatility"]
    dd = profile["drawdowns"]
    rs = profile["relative_strength"]
    ms = profile["market_sensitivity"]
    inv = plan["technical_invalidation"]
    out: Dict[str, str] = {}

    def put(k: str, v: Optional[str]) -> None:
        if v is not None:
            out[f"T:{k}"] = v

    put("price", _usd(align["current_price"]))
    put("max_price", _usd(align["maximum_acceptable_price"]))
    put("dist_max_pct", _pct(align.get("distance_to_max_pct"), 1, True))
    put("att_low", _usd(align["attractive_range"]["low"]))
    put("att_high", _usd(align["attractive_range"]["high"]))
    put("fair_low", _usd(align["fair_value_range"]["low"]))
    put("fair_high", _usd(align["fair_value_range"]["high"]))
    put("weighted_val", _usd(fc.get("weighted_value")))
    put("weighted_ret", _pct(fc.get("weighted_return"), 1))

    put("sma20", _usd(tr.get("sma20")))
    put("sma50", _usd(tr.get("sma50")))
    put("sma200", _usd(tr.get("sma200")))
    put("rsi14", _num(mo.get("rsi14"), 1))
    put("adx14", _num(mo.get("adx14"), 1))
    put("atr14", _usd(vo.get("atr14")))
    put("atr14_pct", _pct(vo.get("atr14_pct"), 1))
    put("dd_52w", _pct(dd.get("drawdown_from_52w_high"), 1, True))
    put("beta", _num(ms.get("beta_2y_weekly"), 2))
    put("rs_63d", _pct(rs.get("excess_return_63d"), 1, True))
    put("rs_252d", _pct(rs.get("excess_return_252d"), 1, True))
    put("vix", _num(mc.get("vix"), 1))

    put("tech_inv", _usd(inv.get("level")))
    if inv.get("risk_stop_candidates"):
        put("risk_stop_atr", _usd(inv["risk_stop_candidates"][0]["level"]))

    for i, z in enumerate(profile.get("nearest_support_zones") or [], start=1):
        put(f"sup{i}_low", _usd(z["lower_bound"]))
        put(f"sup{i}_high", _usd(z["upper_bound"]))
    for i, z in enumerate(profile.get("nearest_resistance_zones") or [], start=1):
        put(f"res{i}_low", _usd(z["lower_bound"]))
        put(f"res{i}_high", _usd(z["upper_bound"]))
    for i, t in enumerate(plan.get("tranches") or [], start=1):
        put(f"tranche{i}_pct", _pct(t.get("allocation_pct_of_target"), 1))
    if plan["pyramiding_plan"].get("candidate_resistance") is not None:
        put("pyramid_lvl", _usd(plan["pyramiding_plan"]["candidate_resistance"]))
    return out


def stray_numbers(text: str) -> List[str]:
    t = MARKER.sub(" ", text)
    for rx in ALLOWED:
        t = re.sub(rx, " ", t, flags=re.IGNORECASE)
    return [m.group(0) for m in re.finditer(r"[^\s]*\d[^\s]*", t)]


def _check_text(part: str, text: Any, vals: Dict[str, str], forbidden: List[str]) -> List[str]:
    if not isinstance(text, str) or not text.strip():
        return [f"{part}: falta el texto"]
    errs: List[str] = []
    for m in MARKER.finditer(text):
        if m.group(1) not in vals:
            errs.append(f"{part}: el marcador {{{m.group(1)}}} no existe")
    bad = [x for x in re.findall(r"\{[^{}]*\}", text) if not MARKER.fullmatch(x)]
    if bad:
        errs.append(f"{part}: marcadores mal escritos: {', '.join(bad[:5])}")
    stray = stray_numbers(text)
    if stray:
        errs.append(f"{part}: cifras escritas a mano fuera de un marcador: {', '.join(stray[:6])}")
    low = text.lower()
    for w in forbidden:
        if re.search(rf"\b{re.escape(w.lower())}\b", low):
            errs.append(f"{part}: no se permite la expresión «{w}»")
    return errs


def validate_explanation(answer: Dict[str, Any], vals: Dict[str, str],
                         cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    from src import i18n

    forbidden = i18n.pick_list((cfg or load())["explain"], "forbidden_words")
    if not isinstance(answer, dict):
        return ["la respuesta debe ser un objeto JSON"]
    errs: List[str] = []
    errs += _check_text("executive_summary", answer.get("executive_summary"), vals, forbidden)
    errs += _check_text("main_risk_to_watch", answer.get("main_risk_to_watch"), vals, forbidden)
    guide = answer.get("execution_guidance")
    if not isinstance(guide, list) or not (2 <= len(guide) <= 4):
        errs.append("execution_guidance: debe ser una lista de 2 a 4 pasos")
    else:
        for i, step in enumerate(guide, start=1):
            errs += _check_text(f"execution_guidance[{i}]", step, vals, forbidden)
    return errs


def fill_text(text: str, vals: Dict[str, str]) -> str:
    return MARKER.sub(lambda m: vals.get(m.group(1), f"[{m.group(1)}?]"), text)


def fill_explanation(answer: Dict[str, Any], vals: Dict[str, str]) -> Dict[str, Any]:
    return {
        "executive_summary": fill_text(answer["executive_summary"], vals),
        "execution_guidance": [fill_text(s, vals) for s in answer["execution_guidance"]],
        "main_risk_to_watch": fill_text(answer["main_risk_to_watch"], vals),
    }


def run_explain(conn: sqlite3.Connection, profile: Dict[str, Any], plan: Dict[str, Any],
                cfg: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Optional[Dict[str, Any]], List[str]]:
    c = cfg or load()
    vals = markers(profile, plan)
    summary_lines = [
        f"- Estado del plan: {plan['plan_status']} ({plan['preferred_strategy']}), fiabilidad técnica {plan['technical_reliability']}.",
        f"- Alineación de valoración: {plan['price_valuation_alignment']['status']}.",
        f"- Tesis DEEP: {plan['fundamental_context']['thesis_state']} (alerta {plan['fundamental_context']['alert_level']}).",
        f"- Permisos: promediar={'sí' if plan['allow_average_down'] else 'no'}, piramidar={'sí' if plan['allow_pyramiding'] else 'no'}.",
        f"- Clima macro: VIX {plan['macro_context']['vix_state']}, crédito {plan['macro_context']['credit_state']}, aviso Macro nivel {plan['macro_context']['alert_level']} de 3.",
        f"- Régimen técnico: {profile['regime']['value']}, extensión: {profile['extension']['extension_status']}, fuerza relativa: {profile['relative_strength'].get('summary')}.",
        f"- Tramos propuestos: " + "; ".join(f"{t['id']} ({t['type']}, {t['status']})" for t in plan["tranches"]),
        f"- Avisos: " + (" | ".join(plan["material_warnings"]) if plan["material_warnings"] else "ninguno"),
    ]
    user = prompt("explain.md").format(
        ticker=plan["ticker"],
        company_name=plan["company_name"],
        cutoff=plan["analysis_date"],
        summary_block="\n".join(summary_lines),
        markers_block="\n".join(f"- {{{k}}} = {v}" for k, v in vals.items()),
    )
    system = prompt("explain_system.md")
    stage = f"technical:{plan['ticker']}:{plan['analysis_date']}"

    key, answer = deep_llm.ask(conn, stage, system, user)
    if answer is None:
        return key, None, []
    errs = validate_explanation(answer, vals, c)
    for attempt in range(int(c["explain"]["max_validation_retries"])):
        if not errs:
            break
        retry_user = (
            user
            + "\n\nTu respuesta anterior no pasó la validación. Corrige estos errores:\n- "
            + "\n- ".join(errs)
            + "\n\nRESPUESTA ANTERIOR:\n"
            + json.dumps(answer, ensure_ascii=False)
        )
        key, again = deep_llm.ask(conn, f"{stage}:retry{attempt + 1}", system, retry_user)
        if again is None:
            return key, None, []
        answer, errs = again, validate_explanation(again, vals, c)
    if errs:
        return key, None, errs
    return key, fill_explanation(answer, vals), []
