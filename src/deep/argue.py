"""Thesis, antithesis and smell test (separate LLM passes), each checked by the validator.

Both receive the same evidence: the numbers Python computed (starting point, reverse DCF and signals)
and the verified facts read from documents filed on or before the cutoff. When an answer fails the
validator, it is asked again with the list of errors (llm.max_validation_retries times); if it still
fails it is stored as invalid and the analysis stops there (run.py), so nothing invalid is published.
"""
import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.db import upsert
from src.deep import fmt as F, llm, read, validate
from src.deep.config import load, prompt
from src.deep.fmt import signal_value as fmt, unit


_DEDUP_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "was", "were", "are", "have", "has", "had",
    "its", "our", "los", "las", "del", "con", "por", "para", "una", "que", "como", "sus", "sobre",
    "entre", "pero", "más", "mas", "hasta", "frente",
})


def _norm_text(s: Optional[str]) -> str:
    return re.sub(r"\W+", " ", (s or "").lower()).strip()


def _word_tokens(s: Optional[str]) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9áéíóúñ]{3,}", (s or "").lower()) if w not in _DEDUP_STOPWORDS}


def _num_tokens(s: Optional[str]) -> set[str]:
    return {x.replace(",", ".") for x in re.findall(r"\d+(?:[.,]\d+)?", s or "")}


def _dedup_evidence_rows(
    items: List[Any],
    key_field: str,
    text_field: str,
    latest_10k: str = "",
    drop_superseded_guide: bool = False,
) -> List[Any]:
    """Drop cross-document duplicate facts/data while keeping the newest authoritative filing.

    - Superseded `8-K GUIDE` prose facts filed on or before the latest `10-K` (except `topic == 'guia'`)
      are omitted from the prompt (all `datum` rows from `8-K GUIDE` remain intact).
    - Exact/substring quotes across 10-K/10-Q/8-K collapse to the newest filing.
    - Near-duplicate statements in the same topic/kind collapse ONLY when their numeric sets are compatible
      (so distinct quarters or distinct product lines are never merged).
    """
    kept: List[Any] = []
    meta: List[Tuple[str, set[str], set[str], set[str], Any]] = []
    for r in items:
        from src.contracts import normalize_fact_topic
        if (
            drop_superseded_guide
            and r["form"] == "8-K"
            and r["section"] == "GUIDE"
            and latest_10k
            and r["filed_at"] <= latest_10k
            and normalize_fact_topic(r["topic"]) != "guidance"
        ):
            continue
        nq = _norm_text(r["quote"])
        ws = _word_tokens(r[text_field])
        wq = _word_tokens(r["quote"])
        nu = _num_tokens(r[text_field]) | _num_tokens(r["quote"])
        k = r[key_field]
        is_dup = False
        for knq, kws, kwq, knu, kk in meta:
            if k != kk or nu != knu:
                continue
            if nq and knq and (nq == knq or (len(nq) >= 40 and nq in knq) or (len(knq) >= 40 and knq in nq)):
                is_dup = True
                break
            sim_s = len(ws & kws) / max(len(ws | kws), 1)
            sim_q = len(wq & kwq) / max(len(wq | kwq), 1)
            if sim_s >= 0.55 or sim_q >= 0.60:
                is_dup = True
                break
        if not is_dup:
            kept.append(r)
            meta.append((nq, ws, wq, nu, k))
    return kept


def evidence(conn: sqlite3.Connection, analysis_id: int, cik: str, cutoff: str, doc_ids: List[str],
             headlines: Optional[List[Dict[str, Any]]] = None,
             profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """{facts, data, signals, news: texts for the prompt; pack: what the validator accepts} of one analysis."""
    version = read.reading_version(profile)
    marks = ",".join("?" * len(doc_ids)) or "''"
    rows = conn.execute(
        f"SELECT f.id, f.topic, f.type, f.statement, f.quote, d.id document_id, d.form, d.section, d.filed_at FROM fact f "
        f"JOIN document d ON d.id=f.document_id WHERE f.verified=1 AND f.questionnaire_version=? "
        f"AND d.cik=? AND d.filed_at<=? AND d.id IN ({marks}) "
        f"ORDER BY d.filed_at DESC, (d.form='10-Q') DESC, (d.form='10-K') DESC, f.id",
        (version, cik, cutoff, *doc_ids)).fetchall()
    data = conn.execute(
        f"SELECT x.id, x.kind, x.fields, x.quote, d.id document_id, d.form, d.section, d.filed_at FROM datum x "
        f"JOIN document d ON d.id=x.document_id WHERE x.verified=1 AND x.questionnaire_version=? "
        f"AND d.cik=? AND d.filed_at<=? AND d.id IN ({marks}) "
        f"ORDER BY x.kind, d.filed_at DESC, (d.form='10-Q') DESC, (d.form='10-K') DESC, x.id",
        (version, cik, cutoff, *doc_ids)).fetchall()
    # Keep all verified rows in `pack` so the validator accepts every verified ID,
    # while deduplicating and compacting the prompt text sent to the LLM.
    facts = {f"F{r['id']}": (r["statement"], r["quote"]) for r in rows}
    facts.update({f"D{r['id']}": (r["fields"], r["quote"]) for r in data})

    tenk_dates = [r["filed_at"] for r in rows if r["form"] == "10-K"]
    latest_10k = max(tenk_dates) if tenk_dates else ""
    kept_rows = _dedup_evidence_rows(rows, "topic", "statement", latest_10k=latest_10k, drop_superseded_guide=True)
    kept_data = _dedup_evidence_rows(data, "kind", "fields", latest_10k=latest_10k, drop_superseded_guide=False)

    lines = []
    for r in kept_rows:
        # Include verbatim English quote only when it carries numbers not already in the Spanish statement.
        extra_nums = _num_tokens(r["quote"]) - _num_tokens(r["statement"])
        q_part = f" | «{r['quote']}»" if extra_nums else ""
        lines.append(
            f"F{r['id']} [{r['form']} {r['section']} {r['filed_at']} · {r['topic']} · {r['type']}] "
            f"{r['statement']}{q_part}"
        )
    dlines = []
    for r in kept_data:
        extra_nums = _num_tokens(r["quote"]) - _num_tokens(r["fields"])
        q_part = f" | «{r['quote']}»" if extra_nums else ""
        dlines.append(f"D{r['id']} [{r['form']} {r['section']} {r['filed_at']} · {r['kind']}] {r['fields']}{q_part}")
    sig_rows = conn.execute("SELECT s.* FROM signal s JOIN analysis a ON a.id=s.analysis_id "
                            "WHERE s.analysis_id=? AND a.cik=? AND a.cutoff<=? AND (s.as_of IS NULL OR s.as_of<=?) "
                            "ORDER BY s.name", (analysis_id, cik, cutoff, cutoff)).fetchall()
    signals = {f"S:{s['name']}": s["value"] for s in sig_rows}
    slines = [f"S:{s['name']} = {fmt(s['name'], s['value'])}" + (f" [{s['color'].upper()}]" if s["color"] else "")
              + f" — {s['detail']}" + (f" (dato a {s['as_of']})" if s["as_of"] else "") for s in sig_rows]
    details = {f"S:{s['name']}": s["detail"] or "" for s in sig_rows}
    news = [h for h in headlines or [] if h.get("date") and h["date"] <= cutoff]
    nlines = [f"{h['id']} [{h['date']} · {h['source']}] {h['headline']}" for h in news]
    coverage = {"facts": [r["id"] for r in rows], "data": [r["id"] for r in data],
                "documents": sorted({r["document_id"] for r in rows + data})}
    return {"coverage": coverage, "facts": "\n".join(lines), "data": "\n".join(dlines) or "(ninguno)", "signals": "\n".join(slines),
            "news": "\n".join(nlines) or "(sin titulares)",
            "pack": validate.Pack(facts, signals, details=details, news={h["id"] for h in news})}


def ask_valid(conn, stage: str, user: str, check, system_prompt: str = "argue_system.md", *, optional=False
              ) -> Tuple[Optional[str], Optional[Dict[str, Any]], List[str]]:
    system = prompt(system_prompt)
    key, answer = llm.ask(conn, stage, system, user)
    if answer is None:
        return key, None, []
    def checked(item):
        try:
            return check(item)
        except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError) as exc:
            return [f"Estructura de respuesta inválida ({type(exc).__name__})"]

    errors = checked(answer)
    for attempt in range(load()["llm"]["max_validation_retries"]):
        if not errors:
            break
        retry = (user + "\n\nTu respuesta anterior no pasó la validación. Corrige estos errores y responde de nuevo "
                 "con el JSON completo:\n- " + "\n- ".join(errors) + "\n\nRESPUESTA ANTERIOR:\n" + json.dumps(answer, ensure_ascii=False))
        key, again = llm.ask(conn, f"{stage}:retry{attempt + 1}", system, retry)
        if again is None:
            return key, None, []
        answer, errors = again, checked(again)
    if errors and not optional:
        # A manual relaunch must be able to request a fresh answer after the final rejection.
        conn.execute("DELETE FROM llm_call WHERE key=?", (key,))
        conn.commit()
    return key, answer, errors


def _store(conn, analysis_id, kind, key, content, errors) -> None:
    upsert(conn, "argument", {"analysis_id": analysis_id, "kind": kind, "llm_key": key, "content": content,
                              "valid": int(not errors), "errors": errors}, ["analysis_id", "kind"])
    conn.commit()


def _groups() -> str:
    return "; ".join(f"como mucho {g['max']} de {name} ({', '.join(g['metrics'])})"
                     for name, g in load()["invalidation"]["groups"].items())


def _scenario_prompt_parts(profile: Dict[str, Any]) -> Tuple[str, str, str]:
    """(scenarios_schema, scenarios_rule, year1_order_note) from profile.scenarios."""
    cfg = load()["valuation"]
    sc_cfg = profile.get("scenarios") or {}
    mode = sc_cfg.get("mode", "half_life")
    tg_b = sc_cfg.get("terminal_growth_bounds")
    tg_field = ', "terminal_growth": 0.015' if tg_b else ""
    tg_rule = ""
    if tg_b:
        tg_rule = (f" Además, cada escenario propone un `terminal_growth` numérico anclado en los datos "
                   f"(entre {F.pct(tg_b[0])} y {F.pct(tg_b[1])}, con orden bajista <= normal <= alcista), "
                   f"justificado por el modelo general calibrado y el año 5 de los análogos históricos — sin suponer un 2,5 % automático.")
    ext_rule = sc_cfg.get("extremes_rule")
    if mode == "constant":
        schema = (
            f'   "bear": {{"revenue_growth": 0.0, "fcf_margin": 0.0{tg_field}, "narrative": "...", "evidence": ["..."]}},\n'
            f'   "base": {{"revenue_growth": 0.0, "fcf_margin": 0.0{tg_field}, "narrative": "...", "evidence": ["..."]}},\n'
            f'   "bull": {{"revenue_growth": 0.0, "fcf_margin": 0.0{tg_field}, "narrative": "...", "evidence": ["..."]}}'
        )
        rule = ("**Forma de los escenarios:** cada escenario propone `revenue_growth` (crecimiento anual constante de "
                "ingresos en los años 1–5, como fracción: 0.05 = 5 %) y `fcf_margin` (margen FCF − remuneración en "
                "acciones del año 5, como fracción)." + tg_rule
                + (f" **Extremos:** {ext_rule}" if ext_rule else ""))
        return schema, rule, ""
    hl_lo, hl_hi = cfg["half_life_bounds"]
    rec_field = ', "recovery_growth": null' if sc_cfg.get("recovery") else ""
    schema = (
        f'   "bear": {{"year1_growth": 0.0{rec_field}, "half_life_years": 3.0, "fcf_margin": 0.0{tg_field}, "narrative": "...", "evidence": ["..."]}},\n'
        f'   "base": {{"year1_growth": 0.0{rec_field}, "half_life_years": 4.0, "fcf_margin": 0.0{tg_field}, "narrative": "...", "evidence": ["..."]}},\n'
        f'   "bull": {{"year1_growth": 0.0{rec_field}, "half_life_years": 5.0, "fcf_margin": 0.0{tg_field}, "narrative": "...", "evidence": ["..."]}}'
    )
    target_txt = "el crecimiento terminal anclado en datos (`terminal_growth`)" if tg_b else f"el terminal del {F.pct(cfg['terminal_growth'])}"
    rule = (f"**Forma de los escenarios:** cada escenario propone `year1_growth` (crecimiento de ingresos del año 1 "
            f"sobre los últimos 12 meses, como fracción: 0.05 = 5 %), `half_life_years` (entre {F.num(hl_lo, 1)} y "
            f"{F.num(hl_hi, 0)} años: años que tarda en reducirse a la mitad la brecha hacia {target_txt}) y "
            f"`fcf_margin` (margen FCF − remuneración en acciones del año 5, como fracción). El año 1 se estima a "
            f"partir del ritmo actual, la guía en vigor y la cartera; Python proyectará los años 1–5 con esa curva." + tg_rule
            + (f" **Recuperación:** si el año 1 es atípico (un bache pasajero o un pico que no se repetirá), pon en "
               f"`recovery_growth` el ritmo al que vuelve a crecer el negocio desde el año 2 (entre "
               f"{F.pct(cfg['assumption_bounds']['recovery_growth'][0], 0)} y {F.pct(cfg['assumption_bounds']['recovery_growth'][1], 0)}); "
               f"desde ahí la brecha hacia el terminal se reduce con `half_life_years`. Déjalo en null por defecto si "
               f"el año 1 ya refleja el ritmo normal del negocio; úsalo solo con causa documentada de bache temporal o "
               f"pico irrepetible."
               if sc_cfg.get("recovery") else "")
            + (f" **Extremos:** {ext_rule}" if ext_rule else ""))
    return schema, rule, "; además, `year1_growth` debe ser no decreciente (`bear <= base <= bull`)"


def _field_active(spec: Dict[str, Any], sig_vals: Dict[str, Any]) -> bool:
    """Evaluates optional `when_any_signal` trigger on a strategy's required_thesis_fields entry."""
    conds = spec.get("when_any_signal")
    if not conds:
        return True
    for c in conds:
        v = sig_vals.get(c["signal"])
        if v is None:
            continue
        ok = True
        if "min" in c and v < c["min"]:
            ok = False
        if "max" in c and v > c["max"]:
            ok = False
        if ok:
            return True
    return False


def thesis(conn, ctx: Dict[str, Any], flagged: List[str], available: Dict[str, int]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Asked through the LLM cache: an unchanged prompt is answered from the database (0 tokens) and
    checked again with today's validator."""
    from src.deep.config import default_profile

    cfg = load()
    profile = ctx.get("profile") or default_profile()
    framing = profile.get("framing") or {}
    inv, th, br, ms, coh = cfg["invalidation"], cfg["thesis"], cfg["base_rates"], cfg["milestones"], cfg["coherence"]
    ev = ctx["evidence"]
    has_slowdown = ctx.get("has_slowdown", True)
    verdicts_str = "|".join(th["verdicts"])
    if has_slowdown:
        sc = {"red": "rojo", "amber": "ámbar"}.get(ctx.get("slowdown_color"), "ámbar/rojo")
        slowdown_note = f"Señal de frenazo en {sc}: en verdict.answer indica el diagnóstico del frenazo ({verdicts_str})."
    else:
        slowdown_note = ("No hay señal de frenazo (está en verde o sin dato): no presupongas un frenazo ni inventes una crisis; "
                         "deja verdict.answer en null, puedes dejar reversal_plans en [] si no hay deterioro que revertir, "
                         "y escribe en verdict.headline la tesis en una frase.")
    max_dl = (date.fromisoformat(ctx["cutoff"][:10]) + timedelta(days=int(ms["max_horizon_months"] * 30.5))).isoformat()
    seg_ms = sorted(ctx.get("segment_metrics") or ())
    m_metrics = list(inv["metrics"]) + ["revenue_ttm_yoy"] + seg_ms
    sig_vals = ctx.get("signal_values") or {}
    req_fields = [f for f in (framing.get("required_thesis_fields") or []) if _field_active(f, sig_vals)]
    extra_json = "".join(f" {f['prompt_schema']},\n" for f in req_fields if f.get("prompt_schema"))
    extra_rules = "".join(f"- {f['prompt_rule']}\n" for f in req_fields if f.get("prompt_rule"))
    sc_schema, sc_rule, y1_order = _scenario_prompt_parts(profile)
    hl_lo, hl_hi = cfg["valuation"]["half_life_bounds"]
    user = prompt("thesis.md").format(
        **framing["thesis_prompt"],
        company=ctx["name"], ticker=ctx["ticker"], cutoff=ctx["cutoff"],
        framing_intro=framing.get("intro", ""),
        danger_name=framing.get("danger_name", "peligro principal"),
        slowdown_note=slowdown_note,
        base=ctx["base_text"], reverse=ctx["reverse_text"],
        coherence_context=ctx.get("coherence_context") or "(sin datos adicionales)",
        growth_triangulation=ctx.get("growth_triangulation_text") or "(no activada en esta estrategia)",
        signals=ev["signals"], facts=ev["facts"], data=ev["data"], news=ev["news"], base_rates=ctx["base_rates_text"],
        first_year=br["first_year"], justify_pct=f"{br['justify_percentile']:.0%}", reject_pct=f"{br['reject_percentile']:.0%}",
        guidance_dev_pct=F.pct(coh["guidance_max_deviation"], 0),
        moat_types=" | ".join(th["moat_types"]), moat_strengths="|".join(th["moat_strengths"]),
        verdicts=verdicts_str, extra_fields_json=extra_json, extra_fields_rules=extra_rules,
        scenarios_schema=sc_schema, scenarios_rule=sc_rule, year1_order_note=y1_order,
        hl_min=F.num(hl_lo, 1), hl_max=F.num(hl_hi, 0),
        milestones_min=ms["thesis_count"][0], milestones_max=ms["thesis_count"][1],
        milestones_max_months=ms["max_horizon_months"], max_deadline=max_dl,
        milestone_metrics=", ".join(m_metrics), scenario_metrics=", ".join(ms["scenario_metrics"]),
        signposts_min=th["signposts_per_scenario"][0], signposts_max=th["signposts_per_scenario"][1],
        metrics=", ".join(inv["metrics"]), min_rules=inv["min_rules"], max_rules=inv["thesis_max_rules"], groups=_groups())
    tg_b = (profile.get("scenarios") or {}).get("terminal_growth_bounds")
    tg_bounds = (float(tg_b[0]), float(tg_b[1])) if tg_b else None
    key, answer, errors = ask_valid(
        conn, f"thesis:{ctx['ticker']}", user,
        lambda a: validate.check_thesis(
            a, ev["pack"], flagged, available, ctx["above_price"], ctx["base_rate_check"],
            has_slowdown=has_slowdown, cutoff=ctx["cutoff"], segment_metrics=set(seg_ms),
            start_margin=ctx.get("start_margin"), margins_now=ctx.get("margins_now"),
            coherence_checks=ctx.get("coherence_checks"), pol=ctx.get("policy"),
            required_fields=req_fields, terminal_growth_bounds=tg_bounds,
        ),
    )
    if answer is None:
        return None, []
    _store(conn, ctx["analysis_id"], "thesis", key, answer, errors)
    return answer, errors


def antithesis(conn, ctx: Dict[str, Any], the: Dict[str, Any], available: Dict[str, int]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    from src.deep.config import default_profile

    inv = load()["invalidation"]
    profile = ctx.get("profile") or default_profile()
    framing = profile.get("framing") or {}
    sc_cfg = profile.get("scenarios") or {}
    mode = sc_cfg.get("mode", "half_life")
    tg_b = sc_cfg.get("terminal_growth_bounds")
    tg_bounds = (float(tg_b[0]), float(tg_b[1])) if tg_b else None
    tg_adj = ', "terminal_growth": null' if tg_bounds else ""
    tg_note = " o el `terminal_growth` (fracción)" if tg_bounds else ""
    if mode == "constant":
        adj_schema = f'{{"revenue_growth": null, "fcf_margin": null{tg_adj}, "why": "...", "evidence": ["..."]}}'
        adj_rule = f'Si alguna pasa al escenario bajista, pon en "bear_adjustment" el `revenue_growth`, el `fcf_margin`{tg_note} que debería tener (deja null los que no cambien). Si el bajista no cambia, déjalos en null.'
    else:
        rec_enabled = bool(sc_cfg.get("recovery"))
        rec_adj = ', "recovery_growth": null' if rec_enabled else ""
        rec_note = ", el `recovery_growth`" if rec_enabled else ""
        adj_schema = f'{{"year1_growth": null{rec_adj}, "half_life_years": null, "fcf_margin": null{tg_adj}, "why": "...", "evidence": ["..."]}}'
        adj_rule = f'Si alguna pasa al escenario bajista, pon en "bear_adjustment" el `year1_growth`{rec_note}, la `half_life_years`, el `fcf_margin`{tg_note} que debería tener (deja null los que no cambien). Si el bajista no cambia, déjalos en null.'
    user = prompt("antithesis.md").format(
        company=ctx["name"], ticker=ctx["ticker"], cutoff=ctx["cutoff"], premortem_year=date.fromisoformat(ctx["cutoff"]).year + 3,
        antithesis_role=framing.get("antithesis_role", ""),
        danger_name=framing.get("danger_name", "peligro principal"),
        danger_case_key=framing.get("danger_case_key", "value_trap_case"),
        bear_adj_schema=adj_schema, bear_adj_rule=adj_rule,
        base=ctx["base_text"], reverse=ctx["reverse_text"], signals=ctx["evidence"]["signals"],
        facts=ctx["evidence"]["facts"] + "\n" + ctx["evidence"]["data"],
        thesis=json.dumps(the, ensure_ascii=False, indent=1), metrics=", ".join(inv["metrics"]),
        room=inv["max_rules"] - len(the.get("invalidation") or []), groups=_groups())
    key, answer, errors = ask_valid(conn, f"antithesis:{ctx['ticker']}", user,
                                    lambda a: validate.check_antithesis(a, the, ctx["evidence"]["pack"], available,
                                                                        pol=ctx.get("policy"), terminal_growth_bounds=tg_bounds))
    if answer is None:
        return None, []
    _store(conn, ctx["analysis_id"], "antithesis", key, answer, errors)
    return answer, errors


def smell_test(conn, ctx: Dict[str, Any], sc: Dict[str, Dict[str, Any]],
               res: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """One-shot smell test after Python computes the year-by-year scenarios: the model inspects
    revenues vs run-rate, values vs price, P/E, implied returns and base-rate percentiles, and
    either confirms (`keep: true`) or corrects its assumptions ONCE with citations."""
    from src.deep.config import default_profile

    profile = ctx.get("profile") or default_profile()
    lines = []
    for k, lbl in (("bear", "Bajista"), ("base", "Normal"), ("bull", "Alcista")):
        x = res["scenarios"][k]
        r = x["rows"]
        y1_r, y5_r = F.usd(r[0]["revenue"]), F.usd(r[4]["revenue"])
        pe = f"{F.num(x['pe_today'], 1)} / {F.num(x['pe_justified'], 1)}" if x.get("pe_today") else "sin dato"
        rec_txt = f", vuelve a {F.pct(x['recovery_growth'])}" if x.get("recovery_growth") is not None else ""
        hl_txt = f", vida media {F.num(x['half_life_years'], 1)} años" if x.get("half_life_years") is not None else ""
        lines.append(
            f"- **{lbl}**: año 1 {F.pct(x['year1_growth'])}{rec_txt}{hl_txt} → año 5 {F.pct(x['year5_growth'])} "
            f"(CAGR 5a {F.pct(x['revenue_growth'])}, CAGR años 2–5 {F.pct(x.get('year2_5_cagr'))}); "
            f"ingresos año 1 {y1_r} → año 5 {y5_r}; margen año 5 {F.pct(x['fcf_margin'])}; "
            f"valor {F.price(x['range']['mid'])} (rango {F.price(x['range']['low'], 0)}–{F.price(x['range']['high'], 0)}); "
            f"PER hoy/valor {pe}; rentabilidad implícita {F.pct(x.get('implied_return')) or 'sin dato'}."
        )
        yr_line = "  Año a año: " + " · ".join(
            f"A{row['year']} {F.usd(row['revenue'])} ({F.pct(row['growth'])}, mgn {F.pct(row['margin'])})"
            for row in r[:5]
        )
        lines.append(yr_line)
    mos = res.get("margin_of_safety") or {}
    summary_line = (
        f"Rentabilidad implícita ponderada: {F.pct(res.get('weighted_return')) or 'sin dato'}; "
        f"valor ponderado: {F.price((res.get('comparison') or {}).get('weighted_value'))}; "
        f"margen de seguridad vs valor sin crecimiento: {F.pct(mos.get('no_growth')) or 'sin dato'}; "
        f"vs bajista: {F.pct(mos.get('bear')) or 'sin dato'}."
    )
    sc_cfg = profile.get("scenarios") or {}
    rec_enabled = bool(sc_cfg.get("recovery"))
    rec_field = ' "recovery_growth": null,' if rec_enabled else ""
    rec_note = "; usa `recovery_growth` solo para corregir el ritmo de vuelta desde el año 2 tras un año 1 atípico" if rec_enabled else ""
    user = prompt("smell_test.md").format(
        company=ctx["name"], ticker=ctx["ticker"], cutoff=ctx["cutoff"],
        base=ctx["base_text"], coherence_context=ctx.get("coherence_context") or "(sin datos adicionales)",
        computed_table="\n".join(lines), computed_summary=summary_line,
        signals=ctx["evidence"]["signals"], facts=ctx["evidence"]["facts"], data=ctx["evidence"]["data"],
        rec_field=rec_field, rec_note=rec_note,
    )
    tg_b = (profile.get("scenarios") or {}).get("terminal_growth_bounds")
    tg_bounds = (float(tg_b[0]), float(tg_b[1])) if tg_b else None
    key, answer, errors = ask_valid(
        conn, f"smell_test:{ctx['ticker']}", user,
        lambda a: validate.check_smell_test(a, sc, ctx["evidence"]["pack"], pol=ctx.get("policy"), terminal_growth_bounds=tg_bounds),
    )
    if answer is None:
        return None, []
    _store(conn, ctx["analysis_id"], "smell_test", key, answer, errors)
    return answer, errors
