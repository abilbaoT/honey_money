"""Whether a DEEP sheet may back a new entry or an add-on, read only from SQLite (same answer after saving,
restarting or changing the language).

Classes: first analysis without a later review, state error, voluntary mechanical sheet, qualitative sheet
with enough coverage, sheet not valuable by this method, and an incomplete new attempt. A damaged state,
missing material document evidence in LLM mode, unresolved citations of a new sheet or cash that cannot be
reconciled block new entries and add-ons in every path (Technical, Watchlist, alerts, New money) until
resolved; recording a trade already executed and keeping the figures stay possible. Sheets stored before
the evidence inventory existed are not blocked for lacking it.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional

from src import i18n


def _results(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for r in conn.execute("SELECT name, content FROM result WHERE analysis_id=? AND name IN "
                          "('evidence','failure','numbers','cash_quality')", (aid,)):
        try:
            out[r["name"]] = json.loads(r["content"]) if r["content"] else None
        except (TypeError, ValueError):
            out.setdefault("_damaged", []).append(r["name"])
    return out


def _material_missing(evidence: Dict[str, Any]) -> List[str]:
    from src.deep.read import material_section

    out = []
    for m in evidence.get("missing") or []:
        s = str(m)
        if material_section(s) or s.startswith(("10-K", "10-Q")):
            out.append(s)
    return out


def evaluate(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    """{status, blocks_entry, causes, retry, gaps} of analysis `aid`."""
    from src.deep import trace as T

    a = conn.execute("SELECT id, cik, strategy_id, stage, mode, cutoff, facts_as_of FROM analysis WHERE id=?", (aid,)).fetchone()
    if a is None:
        return {"status": "state_error", "blocks_entry": True, "causes": [i18n.choose("Ficha inexistente.", "Missing sheet.")],
                "retry": None, "gaps": []}
    res = _results(conn, aid)
    causes: List[str] = []
    gaps: List[str] = []
    status = "qualitative_ok" if a["mode"] == "llm" else "mechanical_voluntary"
    retry = None
    if a["stage"] != "done" or res.get("_damaged"):
        status = "state_error"
        causes.append(i18n.choose("La ficha no está terminada o tiene resultados ilegibles.",
                                  "The sheet is unfinished or has unreadable results."))
        retry = i18n.choose("Reanuda DEEP o fuerza una revisión de este par.", "Resume DEEP or force a review of this pair.")
    args = {r["kind"]: r["valid"] for r in conn.execute("SELECT kind, valid FROM argument WHERE analysis_id=?", (aid,))}
    if a["mode"] == "llm" and any(args.get(k) == 0 for k in ("thesis", "antithesis")):
        status = "state_error"
        causes.append(i18n.choose("La tesis o la antítesis no pasó el validador.", "The thesis or counterargument failed validation."))
    evidence = res.get("evidence")
    if a["mode"] == "llm" and evidence is not None:
        if not evidence.get("facts") and not evidence.get("data"):
            status = "evidence_missing"
            causes.append(i18n.choose("Sin evidencia documental verificada.", "No verified document evidence."))
        missing = _material_missing(evidence)
        if missing:
            status = "evidence_missing"
            causes.append(i18n.choose(f"Falta evidencia documental material: {', '.join(missing)}.",
                                      f"Missing material document evidence: {', '.join(missing)}."))
        gaps += [str(m) for m in evidence.get("missing") or [] if str(m) not in missing]
        gaps += [f"{d} ({i18n.choose('leído sin hechos pertinentes', 'read, nothing relevant')})"
                 for d in evidence.get("confirmed_empty") or []]
        if status == "evidence_missing":
            retry = i18n.choose(
                "Relee el apartado indicado con «Revisar DEEP» o `honey_money deep review --only <ticker> --force` cuando el asistente esté disponible.",
                "Re-read the listed section with «Review DEEP» or `honey_money deep review --only <ticker> --force` when the assistant is available.")
        t = T.trace(conn, aid)
        if t["blocking"]:
            if status not in ("evidence_missing", "state_error"):
                status = "evidence_unresolved"
            causes.append(i18n.choose(f"Referencias sin respaldo válido: {'; '.join(t['blocking'][:4])}",
                                      f"References without valid support: {'; '.join(t['blocking'][:4])}"))
            retry = retry or i18n.choose("Fuerza una revisión DEEP para regenerar la ficha con evidencia válida.",
                                         "Force a DEEP review to rebuild the sheet with valid evidence.")
    cash = res.get("cash_quality") or (res.get("numbers") or {}).get("cash_quality")
    if cash and cash.get("valuable") is False:
        status = "not_valuable"
        causes.append(i18n.choose(
            f"No valorable por este método: {cash.get('reason_es') or cash.get('reason') or ''}".strip(),
            f"Not valuable by this method: {cash.get('reason_en') or cash.get('reason') or ''}".strip()))
        retry = retry or i18n.choose("Hace falta aislar con evidencia la caja del negocio operativo.",
                                     "The operating business cash must be isolated with evidence.")
    newer_failed = conn.execute(
        "SELECT a.id, COALESCE(NULLIF(a.facts_as_of,''), a.cutoff) facts FROM analysis a "
        "JOIN result r ON r.analysis_id=a.id AND r.name='failure' "
        "WHERE a.cik=? AND a.strategy_id=? AND a.id>? AND a.stage!='done' "
        "AND COALESCE(NULLIF(a.facts_as_of,''), a.cutoff) >= ? ORDER BY a.id DESC LIMIT 1",
        (a["cik"], a["strategy_id"], aid, a["facts_as_of"] or a["cutoff"])).fetchone()
    stale = False
    if newer_failed:
        # A failed attempt on newer financial results leaves this sheet as a historical reference only;
        # a failed re-run on the same results keeps it valid and is only reported.
        stale = (newer_failed["facts"] or "") > (a["facts_as_of"] or a["cutoff"] or "")
        if status in ("qualitative_ok", "mechanical_voluntary", "first_analysis"):
            status = "retry_incomplete"
        causes.append(i18n.choose(
            f"Un intento posterior (#{newer_failed['id']}) quedó incompleto"
            + ("; con cuentas más recientes, esta ficha queda como referencia histórica." if stale else "; esta ficha sigue vigente."),
            f"A later attempt (#{newer_failed['id']}) is incomplete"
            + ("; with newer accounts, this sheet stays as a historical reference." if stale else "; this sheet stays current.")))
        retry = retry or i18n.choose("Reanuda o relanza ese intento.", "Resume or relaunch that attempt.")
    reviewed = conn.execute("SELECT 1 FROM review WHERE analysis_id=? LIMIT 1", (aid,)).fetchone()
    if status in ("qualitative_ok", "mechanical_voluntary") and not reviewed:
        first = not conn.execute("SELECT 1 FROM analysis WHERE cik=? AND strategy_id=? AND id<? AND stage='done' LIMIT 1",
                                 (a["cik"], a["strategy_id"], aid)).fetchone()
        if first:
            status = "first_analysis" if a["mode"] == "llm" else status
    blocks = status in ("state_error", "evidence_missing", "evidence_unresolved", "not_valuable") or \
        (status == "retry_incomplete" and stale)
    return {"status": status, "blocks_entry": blocks, "causes": causes, "retry": retry, "gaps": gaps,
            "mode": a["mode"], "analysis_id": aid}


def label(status: str) -> str:
    return {
        "first_analysis": i18n.choose("Primer análisis, sin revisión posterior", "First analysis, no later review"),
        "qualitative_ok": i18n.choose("Ficha cualitativa con cobertura suficiente", "Qualitative sheet with enough coverage"),
        "mechanical_voluntary": i18n.choose("Ficha mecánica elegida (fiabilidad baja)", "Chosen mechanical sheet (low reliability)"),
        "state_error": i18n.choose("Error de estado", "State error"),
        "evidence_missing": i18n.choose("Falta evidencia documental material", "Missing material document evidence"),
        "evidence_unresolved": i18n.choose("Citas sin respaldo válido", "Citations without valid support"),
        "not_valuable": i18n.choose("No valorable por este método", "Not valuable by this method"),
        "retry_incomplete": i18n.choose("Nuevo intento incompleto", "Incomplete new attempt"),
    }.get(status, status)
