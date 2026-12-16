"""Reading: each document is read once, in chunks, with the fixed questionnaire of its type.

The LLM returns facts with a literal quote and a type (hecho / declaracion / inferencia), and structured
data of fixed kinds (guidance, adjusted EPS, one-offs, dates...; config reading.data_kinds). Python checks
that every quote is in the chunk it was given and that the numbers of a datum are in its quote; what is
not found is kept as unverified and is never used. When the same section of the previous year's filing was already read, only its
new or changed paragraphs are read.
"""
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.db import resolve_path, upsert
from src.deep import documents as D
from src.deep import llm
from src.deep.collect import text_of
from src.deep.config import load, prompt


def doc_kind(doc: sqlite3.Row) -> str:
    if doc["form"] == "8-K":
        return "8-K:2.02" if doc["section"] in ("EX99", "GUIDE") else "8-K"
    return doc["form"]


def questionnaire(doc: sqlite3.Row) -> str:
    return load()["reading"]["questionnaire"][doc_kind(doc)]


def _prior_read(conn: sqlite3.Connection, doc: sqlite3.Row, version: str) -> bool:
    if not doc["prior_id"]:
        return False
    row = conn.execute("SELECT COUNT(*) n, SUM(status='done') d FROM reading WHERE document_id=? AND questionnaire_version=?",
                       (doc["prior_id"], version)).fetchone()
    return bool(row["n"]) and row["n"] == row["d"]


def reading_version(profile: Optional[Dict[str, Any]] = None) -> str:
    """Cache key for `reading` / `fact` / `datum` tables, scoped by the strategy's extra_questions
    so reading a document under one strategy never hides another strategy's questionnaire."""
    base = str(load()["reading"]["questionnaire_version"])
    extra = ((profile or {}).get("reading") or {}).get("extra_questions") or {}
    norm = {k: list(v) for k, v in sorted(extra.items()) if v}
    if not norm:
        return base
    digest = hashlib.sha256(json.dumps(norm, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return f"{base}:{digest}"


def plan(conn: sqlite3.Connection, doc: sqlite3.Row,
         profile: Optional[Dict[str, Any]] = None) -> Tuple[List[str], str]:
    """The chunks of text to read and a note for the reader on what they are."""
    cfg = load()
    version = reading_version(profile)
    text = text_of(conn, doc["id"])
    max_chars = cfg["reading"]["chunk_tokens"] * cfg["reading"]["chars_per_token"]
    changes = resolve_path(doc["text_path"]).with_suffix(".changes.json")
    if _prior_read(conn, doc, version) and changes.is_file():
        statuses = json.loads(changes.read_text(encoding="utf-8"))
        paras = D.paragraphs(text, cfg["documents"]["min_paragraph_chars"])
        keep = [p for p, s in zip(paras, statuses) if s in ("changed", "new")]
        return D.chunks(keep, max_chars), "Solo se te pasan los párrafos nuevos o cambiados respecto al documento del año anterior."
    return D.chunks(text.split("\n"), max_chars), ""


def _inject_extra_questions(base_prompt: str, extra: List[str]) -> str:
    if not extra:
        return base_prompt
    block = "\nPreguntas adicionales de la estrategia (responde solo si el fragmento trata el tema):\n" + "\n".join(
        f"- {q}" for q in extra
    ) + "\n\nFRAGMENTO:"
    if "\nFRAGMENTO:" in base_prompt:
        return base_prompt.replace("\nFRAGMENTO:", block, 1)
    return base_prompt + "\n" + block


def read_document(conn: sqlite3.Connection, doc_id: str, company: str,
                  profile: Optional[Dict[str, Any]] = None) -> Tuple[int, int]:
    """Reads what is missing of one document; returns (chunks done, chunks waiting for the LLM)."""
    cfg = load()["reading"]
    version = reading_version(profile)
    doc = conn.execute("SELECT * FROM document WHERE id=?", (doc_id,)).fetchone()
    chunks, scope = plan(conn, doc, profile=profile)
    max_facts = cfg["max_facts_per_chunk"]
    system = prompt("read_system.md").replace("{max_facts}", str(max_facts))
    extra_q = (((profile or {}).get("reading") or {}).get("extra_questions") or {}).get(doc_kind(doc)) or []
    done = waiting = 0
    for i, chunk in enumerate(chunks):
        row = conn.execute("SELECT status FROM reading WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                           (doc_id, version, i)).fetchone()
        if row and row["status"] == "done":
            done += 1
            continue
        note = f"Fragmento {i + 1} de {len(chunks)}. {scope}".strip()
        tmpl = _inject_extra_questions(prompt(questionnaire(doc)), extra_q)
        user = tmpl.format(section=doc["section"], company=company, filed=doc["filed_at"],
                           period=doc["period_end"], items=doc["items"], scope=note, text=chunk)
        key, answer = llm.ask(conn, f"reading:{doc_id}:{i}", system, user)
        status = "waiting" if answer is None else "done"
        if answer is not None:
            _store_facts(conn, doc_id, version, i, chunk, answer)
            done += 1
        else:
            waiting += 1
        upsert(conn, "reading", {"document_id": doc_id, "questionnaire_version": version, "chunk": i, "llm_key": key,
                                 "status": status, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
               ["document_id", "questionnaire_version", "chunk"])
    conn.commit()
    return done, waiting


def _store_facts(conn: sqlite3.Connection, doc_id: str, version: str, chunk_no: int, chunk: str, answer: Dict) -> None:
    from src.contracts import normalize_fact_topic, normalize_fact_type

    cfg = load()["reading"]
    conn.execute("DELETE FROM fact WHERE document_id=? AND questionnaire_version=? AND chunk=?", (doc_id, version, chunk_no))
    for f in answer.get("facts", []):
        quote = str(f.get("quote", ""))
        ft_norm = normalize_fact_type(f.get("type"), default="inference")
        ftype = ft_norm if ft_norm in cfg["fact_types"] else "inference"
        tp_norm = normalize_fact_topic(f.get("topic"), default="other")
        topic = tp_norm if tp_norm in cfg["topics"] else "other"
        conn.execute("INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (doc_id, version, chunk_no, topic, ftype, str(f.get("statement", "")), quote, int(D.quote_in(quote, chunk))))
    conn.execute("DELETE FROM datum WHERE document_id=? AND questionnaire_version=? AND chunk=?", (doc_id, version, chunk_no))
    for d in answer.get("data", []) or []:
        if d.get("kind") not in cfg["data_kinds"] or not isinstance(d.get("fields"), dict):
            continue
        quote = str(d.get("quote", ""))
        ok = D.quote_in(quote, chunk) and all(number_in(v, quote) for k, v in d["fields"].items() if k in NUMERIC)
        conn.execute("INSERT INTO datum (document_id, questionnaire_version, chunk, kind, fields, quote, verified) VALUES (?,?,?,?,?,?,?)",
                     (doc_id, version, chunk_no, d["kind"], json.dumps(d["fields"], ensure_ascii=False), quote, int(ok)))


NUMERIC = ("low", "high", "gaap", "adjusted", "amount_usd", "margin_points", "shares", "price", "volume")
_NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?")


def number_in(value: Any, quote: str) -> bool:
    """The number (or the same number in thousands, millions or billions, or as a percentage) is
    written in the quote, within 0.5 %. A null value needs no check."""
    if value is None:
        return True
    if not isinstance(value, (int, float)):
        return False
    written = []
    for m in _NUM.findall(quote):
        neg = m.startswith("(") and m.endswith(")")
        x = float(m.strip("()").replace(",", ""))
        written.append(-x if neg else x)
    candidates = [value, value / 1e3, value / 1e6, value / 1e9, value * 100, value * 1e4]
    return any(abs(abs(c) - abs(w)) <= max(0.005 * abs(w), 1e-9) for c in candidates for w in written)
