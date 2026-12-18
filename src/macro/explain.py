"""Optional LLM commentary layer for `federales macro --explain`.

Uses the same SQLite cache (`llm_call`) and skill queue (`data/deep/queue/`) as DEEP (`src/deep/llm.py`).
Strict grounding:
  - Every figure or threshold MUST use a Python `{M:...}` marker (zero stray hand-written numbers).
  - Every event/risk MUST cite an existing Finnhub headline `N<k>` from the current request.
  - Forbidden financial-advice words are rejected.
  - Never alters deterministic regimes, alerts, or soft allocation weights.
"""
import hashlib
import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.deep import llm as deep_llm
from src.macro.config import load, prompt

MARKER = re.compile(r"\{(M:[a-z0-9_]+)\}")
MONTHS_ES = "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre"
ALLOWED = [
    r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b",                                  # ISO dates
    rf"\b\d{{1,2}} de (?:{MONTHS_ES})(?: de (?:19|20)\d{{2}})?",           # 28 de noviembre (de 2026)
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s+(?:19|20)\d{2})?\b",
    r"\b(?:19|20)\d{2}\b",                                               # years
    r"\b[TQ][1-4]\b",                                                    # quarters
    r"\bS&P\s*500\b",                                                    # index name
    r"\bSMA\s*200\b", r"\bmedia(?: móvil)? de 200(?:\s+sesiones)?\b",    # 200-day SMA
    r"\b200-(?:day|session)\s+(?:moving\s+average|SMA)\b",
    r"\bVIX3M\b",                                                        # 3m VIX
    r"\bTop-15\b",                                                       # Top-15 selection
    r"\b(?:10|2)[-\s]*(?:años|A|years?|yr|Y)\b",                         # bond tenors
    r"\b(?:1|3|6|12)[-\s]*(?:mes(?:es)?|months?|mo)\b",                  # horizon labels
    r"\b(?:30[-\s]*(?:días|days?)|52[-\s]*(?:semanas|weeks?)|1m|3m|6m|30d|52s|52w)\b",
    r"\bN\d+\b",                                                         # headline citation tag
]


def _fmt_pct(v: Optional[float], dec: int = 2, signed: bool = False) -> Optional[str]:
    from src import i18n

    if v is None:
        return None
    fmt = f"{v:+.{dec}f}" if signed else f"{v:.{dec}f}"
    return (fmt + "%") if i18n.active_lang() == "en" else (fmt.replace(".", ",") + " %")


def _fmt_num(v: Optional[float], dec: int = 2, signed: bool = False) -> Optional[str]:
    from src import i18n

    if v is None:
        return None
    fmt = f"{v:+.{dec}f}" if signed else f"{v:.{dec}f}"
    return fmt if i18n.active_lang() == "en" else fmt.replace(".", ",")


def _fmt_pts(v: Optional[float], dec: int = 2, signed: bool = False) -> Optional[str]:
    from src import i18n

    if v is None:
        return None
    fmt = f"{v:+.{dec}f}" if signed else f"{v:.{dec}f}"
    return (fmt + " pts") if i18n.active_lang() == "en" else (fmt.replace(".", ",") + " puntos")


def _fmt_pctl(v: Optional[float]) -> Optional[str]:
    from src import i18n

    if v is None:
        return None
    return f"{i18n.choose('percentil', 'percentile')} {int(round(v * 100))}"


def _fmt_usd(v: Optional[float], dec: int = 2, signed: bool = False) -> Optional[str]:
    from src import i18n

    if v is None:
        return None
    if i18n.active_lang() == "en":
        sign = ("+" if v >= 0 else "-") if signed else ("-" if v < 0 else "")
        return f"{sign}${abs(v):.{dec}f}"
    return _fmt_num(v, dec, signed) + " $"


def markers(snap: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Builds `{marker: formatted Spanish value}` from a deterministic macro snapshot and config."""
    c = cfg or load()
    r, cr, cv, t = snap["rates"], snap["credit"], snap["curve"], snap["tactical"]
    alloc = snap["allocation"]
    th = c["thresholds"]
    out: Dict[str, str] = {}

    def put(k: str, v: Optional[str]) -> None:
        if v is not None:
            out[f"M:{k}"] = v

    # Rates
    us2y = r.get("us2y") or {}
    put("us2y", _fmt_pct(us2y.get("value")))
    put("us2y_chg_3m", _fmt_pts(us2y.get("change_3m"), 2, True))
    put("us2y_pctl", _fmt_pctl(us2y.get("percentile_hist")))
    put("us10y", _fmt_pct(r["us10y"].get("value")))
    put("us10y_chg_3m", _fmt_pts(r["us10y"].get("change_3m"), 2, True))
    put("us10y_pctl", _fmt_pctl(r["us10y"].get("percentile_hist")))
    put("us10y_real", _fmt_pct(r["us10y_real"].get("value")))
    put("us10y_real_chg_3m", _fmt_pts(r["us10y_real"].get("change_3m"), 2, True))
    put("us10y_real_pctl", _fmt_pctl(r["us10y_real"].get("percentile_hist")))
    put("hurdle_rate", _fmt_pct(r.get("hurdle_rate_pct"), 0))
    put("spread_vs_hurdle", _fmt_pts(r.get("spread_vs_hurdle_pts"), 2))

    # Credit
    put("hy_oas", _fmt_pct(cr["hy_oas"].get("value")))
    put("hy_chg_1m", _fmt_pts(cr["hy_oas"].get("change_1m"), 2, True))
    put("hy_chg_3m", _fmt_pts(cr["hy_oas"].get("change_3m"), 2, True))
    put("hy_pctl", _fmt_pctl(cr["hy_oas"].get("percentile_hist")))
    put("bbb_oas", _fmt_pct(cr["bbb_oas"].get("value")))
    put("bbb_chg_3m", _fmt_pts(cr["bbb_oas"].get("change_3m"), 2, True))
    put("bbb_pctl", _fmt_pctl(cr["bbb_oas"].get("percentile_hist")))
    ccc = cr.get("ccc_oas") or {}
    put("ccc_oas", _fmt_pct(ccc.get("value")))
    put("ccc_chg_3m", _fmt_pts(ccc.get("change_3m"), 2, True))
    nfci = cr.get("nfci") or {}
    put("nfci", _fmt_num(nfci.get("value"), 2, True))
    put("nfci_chg_3m", _fmt_num(nfci.get("change_3m"), 2, True))

    # Curve
    put("curve", _fmt_pct(cv["curve_10y_2y"].get("value"), 2, True))
    put("curve_chg_3m", _fmt_pts(cv["curve_10y_2y"].get("change_3m"), 2, True))
    put("curve_pctl", _fmt_pctl(cv["curve_10y_2y"].get("percentile_hist")))

    # Tactical (VIX + SPY)
    put("vix", _fmt_num(t["vix"].get("value"), 2))
    put("vix_chg_3m", _fmt_num(t["vix"].get("change_3m"), 2, True))
    put("vix_pctl", _fmt_pctl(t["vix"].get("percentile_hist")))
    put("vix3m", _fmt_num(t["vix3m"].get("value"), 2))
    put("vix_ratio", (_fmt_num(t.get("vix_to_vix3m"), 2) + "×") if t.get("vix_to_vix3m") is not None else None)
    put("spy", _fmt_usd(t["spy"].get("value")))
    put("spy_sma200", _fmt_usd(t.get("spy_sma200")))
    put("spy_chg_3m", _fmt_usd(t["spy"].get("change_3m"), 2, True))
    if t.get("spy_drawdown_52w") is not None:
        put("spy_dd_52w", _fmt_pct(t["spy_drawdown_52w"] * 100.0, 1, True))
    qqq = t.get("qqq") or {}
    put("qqq", _fmt_usd(qqq.get("value")))
    put("qqq_sma200", _fmt_usd(t.get("qqq_sma200")))
    if t.get("qqq_drawdown_52w") is not None:
        put("qqq_dd_52w", _fmt_pct(t["qqq_drawdown_52w"] * 100.0, 1, True))
    iwm = t.get("iwm") or {}
    put("iwm", _fmt_usd(iwm.get("value")))
    put("iwm_sma200", _fmt_usd(t.get("iwm_sma200")))
    if t.get("iwm_drawdown_52w") is not None:
        put("iwm_dd_52w", _fmt_pct(t["iwm_drawdown_52w"] * 100.0, 1, True))
    if t.get("iwm_to_spy_3m") is not None:
        put("iwm_to_spy_3m", _fmt_pct(t["iwm_to_spy_3m"] * 100.0, 1, True))

    # Suggested & base allocation weights
    sw = alloc.get("suggested_weights") or {}
    bw = alloc.get("base_weights") or {}
    from src.strategy_registry import all_strategies

    short_map = {s.strategy_id: s.short for s in all_strategies(include_inactive=True)}
    for sid, short in short_map.items():
        if sid in sw:
            put(f"w_{short}", _fmt_pct(sw[sid] * 100.0, 0))
        if sid in bw:
            put(f"base_w_{short}", _fmt_pct(bw[sid] * 100.0, 0))

    # Internal strategies
    for sid, info in (snap.get("internal_strategies") or {}).items():
        short = short_map.get(sid, sid.lower())
        if info.get("survivors") is not None:
            put(f"int_{short}_surv", str(info["survivors"]))
        if info.get("selected_valuation_median") is not None:
            put(f"int_{short}_val", _fmt_num(info["selected_valuation_median"], 1))
        if info.get("deep_weighted_return_median") is not None:
            put(f"int_{short}_deep_ret", _fmt_pct(info["deep_weighted_return_median"] * 100.0, 1))

    # Config thresholds (so scenario_triggers never hand-write thresholds)
    put("th_real_high", _fmt_pct(th["rates"]["real_high"], 1))
    put("th_real_low", _fmt_pct(th["rates"]["real_low"], 1))
    put("th_nom_high", _fmt_pct(th["rates"]["nominal_high"], 1))
    put("th_nom_low", _fmt_pct(th["rates"]["nominal_low"], 1))
    put("th_hy_relaxed", _fmt_pct(th["credit"]["hy_relaxed"], 2))
    put("th_hy_tense", _fmt_pct(th["credit"]["hy_tense"], 2))
    put("th_hy_stress", _fmt_pct(th["credit"]["hy_stress"], 2))
    put("th_hy_jump_1m", _fmt_pts(th["credit"]["hy_jump_1m_alert"], 1))
    put("th_hy_jump_3m", _fmt_pts(th["credit"]["hy_jump_3m_alert"], 1))
    put("th_vix_complacency", _fmt_num(th["vix"]["complacency_below"], 0))
    put("th_vix_caution", _fmt_num(th["vix"]["caution_from"], 0))
    put("th_vix_panic", _fmt_num(th["vix"]["panic_from"], 0))
    put("th_vix_backw", _fmt_num(th["vix"]["backwardation_ratio"], 2) + "×")
    put("th_spy_pullback", _fmt_pct(th["spy"]["pullback_drawdown"] * 100.0, 0, True))
    put("th_spy_bear", _fmt_pct(th["spy"]["bear_drawdown"] * 100.0, 0, True))

    return out


def stray_numbers(text: str) -> List[str]:
    """Numbers written outside `{M:...}` markers (dates, years, quarters and standard labels excepted)."""
    t = MARKER.sub(" ", text)
    for rx in ALLOWED:
        t = re.sub(rx, " ", t, flags=re.IGNORECASE)
    return [m.group(0) for m in re.finditer(r"[^\s]*\d[^\s]*", t)]


def _check_text(part: str, text: Any, vals: Dict[str, str], forbidden: List[str]) -> List[str]:
    if not isinstance(text, str) or not text.strip():
        return [f"{part}: falta el texto"]
    errs: List[str] = []
    for m in MARKER.finditer(text):
        k = m.group(1)
        if k not in vals:
            errs.append(f"{part}: el marcador {{{k}}} no existe")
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


def validate_explanation(answer: Dict[str, Any], vals: Dict[str, str], valid_news_ids: set,
                         cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """Validates schema, markers, zero stray numbers, headline citations and forbidden words."""
    from src import i18n

    ecfg = (cfg or load())["explain"]
    forbidden = i18n.pick_list(ecfg, "forbidden_words")
    errors: List[str] = []

    if not isinstance(answer, dict):
        return ["la respuesta debe ser un objeto JSON"]

    errors += _check_text("plain_reading", answer.get("plain_reading"), vals, forbidden)

    events = answer.get("events_and_risks")
    if not isinstance(events, list):
        errors.append("events_and_risks: debe ser una lista")
    else:
        if len(events) > ecfg["max_events"]:
            errors.append(f"events_and_risks: máximo {ecfg['max_events']} bloques")
        if not valid_news_ids and events:
            errors.append("events_and_risks: no hay titulares descargados; debe ir como lista vacía []")
        for i, item in enumerate(events, start=1):
            if not isinstance(item, dict):
                errors.append(f"events_and_risks[{i}]: debe ser un objeto")
                continue
            errors += _check_text(f"events_and_risks[{i}].event", item.get("event"), vals, forbidden)
            errors += _check_text(f"events_and_risks[{i}].why_it_matters", item.get("why_it_matters"), vals, forbidden)
            ev = item.get("evidence")
            if not isinstance(ev, list) or not ev:
                errors.append(f"events_and_risks[{i}].evidence: cita al menos un titular N<k>")
            else:
                bad_ids = [x for x in ev if not isinstance(x, str) or x not in valid_news_ids]
                if bad_ids:
                    errors.append(f"events_and_risks[{i}].evidence: titulares inexistentes: {', '.join(map(str, bad_ids))}")

    triggers = answer.get("scenario_triggers")
    if not isinstance(triggers, list):
        errors.append("scenario_triggers: debe ser una lista")
    else:
        if not (ecfg["min_triggers"] <= len(triggers) <= ecfg["max_triggers"]):
            errors.append(
                f"scenario_triggers: debe tener entre {ecfg['min_triggers']} y {ecfg['max_triggers']} condiciones"
            )
        for i, tr in enumerate(triggers, start=1):
            errors += _check_text(f"scenario_triggers[{i}]", tr, vals, forbidden)

    return errors


def fill_text(text: str, vals: Dict[str, str]) -> str:
    return MARKER.sub(lambda m: vals.get(m.group(1), f"[{m.group(1)}?]"), text)


def fill_explanation(answer: Dict[str, Any], vals: Dict[str, str],
                     headlines: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Replaces `{M:...}` markers with Python's formatted values and attaches headline metadata."""
    by_id = {h["id"]: h for h in headlines}
    events_out = []
    for item in answer.get("events_and_risks") or []:
        ev_ids = list(dict.fromkeys(item.get("evidence") or []))
        sources = [
            {
                "id": nid,
                "date": by_id[nid]["date"],
                "source": by_id[nid]["source"],
                "headline": by_id[nid]["headline"],
            }
            for nid in ev_ids
            if nid in by_id
        ]
        events_out.append({
            "event": fill_text(item["event"], vals),
            "why_it_matters": fill_text(item["why_it_matters"], vals),
            "evidence": ev_ids,
            "sources": sources,
        })
    return {
        "plain_reading": fill_text(answer["plain_reading"], vals),
        "events_and_risks": events_out,
        "scenario_triggers": [fill_text(t, vals) for t in (answer.get("scenario_triggers") or [])],
    }


def build_user_prompt(snap: Dict[str, Any], vals: Dict[str, str], headlines: List[Dict[str, Any]],
                      cfg: Optional[Dict[str, Any]] = None) -> str:
    c = cfg or load()
    r, cr, cv, t = snap["rates"], snap["credit"], snap["curve"], snap["tactical"]
    alloc = snap["allocation"]
    summary_lines = [
        f"- Tipos de interés: nivel **{r['level']}**, tendencia 3m **{r['trend_3m']}**. {r['implication']}",
        f"- Crédito High Yield: estado **{cr['state']}**, salto rápido 1m: {'sí' if cr['sharp_widening_1m'] else 'no'}, "
        f"salto rápido 3m: {'sí' if cr['sharp_widening_3m'] else 'no'}. {cr['implication']}",
        f"- Curva 10A − 2A: estado **{cv['state']}**. {cv['note']}",
        f"- VIX: estado **{t['vix_state']}**, backwardation: {'sí' if t['vix_backwardation'] else 'no'}.",
        f"- S&P 500 (SPY): estado **{t['spy_state']}**, sobre SMA200: {t['spy_above_sma200']}.",
        f"- Aviso Macro: nivel {t['alert_level']} de 3{' (' + t['alert_label'] + ')' if t['alert_label'] else ''}. {t['note']}",
        "- Orientación dinero nuevo (Python): " + " · ".join(alloc["reasons"]),
    ]
    markers_lines = [f"- {{{k}}} = {v}" for k, v in vals.items()]
    if headlines:
        hl_lines = [
            f"{h['id']} [{h['date']} · {h['source']}] {h['headline']}"
            + (f" — {h['summary']}" if h.get("summary") else "")
            for h in headlines
        ]
    else:
        hl_lines = ["(sin titulares descargados)"]

    return prompt("explain.md").format(
        cutoff=snap["cutoff"],
        summary_block="\n".join(summary_lines),
        markers_block="\n".join(markers_lines),
        headlines_block="\n".join(hl_lines),
        max_events=c["explain"]["max_events"],
    )


def basis(snap: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> str:
    """Cache key of what the reading is built on (summary, states and every marker value, without headlines):
    two snapshots with the same basis can share one reading."""
    c = cfg or load()
    text = build_user_prompt(snap, markers(snap, c), [], c)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_explain(conn: sqlite3.Connection, snap: Dict[str, Any], headlines: List[Dict[str, Any]],
                cfg: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Optional[Dict[str, Any]], List[str]]:
    """Asks the configured LLM (skill queue or API) for the grounded macro explanation.

    Returns `(key, filled_commentary, errors)`. When `filled_commentary` is None and `errors` is empty,
    a skill request is waiting in `data/deep/queue/<key>.request.json`.
    """
    c = cfg or load()
    vals = markers(snap, c)
    valid_ids = {h["id"] for h in headlines}
    system = prompt("explain_system.md")
    user = build_user_prompt(snap, vals, headlines, c)
    stage = f"macro:{snap['cutoff']}"

    key, answer = deep_llm.ask(conn, stage, system, user)
    if answer is None:
        return key, None, []

    errors = validate_explanation(answer, vals, valid_ids, c)
    for attempt in range(int(c["explain"]["max_validation_retries"])):
        if not errors:
            break
        retry_user = (
            user
            + "\n\nTu respuesta anterior no pasó la validación. Corrige todos estos errores y devuelve el JSON completo:\n- "
            + "\n- ".join(errors)
            + "\n\nRESPUESTA ANTERIOR:\n"
            + json.dumps(answer, ensure_ascii=False)
        )
        key, again = deep_llm.ask(conn, f"{stage}:retry{attempt + 1}", system, retry_user)
        if again is None:
            return key, None, []
        answer, errors = again, validate_explanation(again, vals, valid_ids, c)

    if errors:
        return key, None, errors
    return key, fill_explanation(answer, vals, headlines), []
