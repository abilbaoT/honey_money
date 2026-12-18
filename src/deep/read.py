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
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.db import resolve_path, upsert
from src.deep import documents as D
from src.deep import llm
from src.deep.collect import text_of
from src.deep.config import load, prompt


def doc_kind(doc: sqlite3.Row) -> str:
    form = doc["form"].removesuffix("/A")
    if form == "8-K":
        return "8-K:2.02" if doc["section"] in ("EX99", "GUIDE") else "8-K"
    return form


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
    from src import i18n
    base = str(load()["reading"]["questionnaire_version"])
    if i18n.active_lang() == "en":
        base += ":en"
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
        # Text-change signals ignore numbers and small edits. Readers must still see them.
        old_lines = set(text_of(conn, doc["prior_id"]).splitlines())
        keep = [line for line in text.splitlines() if line not in old_lines]
        return D.chunks(keep, max_chars), "Solo se te pasan las líneas nuevas o cambiadas respecto al documento del año anterior."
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
        note = f"Fragmento {i + 1} de {len(chunks)}. {scope}".strip()
        tmpl = _inject_extra_questions(prompt(questionnaire(doc)), extra_q)
        user = tmpl.format(section=doc["section"], company=company, filed=doc["filed_at"],
                           period=doc["period_end"], items=doc["items"], scope=note, text=chunk)
        stage = f"reading:{doc_id}:{i}"
        row = conn.execute("SELECT status,llm_key FROM reading WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                           (doc_id, version, i)).fetchone()
        if row and row["status"] == "done" and row["llm_key"] == llm._key(stage, system, user):
            done += 1
            continue
        key, answer = llm.ask(conn, stage, system, user)
        status = "waiting" if answer is None else "done"
        if answer is not None:
            if not isinstance(answer.get("facts"), list) or not isinstance(answer.get("data", []), list) or not all(
                isinstance(item, dict) for name in ("facts", "data") for item in answer.get(name, [])
            ):
                conn.execute("DELETE FROM llm_call WHERE key=?", (key,))
                conn.commit()
                raise ValueError(f"{stage}: respuesta de lectura inválida")
            _store_facts(conn, doc_id, version, i, chunk, answer)
            done += 1
        else:
            waiting += 1
        upsert(conn, "reading", {"document_id": doc_id, "questionnaire_version": version, "chunk": i, "llm_key": key,
                                 "status": status, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
               ["document_id", "questionnaire_version", "chunk"])
    for action in ("DELETE FROM reading", "UPDATE fact SET verified=0", "UPDATE datum SET verified=0"):
        conn.execute(f"{action} WHERE document_id=? AND questionnaire_version=? AND chunk>=?",
                     (doc_id, version, len(chunks)))
    conn.commit()
    return done, waiting


def supported_percentages(statement: str, quote: str) -> bool:
    return all(number_in(float(x.replace(",", ".")) / 100, quote, "ratio")
               for x in re.findall(r"(\d+(?:[.,]\d+)?)\s*%", statement))


def _store_facts(conn: sqlite3.Connection, doc_id: str, version: str, chunk_no: int, chunk: str, answer: Dict) -> None:
    from src.contracts import normalize_fact_topic, normalize_fact_type

    cfg = load()["reading"]
    for table in ("fact", "datum"):
        # Keep primary keys stable for references from earlier analyses.
        conn.execute(f"UPDATE {table} SET verified=0 WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                     (doc_id, version, chunk_no))
    for f in answer.get("facts", []):
        quote = str(f.get("quote", ""))
        ft_norm = normalize_fact_type(f.get("type"), default="inference")
        ftype = ft_norm if ft_norm in cfg["fact_types"] else "inference"
        tp_norm = normalize_fact_topic(f.get("topic"), default="other")
        topic = tp_norm if tp_norm in cfg["topics"] else "other"
        statement = str(f.get("statement") or "").strip()
        ok = bool(statement) and D.quote_in(quote, chunk) and supported_percentages(statement, quote)
        conn.execute("INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (doc_id, version, chunk_no, topic, ftype, statement, quote, int(ok)))
    for d in answer.get("data", []) or []:
        if d.get("kind") not in cfg["data_kinds"] or not isinstance(d.get("fields"), dict):
            continue
        quote = str(d.get("quote", ""))
        ok = D.quote_in(quote, chunk) and valid_fields(d["kind"], d["fields"], quote)
        conn.execute("INSERT INTO datum (document_id, questionnaire_version, chunk, kind, fields, quote, verified) VALUES (?,?,?,?,?,?,?)",
                     (doc_id, version, chunk_no, d["kind"], json.dumps(d["fields"], ensure_ascii=False), quote, int(ok)))


NUMERIC = ("low", "high", "gaap", "adjusted", "amount_usd", "margin_points", "shares", "price", "volume")
_NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?(?:\s*\))?")
_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "k": 1e3, "m": 1e6, "b": 1e9, "bn": 1e9,
          "%": .01, "percent": .01, "percentage points": .01, "bps": .0001, "basis points": .0001}
_UNIT = re.compile(r"\s*(%|(?:thousand|million|billion|k|m|b|bn|percent|percentage points|bps|basis points)\b)", re.I)


def valid_fields(kind: str, fields: dict, quote: str) -> bool:
    if not fields:
        return False
    if kind in ("guidance", "adjusted_eps"):
        if type(fields.get("fiscal_year")) is not int or not 1 <= fields["fiscal_year"] <= 9999:
            return False
        if type(fields.get("fiscal_quarter")) is not int or fields["fiscal_quarter"] not in range(5):
            return False
        if kind == "guidance" and (fields.get("metric") not in ("revenue", "eps_gaap") or fields.get("low") is None):
            return False
        if kind == "adjusted_eps" and (fields.get("gaap") is None or fields.get("adjusted") is None):
            return False
    if fields.get("period_end") is not None:
        try:
            date.fromisoformat(str(fields["period_end"]))
        except ValueError:
            return False
    if kind == "date":
        when = str(fields.get("date") or "")
        try:
            date.fromisoformat(when + "-01" if len(when) == 7 else when)
        except ValueError:
            return False
        return bool(fields.get("event") and when[:4] in quote)
    if "months" in fields and (type(fields["months"]) is not int or fields["months"] <= 0):
        return False
    for k in NUMERIC:
        unit = ("ratio" if k in ("margin_points", "price", "volume") else
                "usd" if k == "amount_usd" or (k in ("low", "high") and fields.get("metric") == "revenue")
                else "shares" if k == "shares" else "eps")
        if not number_in(fields.get(k), quote, unit):
            return False
    return True


def number_in(value: Any, quote: str, unit: str = "") -> bool:
    """Match the written scale, including ranges such as "$6 to $7 billion"."""
    if value is None:
        return True
    if type(value) not in (int, float):
        return False
    header = re.search(r"\bin\s+(thousand|million|billion)s\b", quote, re.I) if unit == "usd" else None
    for match in _NUM.finditer(quote):
        raw = match.group()
        if raw.startswith("-") and match.start() and quote[match.start() - 1].isdigit():
            raw = raw[1:]
        x = float(raw.strip("()").replace(",", ""))
        if raw.startswith("(") and raw.endswith(")"):
            x = -x
        tail = re.sub(r"^\s*(?:to|and|[-–—])\s*\$?\s*[\d,.]+", "", quote[match.end():], flags=re.I)
        suffix = _UNIT.match(tail)
        scale = _SCALE[suffix[1].lower()] if suffix else 1
        if unit == "ratio" and scale >= 1 or unit in ("usd", "shares", "eps") and scale < 1:
            continue
        if unit == "eps" and scale != 1:
            continue
        if unit == "usd":
            prefix = quote[:match.start()]
            if not suffix and header and header.end() <= match.start():
                scale = _SCALE[header[1].lower()]
            if match.group().startswith("-") and not raw.startswith("-"):
                prefix += "-"
            if not (re.search(r"(?:\$|\busd\b)\s*(?:[\d,.]+\s*(?:to|and|[-–—])\s*)?$", prefix, re.I)
                    or re.match(r"\s*(?:(?:thousand|million|billion)\s+)?(?:usd|dollars?)\b", tail, re.I)):
                continue
        if unit == "shares" and not re.search(r"\bshares?\b", quote, re.I):
            continue
        written = x * scale
        if unit == "ratio":
            written = abs(written) if value >= 0 else -abs(written)
        if abs(value - written) <= max(.005 * abs(written), 1e-9):
            return True
    return False
