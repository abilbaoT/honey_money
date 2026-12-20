"""Traceability of one DEEP analysis: every fact, datum, signal and headline it cites, wherever it is cited.

Walks the readings, signals, growth estimate, thesis, antithesis, smell test, scenario assumptions, rules,
milestones and the narrative parts (also identifiers written in free prose without an `evidence` field).
A document reference (F/D) is valid only when its row is verified, belongs to the analysed CIK, was filed
on or before the cutoff and is part of the evidence gathered by that analysis; a datum must also keep its
scale, unit and period. A signal (S) must be computed by that analysis with valid value and date on or before
the cutoff (distinguishing contextual absent data and derived calculations without inventing dates). A headline
(N) must carry a valid date on or before the cutoff and may only support what the market believes. The result
says, per reference and per claim, what is missing; `blocking` lists every material failure that must stop a
permission derived from the sheet.
"""
from __future__ import annotations

from datetime import date
import json
import math
import re
import sqlite3
from typing import Any, Dict, Iterator, List, Optional, Tuple

_REF = re.compile(r"(?<![A-Za-z0-9_])([FD]\d+)(?![0-9])")
_SIG = re.compile(r"\bS:([a-z0-9_]+(?::[A-Za-z0-9_.\-]+)*)")
_NEWS = re.compile(r"(?<![A-Za-z0-9_])(N\d+)(?![0-9])")

_CONTEXTUAL_ABSENT_SIGNALS = frozenset({"customer_max_revenue_share", "customer_max_receivables_share"})
_DERIVED_SIGNALS = frozenset({"net_debt", "expectations_percentile", "structural_slowdown"})
_MODERN_INVENTORY_VERSION = (3, 7, 0)


def parse_version(v: Optional[str]) -> Optional[Tuple[int, ...]]:
    if not v:
        return None
    parts = []
    for tok in str(v).strip().split("."):
        m = re.match(r"^(\d+)", tok)
        if not m:
            return None
        parts.append(int(m.group(1)))
    return tuple(parts) if parts else None


def is_modern_version(v: Optional[str]) -> bool:
    parsed = parse_version(v)
    return parsed is not None and parsed >= _MODERN_INVENTORY_VERSION


def _valid_iso_date(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()[:10]
    try:
        date.fromisoformat(s)
        return s
    except ValueError:
        return None


def _strings(node: Any, path: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


def refs_in(node: Any, known_signals: Optional[set] = None) -> Dict[str, List[str]]:
    """{reference: [paths]} of every F/D/S/N identifier in a JSON tree, in `evidence` lists or in prose."""
    out: Dict[str, List[str]] = {}
    known_seg = sorted((k for k in (known_signals or set()) if k.startswith("segment:")), key=len, reverse=True)
    for path, text in _strings(node):
        stripped = text.strip()
        # Exact signal entry in an evidence list (supports segment labels with spaces, e.g. S:segment:Axis:Label Name)
        if stripped.startswith("S:") and not any(ch in stripped for ch in ("\n", ",", ";", "(", ")")) and (
            ".evidence[" in path or path.startswith("evidence[") or path.endswith(".evidence")
        ):
            out.setdefault(stripped, []).append(path)
            continue
        for rx, fmt in ((_REF, "{}"), (_NEWS, "{}")):
            for m in rx.finditer(text):
                out.setdefault(fmt.format(m.group(1)), []).append(path)
        # Match full known segment names in prose first so spaces inside segment labels are not truncated
        covered: List[Tuple[int, int]] = []
        for sk in known_seg:
            needle = f"S:{sk}"
            start = 0
            while True:
                idx = text.find(needle, start)
                if idx < 0:
                    break
                end = idx + len(needle)
                if not any(a <= idx and end <= b for a, b in covered):
                    out.setdefault(needle, []).append(path)
                    covered.append((idx, end))
                start = end
        for m in _SIG.finditer(text):
            if any(a <= m.start() and m.end() <= b for a, b in covered):
                continue
            out.setdefault(f"S:{m.group(1)}", []).append(path)
    return out


def _parse_json_typed(raw: Any, expected_type: type = dict) -> Tuple[Any, bool]:
    """Return (parsed_value, damaged)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, True
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None, True
    if not isinstance(val, expected_type):
        return None, True
    return val, False


def _sources_with_damaged(conn: sqlite3.Connection, aid: int) -> Tuple[Dict[str, Any], List[str]]:
    """The parts of an analysis that may cite evidence, as JSON trees by origin, plus damaged row labels."""
    out: Dict[str, Any] = {}
    damaged: List[str] = []
    for r in conn.execute("SELECT kind, content, valid FROM argument WHERE analysis_id=?", (aid,)):
        parsed, bad = _parse_json_typed(r["content"], dict)
        if bad:
            damaged.append(f"argument.{r['kind']}")
            out[r["kind"]] = {"_unreadable": True}
        else:
            out[r["kind"]] = parsed
    expected_result_types = {
        "growth_triangulation": dict,
        "numbers": dict,
        "coherence_table": list,
        "one_offs": dict,
    }
    for r in conn.execute("SELECT name, content FROM result WHERE analysis_id=? AND name IN "
                          "('growth_triangulation','numbers','coherence_table','one_offs')", (aid,)):
        exp_t = expected_result_types.get(r["name"], dict)
        parsed, bad = _parse_json_typed(r["content"], exp_t)
        if bad:
            damaged.append(f"result.{r['name']}")
            out[f"result.{r['name']}"] = {"_unreadable": True}
            continue
        if r["name"] == "numbers":
            st = parsed.get("smell_test")
            if st is not None and not isinstance(st, dict):
                damaged.append("result.numbers.smell_test")
                parsed = {"smell_test": {"_unreadable": True}}
            else:
                parsed = {"smell_test": st}
        out[f"result.{r['name']}"] = parsed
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
    return out, damaged


def _sources(conn: sqlite3.Connection, aid: int) -> Dict[str, Any]:
    """The parts of an analysis that may cite evidence, as JSON trees by origin."""
    sources, _ = _sources_with_damaged(conn, aid)
    return sources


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
    filed = _valid_iso_date(r["filed_at"])
    cutoff = _valid_iso_date(a["cutoff"]) or str(a["cutoff"] or "")
    if not filed or filed > cutoff:
        problems.append("publicada después del corte")
    if isinstance(evidence, dict):
        pool = evidence.get("facts" if ref[0] == "F" else "data") or []
        if isinstance(pool, list) and int(ref[1:]) not in {int(x) for x in pool if isinstance(x, int) or str(x).isdigit()}:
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

    name = sig["name"]
    val = sig["value"]
    as_of = sig["as_of"]
    detail = sig["detail"] or ""
    out: Dict[str, Any] = {"value": val, "as_of": as_of, "unit": unit(name), "formula": detail}
    probs: List[str] = []

    # Classify provenance without inventing dates
    if name in _CONTEXTUAL_ABSENT_SIGNALS and val is None:
        out["kind"] = "contextual_absent"
        out["absence_reason"] = detail.strip() or None
        if not detail.strip():
            probs.append("dato contextual ausente sin explicación")
    elif name in _DERIVED_SIGNALS:
        out["kind"] = "derived"
        if val is None or not math.isfinite(float(val)):
            probs.append("señal sin valor numérico")
    else:
        out["kind"] = "measured"
        if val is None or not math.isfinite(float(val)):
            probs.append("señal sin valor numérico")

    cut_iso = _valid_iso_date(cutoff) or str(cutoff or "")
    if as_of:
        sig_iso = _valid_iso_date(as_of)
        if not sig_iso:
            probs.append("fecha de señal no válida")
        elif sig_iso > cut_iso:
            probs.append("dato posterior al corte")

    if name.endswith("_vs_industry"):
        if not as_of:
            probs.append("sin fecha propia del dato de la empresa")
        if "muestra de pares al corte" not in detail and "peer sample as of" not in detail.lower():
            probs.append("sin fecha de la muestra de pares")

    if probs:
        out["problem"] = probs[0]
        out["problems"] = probs
    return out


def _resolve_signal(name: str, sigs: Dict[str, sqlite3.Row]) -> Tuple[Optional[sqlite3.Row], Optional[str]]:
    """Resolve exact signal name or a unique segment prefix; return (row, error_message)."""
    if name in sigs:
        return sigs[name], None
    if name.startswith("segment"):
        matches = sorted(k for k in sigs if k.startswith(name))
        if len(matches) == 1:
            return sigs[matches[0]], None
        if len(matches) > 1:
            return None, f"referencia de segmento ambigua ({', '.join(matches)})"
    return None, "señal no calculada en esta ejecución"


def _collect_numeric_context(node: Any) -> Tuple[List[Tuple[float, int]], List[float]]:
    """Collect numeric rates and USD amounts already computed by Python in growth_triangulation."""
    signed: List[Tuple[float, int]] = []
    usds: List[float] = []

    def walk(x: Any):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "llm":
                    continue
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)):
            fv = float(x)
            sgn = -1 if fv < -1e-9 else (1 if fv > 1e-9 else 0)
            if abs(fv) <= 5.0:
                signed.append((fv * 100.0, sgn))
                signed.append((fv, sgn))
            elif abs(fv) >= 1e5:
                usds.append(fv)
        elif isinstance(x, str):
            from src.deep import validate
            usds.extend(validate._extract_usd_amounts(x))
            for m in validate.PCT.finditer(x):
                pv = validate._num(m.group(1))
                signed.append((pv, validate._context_sign(x, m.start(), m.end(), m.group(1))))

    walk(node)
    return signed, usds


def _check_growth_claims(gt: Dict[str, Any], pack: Any) -> List[str]:
    from src.deep import validate

    if not isinstance(gt, dict):
        return []
    bu = gt.get("bottom_up")
    if not isinstance(bu, dict):
        return []
    llm_part = bu.get("llm")
    if not isinstance(llm_part, dict):
        return []
    extra_signed, extra_usd = _collect_numeric_context(bu)
    # Allow the LLM's own estimated growth rates (year1_growth, year2_growth, range_y1_y2) in its own rationale
    for k in ("year1_growth", "year2_growth"):
        v = llm_part.get(k)
        if isinstance(v, (int, float)):
            sgn = -1 if v < -1e-9 else (1 if v > 1e-9 else 0)
            extra_signed += [(float(v) * 100.0, sgn), (float(v), sgn)]
    rng = llm_part.get("range_y1_y2")
    rng_vals = rng if isinstance(rng, list) else (list(rng.values()) if isinstance(rng, dict) else [])
    for v in rng_vals:
        if isinstance(v, (int, float)):
            sgn = -1 if v < -1e-9 else (1 if v > 1e-9 else 0)
            extra_signed += [(float(v) * 100.0, sgn), (float(v), sgn)]
    # Also allow verified datum fields (e.g. guidance low/high USD) cited in evidence
    for ref in llm_part.get("evidence") or []:
        if isinstance(ref, str) and ref.startswith("D") and ref in pack.facts:
            stmt_or_fields = pack.facts[ref][0]
            try:
                fobj = json.loads(stmt_or_fields) if isinstance(stmt_or_fields, str) and stmt_or_fields.startswith("{") else None
            except (TypeError, ValueError):
                fobj = None
            if isinstance(fobj, dict):
                for fk in ("low", "high", "amount_usd"):
                    fv = fobj.get(fk)
                    if isinstance(fv, (int, float)) and abs(fv) >= 1e5:
                        extra_usd.append(float(fv))
    return [
        f"growth_triangulation.bottom_up.llm: {e}"
        for e in validate.check_claims(
            {"llm": llm_part}, pack, extra_allowed_signed=extra_signed, extra_allowed_usd=extra_usd
        )
    ]


def _check_smell_claims(smell: Dict[str, Any], pack: Any, origin: str) -> List[str]:
    from src.deep import validate

    if not isinstance(smell, dict) or smell.get("_unreadable"):
        return []
    to_check = {k: v for k, v in smell.items() if k != "adjustments"} if smell.get("keep") is True else smell
    # Wrap so the root object itself is inspected by _claims even if nested keys only have assessment/evidence
    errs = validate.check_claims({"smell_test": to_check}, pack)
    return [f"{origin}: {e}" for e in errs]


def trace(conn: sqlite3.Connection, aid: int, *, legacy_ok: bool = True) -> Dict[str, Any]:
    """Traceability report of analysis `aid` (deterministic; reads only SQLite)."""
    from src.deep import validate

    a = conn.execute("SELECT * FROM analysis WHERE id=?", (aid,)).fetchone()
    if a is None:
        return {"analysis_id": aid, "references": {}, "orphans": [], "problems": {}, "unsupported_claims": [],
                "hypotheses": [], "rules": [], "stray_numbers": {}, "evidence_inventory": False,
                "damaged": ["analysis"], "blocking": ["ficha inexistente"]}
    ev_row = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='evidence'", (aid,)).fetchone()
    evidence: Optional[Dict[str, Any]] = None
    damaged: List[str] = []
    if ev_row is not None:
        evidence, ev_bad = _parse_json_typed(ev_row["content"], dict)
        if ev_bad:
            damaged.append("result.evidence")
    sources, src_damaged = _sources_with_damaged(conn, aid)
    damaged += src_damaged
    sigs = {s["name"]: s for s in conn.execute("SELECT * FROM signal WHERE analysis_id=?", (aid,))}
    news_tree = sources.get("news") if isinstance(sources.get("news"), dict) else {}
    news = news_tree.get("headlines") if isinstance(news_tree.get("headlines"), dict) else {}
    refs: Dict[str, Dict[str, Any]] = {}
    known_sig_names = set(sigs.keys())
    for origin, tree in sources.items():
        for ref, paths in refs_in(tree, known_signals=known_sig_names).items():
            item = refs.setdefault(ref, {"cited_in": []})
            item["cited_in"] += [f"{origin}:{p}" for p in paths]
    orphans: List[str] = []
    problems: Dict[str, List[str]] = {}
    unsupported: List[str] = []
    cutoff_iso = _valid_iso_date(a["cutoff"]) or str(a["cutoff"] or "")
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
            sig, err = _resolve_signal(name, sigs)
            if sig is None:
                if err == "señal no calculada en esta ejecución":
                    orphans.append(ref)
                problems[ref] = [err or "señal no calculada en esta ejecución"]
                continue
            st = _signal_trace(sig, a["cutoff"])
            item.update(st)
            if st.get("problems"):
                problems[ref] = list(st["problems"])
            elif st.get("problem"):
                problems[ref] = [st["problem"]]
        elif ref[0] == "N":
            n_probs: List[str] = []
            h_obj = news.get(ref)
            if ref not in news or not isinstance(h_obj, dict):
                orphans.append(ref)
                n_probs.append("titular ausente")
            else:
                h_date = _valid_iso_date(h_obj.get("date"))
                item["date"] = h_obj.get("date")
                item["headline"] = h_obj.get("headline")
                if not h_date:
                    n_probs.append("titular sin fecha válida")
                elif h_date > cutoff_iso:
                    n_probs.append("titular posterior al corte")
                if any(not (p.startswith("news:") or p.split(":", 1)[-1].startswith("market_view"))
                       for p in item["cited_in"]):
                    n_probs.append("un titular solo respalda la percepción del mercado")
            if n_probs:
                problems[ref] = n_probs

    # Support per claim: the numbers of every claim must be in the evidence it cites (thesis, antithesis, smell, growth).
    pack_facts = {}
    for ref in refs:
        if ref[0] in "FD" and ref not in problems:
            r = _document_row(conn, ref)
            pack_facts[ref] = ((r["statement"] if ref[0] == "F" else r["fields"]) or "", r["quote"] or "")
    valid_sigs = {
        f"S:{k}": s["value"] for k, s in sigs.items()
        if f"S:{k}" not in problems
    }
    valid_sig_details = {
        f"S:{k}": s["detail"] or "" for k, s in sigs.items()
        if f"S:{k}" not in problems
    }
    valid_news = {k for k in news if k not in problems}
    pack = validate.Pack(pack_facts, valid_sigs, details=valid_sig_details, news=valid_news)
    for kind in ("thesis", "antithesis"):
        if isinstance(sources.get(kind), dict) and not sources[kind].get("_unreadable"):
            unsupported += [f"{kind}: {e}" for e in validate.check_claims(sources[kind], pack)]
    # Plausibility review (smell_test): check argument.smell_test or fallback to result.numbers.smell_test
    smell_arg = sources.get("smell_test") if isinstance(sources.get("smell_test"), dict) else None
    smell_num = (sources.get("result.numbers") or {}).get("smell_test") if isinstance(sources.get("result.numbers"), dict) else None
    if smell_arg and not smell_arg.get("_unreadable"):
        unsupported += _check_smell_claims(smell_arg, pack, "smell_test")
    elif isinstance(smell_num, dict) and not smell_num.get("_unreadable"):
        unsupported += _check_smell_claims(smell_num, pack, "numbers.smell_test")
    # Growth triangulation bottom-up LLM claims
    gt_tree = sources.get("result.growth_triangulation")
    if isinstance(gt_tree, dict) and not gt_tree.get("_unreadable"):
        unsupported += _check_growth_claims(gt_tree, pack)

    hypotheses = [{"scenario": x["scenario"], "variable": x["variable"], "value": x["value"],
                   "justified": bool((x["rationale"] or "").strip()), "evidence": x["evidence"]}
                  for x in sources["assumptions"]]
    rules = [{"id": r["id"], "kind": r["kind"], "proposed_by": r["source"] or "?", "signal": r["metric"],
              "horizon": r["deadline"] or (f"{r['periods']} periodos" if r["periods"] else None),
              "reason": (r["rationale"] or r["description"] or "").strip() or None} for r in sources["rules"]]
    from src.deep import write as W
    stray = {part: W.stray_numbers(t) for part, t in sources["narrative"].items() if t and W.stray_numbers(t)}
    modern = is_modern_version(a["deep_config_version"])
    is_new = modern or (evidence is not None)
    blocking: List[str] = []
    if is_new or not legacy_ok:
        blocking += [f"datos ilegibles o con tipo inválido: {d}" for d in sorted(set(damaged))]
        blocking += [f"{ref}: {', '.join(problems[ref])}" for ref in sorted(problems)]
        blocking += unsupported
        blocking += [f"hipótesis sin justificación: {h['scenario']} {h['variable']}" for h in hypotheses if not h["justified"]]
        blocking += [f"cifra sin marcador en {part}: {', '.join(v)}" for part, v in stray.items()]
    return {"analysis_id": aid, "references": refs, "orphans": sorted(set(orphans)), "problems": problems,
            "unsupported_claims": unsupported, "hypotheses": hypotheses, "rules": rules, "stray_numbers": stray,
            "evidence_inventory": evidence is not None, "modern_contract": modern,
            "damaged": sorted(set(damaged)), "blocking": blocking}
