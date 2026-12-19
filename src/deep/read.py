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


def _valid_answer(answer: Any) -> bool:
    return (isinstance(answer, dict) and isinstance(answer.get("facts"), list) and isinstance(answer.get("data", []), list)
            and all(isinstance(item, dict) for name in ("facts", "data") for item in answer.get(name, [])))


def _record(conn, doc_id: str, version: str, chunk_no: int, *, key: str, content_key: str, status: str,
            attempt: int = 0, outcome: Optional[str] = None, received: Optional[int] = None,
            confirmed: Optional[int] = None, empty_reason: Optional[str] = None) -> None:
    upsert(conn, "reading", {"document_id": doc_id, "questionnaire_version": version, "chunk": chunk_no, "llm_key": key,
                             "status": status, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "content_key": content_key, "attempt": attempt, "outcome": outcome, "received": received,
                             "confirmed": confirmed, "empty_reason": empty_reason},
           ["document_id", "questionnaire_version", "chunk"])


def _outcome(received: int, confirmed: int, empty_reason: Optional[str], attempt: int) -> str:
    if confirmed:
        return "facts"
    if received:
        return "unsupported"                     # something came back but nothing survived the checks
    return "confirmed_empty" if attempt and empty_reason else "empty"


def _prompts(conn, doc, company: str, profile: Optional[Dict[str, Any]]):
    cfg = load()["reading"]
    chunks, scope = plan(conn, doc, profile=profile)
    system = prompt("read_system.md").replace("{max_facts}", str(cfg["max_facts_per_chunk"]))
    extra_q = (((profile or {}).get("reading") or {}).get("extra_questions") or {}).get(doc_kind(doc)) or []
    users = []
    for i, chunk in enumerate(chunks):
        note = f"Fragmento {i + 1} de {len(chunks)}. {scope}".strip()
        tmpl = _inject_extra_questions(prompt(questionnaire(doc)), extra_q)
        users.append(tmpl.format(section=doc["section"], company=company, filed=doc["filed_at"],
                                 period=doc["period_end"], items=doc["items"], scope=note, text=chunk))
    return chunks, system, users


def read_document(conn: sqlite3.Connection, doc_id: str, company: str,
                  profile: Optional[Dict[str, Any]] = None) -> Tuple[int, int]:
    """Reads what is missing of one document; returns (chunks done, chunks waiting for the LLM).

    A chunk already answered for the same prompt is never asked again, including one completed by a
    targeted re-read (`reread`). Each answer records what came back and what survived verification."""
    version = reading_version(profile)
    doc = conn.execute("SELECT * FROM document WHERE id=?", (doc_id,)).fetchone()
    chunks, system, users = _prompts(conn, doc, company, profile)
    done = waiting = 0
    for i, (chunk, user) in enumerate(zip(chunks, users)):
        stage = f"reading:{doc_id}:{i}"
        content_key = llm._key(stage, system, user)
        row = conn.execute("SELECT status, llm_key, content_key, attempt, outcome FROM reading "
                           "WHERE document_id=? AND questionnaire_version=? AND chunk=?", (doc_id, version, i)).fetchone()
        if row and row["status"] == "done" and content_key in (row["llm_key"], row["content_key"]):
            if row["outcome"] is None:
                _backfill_outcome(conn, doc_id, version, i)
            done += 1
            continue
        key, answer = llm.ask(conn, stage, system, user)
        if answer is None:
            waiting += 1
            _record(conn, doc_id, version, i, key=key, content_key=content_key, status="waiting")
            continue
        if not _valid_answer(answer):
            conn.execute("DELETE FROM llm_call WHERE key=?", (key,))
            conn.commit()
            raise ValueError(f"{stage}: respuesta de lectura inválida")
        received, confirmed = _store_facts(conn, doc_id, version, i, chunk, answer)
        _record(conn, doc_id, version, i, key=key, content_key=content_key, status="done",
                outcome=_outcome(received, confirmed, None, 0), received=received, confirmed=confirmed)
        done += 1
    for action in ("DELETE FROM reading", "UPDATE fact SET verified=0", "UPDATE datum SET verified=0"):
        conn.execute(f"{action} WHERE document_id=? AND questionnaire_version=? AND chunk>=?",
                     (doc_id, version, len(chunks)))
    conn.commit()
    return done, waiting


def _backfill_outcome(conn, doc_id: str, version: str, chunk_no: int) -> None:
    """Readings stored before outcomes were recorded: count what the chunk kept."""
    n = {t: conn.execute(f"SELECT COUNT(*), SUM(verified) FROM {t} WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                         (doc_id, version, chunk_no)).fetchone() for t in ("fact", "datum")}
    received = sum(int(r[0] or 0) for r in n.values())
    confirmed = sum(int(r[1] or 0) for r in n.values())
    conn.execute("UPDATE reading SET outcome=?, received=?, confirmed=? WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                 (_outcome(received, confirmed, None, 0), received, confirmed, doc_id, version, chunk_no))


def material_section(doc_id: str) -> bool:
    return doc_id.endswith(tuple(load()["reading"]["material_sections"]))


def status(conn: sqlite3.Connection, doc_ids: List[str], profile: Optional[Dict[str, Any]] = None,
           extra_attempts: int = 0) -> Dict[str, Any]:
    """What the reading of a set of documents received and confirmed, by filing, section and chunk.

    `unsupported` lists the material sections with nothing verified that a targeted re-read may still fix;
    `exhausted` those for which the configured re-reads were spent; `confirmed_empty` the sections whose
    re-read confirmed, with a reason, that they hold nothing relevant."""
    version = reading_version(profile)
    limit = int(load()["llm"]["max_validation_retries"]) + int(extra_attempts)
    docs: Dict[str, Any] = {}
    for d in doc_ids:
        rows = conn.execute("SELECT chunk, status, attempt, outcome, received, confirmed, empty_reason FROM reading "
                            "WHERE document_id=? AND questionnaire_version=? ORDER BY chunk", (d, version)).fetchall()
        meta = conn.execute("SELECT form, section, accession, filed_at, url FROM document WHERE id=?", (d,)).fetchone()
        chunks = [dict(r) for r in rows]
        docs[d] = {"form": meta["form"] if meta else None, "section": meta["section"] if meta else None,
                   "accession": meta["accession"] if meta else None, "filed_at": meta["filed_at"] if meta else None,
                   "material": material_section(d), "chunks": chunks,
                   "received": sum(int(c["received"] or 0) for c in chunks),
                   "confirmed": sum(int(c["confirmed"] or 0) for c in chunks),
                   "pending": sum(1 for c in chunks if c["status"] != "done")}
    total_confirmed = sum(x["confirmed"] for x in docs.values())
    unsupported, exhausted, confirmed_empty = [], [], []
    for d, x in docs.items():
        if x["pending"] or x["confirmed"] or not x["chunks"]:
            continue
        if all(c["outcome"] == "confirmed_empty" for c in x["chunks"]):
            confirmed_empty.append(d)
            continue
        if not (x["material"] or total_confirmed == 0):
            continue
        if min(int(c["attempt"] or 0) for c in x["chunks"]) >= limit:
            exhausted.append(d)
        else:
            unsupported.append(d)
    return {"version": version, "documents": docs, "confirmed": total_confirmed, "unsupported": unsupported,
            "exhausted": exhausted, "confirmed_empty": confirmed_empty, "limit": limit}


def reread(conn: sqlite3.Connection, doc_id: str, company: str, profile: Optional[Dict[str, Any]] = None,
           why: str = "", extra_attempts: int = 0) -> Tuple[int, int]:
    """Targeted re-read of the chunks of one document that came back without anything verified.

    The request carries extraction instructions and the table headers of the chunk, and a key of its own
    (content, reading version with language and profile, attempt). Chunks with verified facts are never
    asked again; earlier answers and their citations are kept, so a failed retry cannot undo them."""
    version = reading_version(profile)
    limit = int(load()["llm"]["max_validation_retries"]) + int(extra_attempts)
    doc = conn.execute("SELECT * FROM document WHERE id=?", (doc_id,)).fetchone()
    chunks, system, users = _prompts(conn, doc, company, profile)
    done = waiting = 0
    for i, (chunk, user) in enumerate(zip(chunks, users)):
        row = conn.execute("SELECT * FROM reading WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                           (doc_id, version, i)).fetchone()
        if not row or row["status"] != "done" or row["outcome"] in ("facts", "confirmed_empty") \
                or int(row["attempt"] or 0) >= limit:
            continue
        attempt = int(row["attempt"] or 0) + 1
        table = "; ".join(D.table_context(chunk)) or "ninguno"
        targeted = prompt(load()["reading"]["targeted_prompt"]).format(
            version=version, attempt=attempt, form=doc["form"], section=doc["section"], company=company,
            filed=doc["filed_at"], period=doc["period_end"], why=why or doc_id, table_context=table, questionnaire=user)
        key, answer = llm.ask(conn, f"reading:{doc_id}:{i}:targeted{attempt}", system, targeted)
        if answer is None:
            waiting += 1
            continue
        if not _valid_answer(answer):
            conn.execute("DELETE FROM llm_call WHERE key=?", (key,))
            conn.execute("UPDATE reading SET attempt=?, outcome='invalid' WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                         (attempt, doc_id, version, i))
            conn.commit()
            continue
        received, confirmed = _store_facts(conn, doc_id, version, i, chunk, answer, keep_previous=True)
        reason = str(answer.get("empty_reason") or "").strip() or None
        _record(conn, doc_id, version, i, key=key, content_key=row["content_key"] or row["llm_key"], status="done",
                attempt=attempt, outcome=_outcome(received, confirmed, reason, attempt), received=received,
                confirmed=confirmed, empty_reason=reason if not confirmed else None)
        done += 1
    conn.commit()
    return done, waiting


def supported_percentages(statement: str, quote: str) -> bool:
    return all(number_in(float(x.replace(",", ".")) / 100, quote, "ratio")
               for x in re.findall(r"(\d+(?:[.,]\d+)?)\s*%", statement))


def _store_facts(conn: sqlite3.Connection, doc_id: str, version: str, chunk_no: int, chunk: str, answer: Dict,
                 keep_previous: bool = False) -> Tuple[int, int]:
    """Stores the facts and data of one answer; returns (received, verified). A targeted re-read keeps
    the rows of earlier answers (`keep_previous`) so their identifiers and citations stay valid."""
    from src.contracts import normalize_fact_topic, normalize_fact_type

    cfg = load()["reading"]
    if not keep_previous:
        for table in ("fact", "datum"):
            # Keep primary keys stable for references from earlier analyses.
            conn.execute(f"UPDATE {table} SET verified=0 WHERE document_id=? AND questionnaire_version=? AND chunk=?",
                         (doc_id, version, chunk_no))
    received = confirmed = 0
    for f in answer.get("facts", []):
        received += 1
        quote = str(f.get("quote", ""))
        ft_norm = normalize_fact_type(f.get("type"), default="inference")
        ftype = ft_norm if ft_norm in cfg["fact_types"] else "inference"
        tp_norm = normalize_fact_topic(f.get("topic"), default="other")
        topic = tp_norm if tp_norm in cfg["topics"] else "other"
        statement = str(f.get("statement") or "").strip()
        ok = bool(statement) and D.quote_in(quote, chunk) and supported_percentages(statement, quote)
        ctx = D.quote_context(quote, chunk) if ok else {"heading": None, "excerpt": None}
        conn.execute("INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified, "
                     "heading, excerpt) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (doc_id, version, chunk_no, topic, ftype, statement, quote, int(ok), ctx["heading"], ctx["excerpt"]))
        confirmed += int(ok)
    for d in answer.get("data", []) or []:
        received += 1
        if d.get("kind") not in cfg["data_kinds"] or not isinstance(d.get("fields"), dict):
            continue
        quote = str(d.get("quote", ""))
        ok = D.quote_in(quote, chunk) and valid_fields(d["kind"], d["fields"], quote)
        ctx = D.quote_context(quote, chunk) if ok else {"heading": None, "excerpt": None}
        conn.execute("INSERT INTO datum (document_id, questionnaire_version, chunk, kind, fields, quote, verified, heading, excerpt) "
                     "VALUES (?,?,?,?,?,?,?,?,?)",
                     (doc_id, version, chunk_no, d["kind"], json.dumps(d["fields"], ensure_ascii=False), quote, int(ok),
                      ctx["heading"], ctx["excerpt"]))
        confirmed += int(ok)
    return received, confirmed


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
