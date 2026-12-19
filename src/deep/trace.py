"""Traceability of one DEEP analysis: every fact, datum, signal and headline it cites, wherever it is cited.

Walks the readings, signals, growth estimate, thesis, antithesis, smell test, scenario assumptions, rules,
milestones and the narrative parts (also identifiers written in free prose without an `evidence` field).
A document reference (F/D) is valid only when its row is verified, belongs to the analysed CIK, was filed
on or before the cutoff and is part of the evidence gathered by that analysis; a datum must also keep its
scale, unit and period. A signal (S) must be computed by that analysis with data dated on or before the
cutoff. A headline (N) may only support what the market believes. The result says, per reference and per
claim, what is missing; `blocking` lists the failures that must stop a permission derived from the sheet.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Dict, Iterator, List, Optional, Tuple

_REF = re.compile(r"(?<![A-Za-z0-9_])([FD]\d+)(?![0-9])")
_SIG = re.compile(r"\bS:([a-z0-9_]+(?::[A-Za-z0-9_.\-]+)?)")
_NEWS = re.compile(r"(?<![A-Za-z0-9_])(N\d+)(?![0-9])")


def _strings(node: Any, path: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


def refs_in(node: Any) -> Dict[str, List[str]]:
    """{reference: [paths]} of every F/D/S/N identifier in a JSON tree, in `evidence` lists or in prose."""
    out: Dict[str, List[str]] = {}
    for path, text in _strings(node):
        for rx, fmt in ((_REF, "{}"), (_SIG, "S:{}"), (_NEWS, "{}")):
            for m in rx.finditer(text):
                out.setdefault(fmt.format(m.group(1)), []).append(path)
    return out


def _sources(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    """The parts of an analysis that may cite evidence, as JSON trees by origin."""
    out: Dict[str, Any] = {}
    for r in conn.execute("SELECT kind, content FROM argument WHERE analysis_id=?", (aid,)):
        try:
            out[r["kind"]] = json.loads(r["content"]) if r["content"] else {}
        except (TypeError, ValueError):
            out[r["kind"]] = {"_unreadable": True}
    for r in conn.execute("SELECT name, content FROM result WHERE analysis_id=? AND name IN "
                          "('growth_triangulation','numbers','coherence_table','one_offs')", (aid,)):
        try:
            content = json.loads(r["content"]) if r["content"] else {}
        except (TypeError, ValueError):
            content = {"_unreadable": True}
        if r["name"] == "numbers":
            content = {"smell_test": content.get("smell_test")} if isinstance(content, dict) else {}
        out[f"result.{r['name']}"] = content
    out["assumptions"] = [
        {"scenario": r["scenario"], "variable": r["variable"], "value": r["value"], "rationale": r["rationale"],
         "evidence": _json_list(r["evidence"])}
        for r in conn.execute("SELECT * FROM assumption WHERE analysis_id=? ORDER BY scenario, variable", (aid,))]
    out["rules"] = [
        {"id": r["id"], "kind": r["kind"], "metric": r["metric"], "operator": r["operator"], "threshold": r["threshold"],
         "periods": r["periods"], "deadline": r["deadline"], "source": r["source"], "description": r["description"],
         "rationale": r["rationale"], "evidence": _json_list(r["evidence"])}
        for r in conn.execute("SELECT * FROM rule WHERE analysis_id=? ORDER BY id", (aid,))]
    out["narrative"] = {r["part"]: r["template"] or "" for r in
                        conn.execute("SELECT part, template FROM narrative WHERE analysis_id=?", (aid,))}
    return out


def _json_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        v = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return [str(raw)]
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _document_row(conn, ref: str) -> Optional[sqlite3.Row]:
    table = "fact" if ref[0] == "F" else "datum"
    return conn.execute(
        f"SELECT x.*, d.cik doc_cik, d.filed_at, d.form, d.section, d.accession, d.period_end, d.url, d.text_path "
        f"FROM {table} x LEFT JOIN document d ON d.id=x.document_id WHERE x.id=?", (int(ref[1:]),)).fetchone()


def check_document_ref(conn, a: Any, ref: str, evidence: Optional[Dict[str, Any]]) -> List[str]:
    """Why a cited fact or datum cannot back a claim of analysis `a` (empty: valid)."""
    from src.deep.read import supported_percentages, valid_fields

    r = _document_row(conn, ref)
    if r is None:
        return ["no existe"]
    problems = []
    if not r["verified"]:
        problems.append("no verificada")
    if str(r["doc_cik"] or "") != str(a["cik"]):
        problems.append("de otro emisor")
    if not r["filed_at"] or r["filed_at"] > a["cutoff"]:
        problems.append("publicada después del corte")
    if evidence is not None:
        pool = evidence.get("facts" if ref[0] == "F" else "data") or []
        if int(ref[1:]) not in {int(x) for x in pool}:
            problems.append("fuera de la evidencia de esta ejecución")
    if ref[0] == "F":
        if not supported_percentages(r["statement"] or "", r["quote"] or ""):
            problems.append("porcentaje ausente de la cita")
    else:
        try:
            fields = json.loads(r["fields"]) if r["fields"] else {}
        except (TypeError, ValueError):
            fields = None
        if not isinstance(fields, dict) or not valid_fields(r["kind"], fields, r["quote"] or ""):
            problems.append("escala, unidad o periodo sin respaldo en la cita")
    return problems


def _signal_trace(sig: sqlite3.Row, cutoff: str) -> Dict[str, Any]:
    from src.deep.fmt import unit

    out = {"value": sig["value"], "as_of": sig["as_of"], "unit": unit(sig["name"]), "formula": sig["detail"] or ""}
    if sig["as_of"] and sig["as_of"] > cutoff:
        out["problem"] = "dato posterior al corte"
    if sig["name"].endswith("_vs_industry") and not sig["as_of"]:
        out["problem"] = "sin fecha propia del dato de la empresa"
    if sig["name"].endswith("_vs_industry") and "muestra de pares" not in (sig["detail"] or "") \
            and "peer sample" not in (sig["detail"] or ""):
        out.setdefault("problem", "sin fecha de la muestra de pares")
    return out


def trace(conn: sqlite3.Connection, aid: int, *, legacy_ok: bool = True) -> Dict[str, Any]:
    """Traceability report of analysis `aid` (deterministic; reads only SQLite)."""
    from src.deep import validate

    a = conn.execute("SELECT * FROM analysis WHERE id=?", (aid,)).fetchone()
    ev_row = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='evidence'", (aid,)).fetchone()
    evidence = json.loads(ev_row["content"]) if ev_row and ev_row["content"] else None
    sources = _sources(conn, aid)
    sigs = {s["name"]: s for s in conn.execute("SELECT * FROM signal WHERE analysis_id=?", (aid,))}
    news = (sources.get("news") or {}).get("headlines") or {}
    refs: Dict[str, Dict[str, Any]] = {}
    for origin, tree in sources.items():
        for ref, paths in refs_in(tree).items():
            item = refs.setdefault(ref, {"cited_in": []})
            item["cited_in"] += [f"{origin}:{p}" for p in paths]
    orphans, problems, unsupported = [], {}, []
    for ref, item in sorted(refs.items()):
        if ref[0] in "FD":
            why = check_document_ref(conn, a, ref, evidence)
            row = _document_row(conn, ref) if not why or why != ["no existe"] else None
            if row is not None:
                item.update(document=row["document_id"], accession=row["accession"], form=row["form"],
                            section=row["section"], filed_at=row["filed_at"], period=row["period_end"], url=row["url"],
                            heading=row["heading"], excerpt=row["excerpt"], quote=row["quote"])
            if why:
                problems[ref] = why
                if "no existe" in why:
                    orphans.append(ref)
        elif ref.startswith("S:"):
            name = ref[2:]
            sig = sigs.get(name) or next((v for k, v in sigs.items() if name.startswith("segment") and k.startswith(name)), None)
            if sig is None:
                orphans.append(ref)
                problems[ref] = ["señal no calculada en esta ejecución"]
                continue
            item.update(_signal_trace(sig, a["cutoff"]))
            if item.get("problem"):
                problems[ref] = [item["problem"]]
        elif ref[0] == "N":
            if ref not in news:
                orphans.append(ref)
                problems[ref] = ["titular ausente"]
            elif any(not (p.startswith("news:") or p.split(":", 1)[-1].startswith("market_view"))
                     for p in item["cited_in"]):
                problems[ref] = ["un titular solo respalda la percepción del mercado"]
    # Support per claim: the numbers of every claim must be in the evidence it cites (thesis, antithesis, smell).
    pack_facts = {}
    for ref in refs:
        if ref[0] in "FD" and ref not in problems:
            r = _document_row(conn, ref)
            pack_facts[ref] = ((r["statement"] if ref[0] == "F" else r["fields"]) or "", r["quote"] or "")
    pack = validate.Pack(pack_facts, {f"S:{k}": s["value"] for k, s in sigs.items()},
                         details={f"S:{k}": s["detail"] or "" for k, s in sigs.items()}, news=set(news))
    for kind in ("thesis", "antithesis"):
        if isinstance(sources.get(kind), dict):
            unsupported += [f"{kind}: {e}" for e in validate.check_claims(sources[kind], pack)]
    hypotheses = [{"scenario": x["scenario"], "variable": x["variable"], "value": x["value"],
                   "justified": bool((x["rationale"] or "").strip()), "evidence": x["evidence"]}
                  for x in sources["assumptions"]]
    rules = [{"id": r["id"], "kind": r["kind"], "proposed_by": r["source"] or "?", "signal": r["metric"],
              "horizon": r["deadline"] or (f"{r['periods']} periodos" if r["periods"] else None),
              "reason": (r["rationale"] or r["description"] or "").strip() or None} for r in sources["rules"]]
    from src.deep import write as W
    stray = {part: W.stray_numbers(t) for part, t in sources["narrative"].items() if t and W.stray_numbers(t)}
    is_new = evidence is not None
    blocking = []
    if is_new or not legacy_ok:
        blocking += [f"{ref}: {', '.join(problems[ref])}" for ref in sorted(problems) if ref[0] in "FD"]
        blocking += [f"{ref}: {', '.join(problems[ref])}" for ref in orphans if ref[0] not in "FD"]
        blocking += unsupported
        blocking += [f"hipótesis sin justificación: {h['scenario']} {h['variable']}" for h in hypotheses if not h["justified"]]
        blocking += [f"cifra sin marcador en {part}: {', '.join(v)}" for part, v in stray.items()]
    return {"analysis_id": aid, "references": refs, "orphans": sorted(set(orphans)), "problems": problems,
            "unsupported_claims": unsupported, "hypotheses": hypotheses, "rules": rules, "stray_numbers": stray,
            "evidence_inventory": is_new, "blocking": blocking}
