"""Whether a DEEP sheet may back a new entry or an add-on, read only from SQLite (same answer after saving,
restarting or changing the language).

Classes: first analysis without a later review, state error, voluntary mechanical sheet, qualitative sheet
with enough coverage, sheet not valuable by this method, and an incomplete new attempt.

Contract by persisted version (`deep_config_version`) and `mode`:
- Pre-3.7.0 sheets without an evidence inventory stay readable and are not blocked for lacking rows introduced
  in 3.7.0 (absence of a row never downgrades a 3.7.0+ sheet to legacy).
- Voluntary mechanical sheets (`mode='mechanical'`) do not require document reading, thesis or antithesis, but
  require valid `numbers` and (for >=3.7.0) valid `cash_quality` (standalone or in `numbers.cash_quality`).
- Current qualitative sheets (`mode='llm'`, >=3.7.0) require valid `thesis`, `antithesis`, `evidence`,
  `numbers`, and `cash_quality` (standalone or equivalent copy in `numbers.cash_quality`), plus full trace
  integrity.
- Diagnostic sheets without DCF (`cash_quality.valuable is False`) do not require scenario rows and always
  block new entries and add-ons (`not_valuable`).
- If standalone `cash_quality` and `numbers.cash_quality` both exist and disagree, block as `state_error`.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src import i18n


def _parse_dict(raw: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, True
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None, True
    if not isinstance(val, dict):
        return None, True
    return val, False


def _results(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    expected_types = {
        "evidence": dict,
        "failure": dict,
        "numbers": dict,
        "cash_quality": dict,
        "growth_triangulation": dict,
        "coherence_table": list,
        "one_offs": dict,
    }
    out: Dict[str, Any] = {}
    for r in conn.execute(
        "SELECT name, content FROM result WHERE analysis_id=? AND name IN "
        "('evidence','failure','numbers','cash_quality','growth_triangulation','coherence_table','one_offs')",
        (aid,),
    ):
        exp_t = expected_types.get(r["name"], dict)
        raw = r["content"]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            out.setdefault("_damaged", []).append(f"result.{r['name']}")
            continue
        try:
            val = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            out.setdefault("_damaged", []).append(f"result.{r['name']}")
            continue
        if not isinstance(val, exp_t):
            out.setdefault("_damaged", []).append(f"result.{r['name']}")
        else:
            out[r["name"]] = val
    return out


def _arguments(conn: sqlite3.Connection, aid: int) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    args: Dict[str, Dict[str, Any]] = {}
    damaged: List[str] = []
    for r in conn.execute("SELECT kind, valid, content FROM argument WHERE analysis_id=?", (aid,)):
        val, bad = _parse_dict(r["content"])
        if bad:
            damaged.append(f"argument.{r['kind']}")
        args[r["kind"]] = {"valid": r["valid"], "content": val, "damaged": bad}
    return args, damaged


def _evidence_valid_shape(ev: Dict[str, Any]) -> bool:
    for key in ("facts", "data", "documents", "missing", "confirmed_empty"):
        if key in ev and ev[key] is not None and not isinstance(ev[key], list):
            return False
    return True


def _material_missing(evidence: Dict[str, Any]) -> List[str]:
    from src.deep.read import material_section

    out = []
    for m in evidence.get("missing") or []:
        s = str(m)
        if material_section(s) or s.startswith(("10-K", "10-Q")):
            out.append(s)
    return out


def _resolve_cash_quality(
    res: Dict[str, Any], *, required: bool
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate standalone `cash_quality` and embedded `numbers.cash_quality`; detect absence or disagreement."""
    errors: List[str] = []
    cq_row = res.get("cash_quality")
    numbers = res.get("numbers") if isinstance(res.get("numbers"), dict) else None
    has_embedded = numbers is not None and "cash_quality" in numbers and numbers["cash_quality"] is not None
    cq_num = numbers.get("cash_quality") if has_embedded else None

    def _valid_cq(obj: Any) -> bool:
        return isinstance(obj, dict) and isinstance(obj.get("valuable"), bool)

    row_ok = cq_row is not None and _valid_cq(cq_row)
    num_ok = has_embedded and _valid_cq(cq_num)

    if cq_row is not None and not row_ok:
        errors.append(i18n.choose(
            "La evidencia de calidad de caja (`cash_quality`) tiene formato inválido.",
            "Cash quality evidence (`cash_quality`) has an invalid format.",
        ))
    if has_embedded and not num_ok:
        errors.append(i18n.choose(
            "La copia de `cash_quality` dentro de `numbers` tiene formato inválido.",
            "The embedded `numbers.cash_quality` copy has an invalid format.",
        ))
    if row_ok and num_ok:
        val_diff = cq_row.get("valuable") != cq_num.get("valuable")
        fin_diff = (
            "financial_activity" in cq_row
            and "financial_activity" in cq_num
            and bool(cq_row.get("financial_activity")) != bool(cq_num.get("financial_activity"))
        )
        if val_diff or fin_diff:
            errors.append(i18n.choose(
                "Discrepancia entre `cash_quality` y `numbers.cash_quality` sobre si la caja es valorable.",
                "Disagreement between `cash_quality` and `numbers.cash_quality` on cash valuability.",
            ))
            return None, errors
    chosen = cq_row if row_ok else (cq_num if num_ok else None)
    if chosen is None and required and not errors:
        errors.append(i18n.choose(
            "Falta la evaluación de calidad de caja (`cash_quality`) requerida en esta versión.",
            "Missing required cash quality assessment (`cash_quality`) for this sheet version.",
        ))
    return chosen, errors


def evaluate(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    """{status, blocks_entry, causes, retry, gaps} of analysis `aid`."""
    from src.deep import trace as T

    a = conn.execute(
        "SELECT id, cik, strategy_id, stage, mode, cutoff, facts_as_of, deep_config_version "
        "FROM analysis WHERE id=?",
        (aid,),
    ).fetchone()
    if a is None:
        return {
            "status": "state_error",
            "blocks_entry": True,
            "causes": [i18n.choose("Ficha inexistente.", "Missing sheet.")],
            "retry": None,
            "gaps": [],
        }

    res = _results(conn, aid)
    args, arg_damaged = _arguments(conn, aid)
    damaged = list(res.get("_damaged") or []) + arg_damaged
    modern = T.is_modern_version(a["deep_config_version"])

    causes: List[str] = []
    gaps: List[str] = []
    status = "qualitative_ok" if a["mode"] == "llm" else "mechanical_voluntary"
    retry: Optional[str] = None

    if a["stage"] != "done" or damaged:
        status = "state_error"
        detail = f" ({', '.join(sorted(set(damaged)))})" if damaged else ""
        causes.append(i18n.choose(
            f"La ficha no está terminada o tiene resultados ilegibles{detail}.",
            f"The sheet is unfinished or has unreadable results{detail}.",
        ))
        retry = i18n.choose("Reanuda DEEP o fuerza una revisión de este par.", "Resume DEEP or force a review of this pair.")

    # Required arguments & results by version and mode (absence of a row never downgrades a modern sheet to legacy)
    if a["mode"] == "llm":
        for kind, label_es, label_en in (
            ("thesis", "la tesis", "the thesis"),
            ("antithesis", "la antítesis", "the counterargument"),
        ):
            row = args.get(kind)
            if row is not None and row["valid"] == 0:
                status = "state_error"
                causes.append(i18n.choose(
                    f"La validación falló en {label_es}.",
                    f"Validation failed for {label_en}.",
                ))
            elif modern and (row is None or not row["content"]):
                status = "state_error"
                causes.append(i18n.choose(
                    f"Falta {label_es} obligatoria en una ficha cualitativa {a['deep_config_version']}.",
                    f"Missing required {label_en} in qualitative sheet {a['deep_config_version']}.",
                ))
        if "smell_test" in args and args["smell_test"]["valid"] == 0:
            status = "state_error"
            causes.append(i18n.choose(
                "La revisión de plausibilidad (smell_test) no pasó el validador.",
                "The plausibility review (smell_test) failed validation.",
            ))
        if modern and "evidence" not in res:
            status = "state_error"
            causes.append(i18n.choose(
                f"Falta el inventario de evidencia documental obligatorio en la versión {a['deep_config_version']}.",
                f"Missing required document evidence inventory for version {a['deep_config_version']}.",
            ))

    if modern and "numbers" not in res:
        status = "state_error"
        causes.append(i18n.choose(
            f"Faltan los resultados numéricos (`numbers`) obligatorios en la versión {a['deep_config_version']}.",
            f"Missing required numerical results (`numbers`) for version {a['deep_config_version']}.",
        ))

    evidence = res.get("evidence")
    if evidence is not None and not _evidence_valid_shape(evidence):
        status = "state_error"
        causes.append(i18n.choose(
            "El inventario de evidencia tiene campos con tipo incorrecto.",
            "The evidence inventory contains fields with invalid types.",
        ))
        evidence = None

    if status == "state_error" and not retry:
        retry = i18n.choose("Reanuda DEEP o fuerza una revisión de este par.", "Resume DEEP or force a review of this pair.")

    # Document evidence coverage & full traceability
    if a["mode"] == "llm" and evidence is not None:
        if not evidence.get("facts") and not evidence.get("data"):
            if status != "state_error":
                status = "evidence_missing"
            causes.append(i18n.choose("Sin evidencia documental verificada.", "No verified document evidence."))
        missing = _material_missing(evidence)
        if missing:
            if status != "state_error":
                status = "evidence_missing"
            causes.append(i18n.choose(
                f"Falta evidencia documental material: {', '.join(missing)}.",
                f"Missing material document evidence: {', '.join(missing)}.",
            ))
        gaps += [str(m) for m in evidence.get("missing") or [] if str(m) not in missing]
        gaps += [
            f"{d} ({i18n.choose('leído sin hechos pertinentes', 'read, nothing relevant')})"
            for d in evidence.get("confirmed_empty") or []
        ]
        if status == "evidence_missing":
            retry = i18n.choose(
                "Relee el apartado indicado con «Revisar DEEP» o `honey_money deep review --only <ticker> --force` cuando el asistente esté disponible.",
                "Re-read the listed section with «Review DEEP» or `honey_money deep review --only <ticker> --force` when the assistant is available.",
            )

    run_trace = (a["mode"] == "llm" and (modern or evidence is not None)) or (a["mode"] == "mechanical" and modern)
    if run_trace:
        t = T.trace(conn, aid)
        if t["blocking"]:
            if status not in ("evidence_missing", "state_error"):
                status = "evidence_unresolved"
            causes.append(i18n.choose(
                f"Referencias sin respaldo válido: {'; '.join(t['blocking'][:4])}",
                f"References without valid support: {'; '.join(t['blocking'][:4])}",
            ))
            retry = retry or i18n.choose(
                "Fuerza una revisión DEEP para regenerar la ficha con evidencia válida.",
                "Force a DEEP review to rebuild the sheet with valid evidence.",
            )

    # Cash quality validation (standalone and/or numbers.cash_quality)
    cash, cq_errors = _resolve_cash_quality(res, required=modern)
    if cq_errors:
        status = "state_error"
        causes.extend(cq_errors)
        retry = retry or i18n.choose(
            "Fuerza una revisión DEEP para reconstruir el diagnóstico de calidad de caja.",
            "Force a DEEP review to rebuild the cash quality assessment.",
        )
    elif cash and cash.get("valuable") is False:
        if status != "state_error":
            status = "not_valuable"
        causes.append(i18n.choose(
            f"No valorable por este método: {cash.get('reason_es') or cash.get('reason') or ''}".strip(),
            f"Not valuable by this method: {cash.get('reason_en') or cash.get('reason') or ''}".strip(),
        ))
        retry = retry or i18n.choose(
            "Hace falta aislar con evidencia la caja del negocio operativo.",
            "The operating business cash must be isolated with evidence.",
        )

    newer_failed = conn.execute(
        "SELECT a.id, COALESCE(NULLIF(a.facts_as_of,''), a.cutoff) facts FROM analysis a "
        "JOIN result r ON r.analysis_id=a.id AND r.name='failure' "
        "WHERE a.cik=? AND a.strategy_id=? AND a.id>? AND a.stage!='done' "
        "AND NOT EXISTS (SELECT 1 FROM result s WHERE s.analysis_id=a.id AND s.name='superseded') "
        "AND COALESCE(NULLIF(a.facts_as_of,''), a.cutoff) >= ? ORDER BY a.id DESC LIMIT 1",
        (a["cik"], a["strategy_id"], aid, a["facts_as_of"] or a["cutoff"]),
    ).fetchone()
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
            + ("; with newer accounts, this sheet stays as a historical reference." if stale else "; this sheet stays current."),
        ))
        retry = retry or i18n.choose("Reanuda o relanza ese intento.", "Resume or relaunch that attempt.")

    reviewed = conn.execute("SELECT 1 FROM review WHERE analysis_id=? LIMIT 1", (aid,)).fetchone()
    if status in ("qualitative_ok", "mechanical_voluntary") and not reviewed:
        first = not conn.execute(
            "SELECT 1 FROM analysis WHERE cik=? AND strategy_id=? AND id<? AND stage='done' LIMIT 1",
            (a["cik"], a["strategy_id"], aid),
        ).fetchone()
        if first:
            status = "first_analysis" if a["mode"] == "llm" else status

    blocks = status in ("state_error", "evidence_missing", "evidence_unresolved", "not_valuable") or (
        status == "retry_incomplete" and stale
    )
    return {
        "status": status,
        "blocks_entry": blocks,
        "causes": causes,
        "retry": retry,
        "gaps": gaps,
        "mode": a["mode"],
        "analysis_id": aid,
        "deep_config_version": a["deep_config_version"],
    }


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
