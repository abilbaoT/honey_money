"""The LLM as DEEP sees it: a JSON answer to a (system, user) prompt, asked at most once.

Every answer is kept in the `llm_call` table under the hash of its stage and prompt, so the same
prompt is never asked twice: a run without new documents spends no tokens.

Modes (chosen in Ajustes; else environment variable DEEP_LLM_BACKEND; else config/deep.json):
- skill: the prompt is written to data/deep/queue/<key>.request.json and the run goes on with what
         it can; the coding assistant of the user's subscription (src/deep/agent.py, project skill
         `deep-llm`) writes <key>.response.json; the next run picks it up. There is no paid API.
- none:  no LLM at all. DEEP stops after the Python figures with a basic sheet (src/deep/run.basic_sheet).
"""
import hashlib
import json
import os
import re
import sqlite3
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Optional

from src.db import upsert
from src.deep.config import load
from src.screening.config.settings import settings


requested: ContextVar[Optional[set[Path]]] = ContextVar("requested", default=None)
analysis_scope: ContextVar[str] = ContextVar("analysis_scope", default="")


class Unavailable(RuntimeError):
    """No LLM can answer (mode without LLM): the company stays at its stage and the next one goes on."""


def env_or_config_backend() -> str:
    cfg = load()["llm"]
    return os.getenv(cfg["backend_env"], cfg["default_backend"]).strip().lower()


def _stored_mode(conn: Optional[sqlite3.Connection] = None) -> Optional[str]:
    """Reads `deep_llm_mode` from `conn` when provided, else from user_settings.stored()."""
    if conn is not None:
        try:
            row = conn.execute("SELECT value FROM user_setting WHERE key='deep_llm_mode'").fetchone()
            return json.loads(row["value"]) if row else None
        except sqlite3.Error:
            return None
    from src import user_settings
    return user_settings.stored().get("deep_llm_mode")


def backend(conn: Optional[sqlite3.Connection] = None) -> str:
    """Single source of truth for the LLM backend: 'skill' or 'none'.
    Priority: user_setting.deep_llm_mode > DEEP_LLM_BACKEND env > config/deep.json."""
    chosen = _stored_mode(conn) or env_or_config_backend()
    return chosen if chosen in ("skill", "none") else "skill"


def mode(conn: Optional[sqlite3.Connection] = None) -> str:
    """Canonical execution mode stored in SQLite: 'llm' or 'mechanical'."""
    b = backend() if conn is None else backend(conn)
    return "llm" if b == "skill" else "mechanical"


def is_llm_enabled(conn: Optional[sqlite3.Connection] = None) -> bool:
    """True when the configuration allows invoking the LLM assistant."""
    return (backend() if conn is None else backend(conn)) == "skill"


def mode_label(mode_name: Optional[str]) -> str:
    from src import i18n

    if mode_name == "mechanical":
        return i18n.choose("Mecánico (sin LLM)", "Mechanical (no LLM)")
    return i18n.choose("Con LLM", "With LLM")


def queue_dir() -> Path:
    return settings.DATA_DIR / "deep" / "queue"


def _key(stage: str, system: str, user: str) -> str:
    return hashlib.sha256(f"{stage}\n{system}\n{user}".encode("utf-8")).hexdigest()[:32]


def parse_json(text: str) -> Dict[str, Any]:
    """The JSON object of an answer (tolerates code fences and text around it)."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        i, j = t.find("{"), t.rfind("}")
        if i < 0 or j <= i:
            raise
        obj = json.loads(t[i:j + 1])
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    json.dumps(obj, allow_nan=False)
    return obj


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cached(conn: sqlite3.Connection, key: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT response FROM llm_call WHERE key=?", (key,)).fetchone()
    if row:
        try:
            return parse_json(row["response"])
        except (ValueError, TypeError, AttributeError):
            conn.execute("DELETE FROM llm_call WHERE key=?", (key,))
            conn.commit()
    return None


def ask(conn: sqlite3.Connection, stage: str, system: str, user: str) -> tuple:
    """(key, answer); answer is None while the skill has not answered yet.
    In mechanical mode (no LLM), never reads cached LLM answers and never touches the queue."""
    if not is_llm_enabled(conn):
        from src import i18n
        raise Unavailable(i18n.choose(
            "modo mecánico (sin LLM) elegido en Ajustes",
            "mechanical mode (no LLM) selected in Settings",
        ))
    if analysis_scope.get() and not stage.startswith(("reading:", "news:")):
        stage = f"{stage}:{analysis_scope.get()}"
    key = _key(stage, system, user)
    hit = cached(conn, key)
    if hit is not None:
        return key, hit
    cpt = load()["reading"]["chars_per_token"]
    q = queue_dir()
    req, resp = q / f"{key}.request.json", q / f"{key}.response.json"
    payload = {"key": key, "stage": stage, "system": system, "user": user}
    try:
        existing = json.loads(req.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        existing = None
    matches = isinstance(existing, dict) and all(existing.get(k) == v for k, v in payload.items())
    if matches and resp.is_file():
        try:
            text = resp.read_text(encoding="utf-8-sig")
            answer = parse_json(text)
        except (FileNotFoundError, ValueError):
            resp.unlink(missing_ok=True)
        else:
            _store(conn, key, stage, "skill", "agent", "skill", len(system + user) // cpt, len(text) // cpt, None, answer)
            req.unlink(missing_ok=True)
            resp.unlink(missing_ok=True)
            return key, answer
    if not matches:
        q.mkdir(parents=True, exist_ok=True)
        resp.unlink(missing_ok=True)
        with NamedTemporaryFile("w", dir=q, encoding="utf-8", delete=False) as tmp:
            json.dump(dict(payload, created_at=_now(), pid=os.getpid()), tmp, ensure_ascii=False, indent=1)
        Path(tmp.name).replace(req)
    active = requested.get()
    if active is not None:
        active.add(req)
    return key, None


def _store(conn, key, stage, backend_name, provider, model, tin, tout, seconds, answer) -> None:
    upsert(conn, "llm_call", {"key": key, "stage": stage, "backend": backend_name, "provider": provider,
                              "model": model, "tokens_in": tin, "tokens_out": tout, "seconds": seconds,
                              "created_at": _now(), "response": json.dumps(answer, ensure_ascii=False)}, ["key"])
    conn.commit()


def pending() -> int:
    """Requests no assistant has answered yet (answered ones wait for the next run: `answered()`)."""
    q = queue_dir()
    if not q.is_dir():
        return 0
    return sum(1 for p in q.glob("*.request.json")
               if not p.with_name(p.name.replace(".request.json", ".response.json")).is_file())


def answered() -> int:
    """Answers the skill has written that no DEEP run has picked up yet."""
    q = queue_dir()
    return len(list(q.glob("*.response.json"))) if q.is_dir() else 0


def prune_orphan_queue_files(
    conn: Optional[sqlite3.Connection] = None,
    drop_request_names: Optional[set] = None,
) -> Dict[str, int]:
    """Deletes stale/orphan queue files:
    - `.response.json` whose `.request.json` no longer exists (leftovers already superseded or tiny failures),
    - `.request.json` / `.response.json` whose `key` is already cached in `llm_call`,
    - optional explicit `.request.json` names produced by a cancelled job.
    """
    q = queue_dir()
    if not q.is_dir():
        return {"removed_requests": 0, "removed_responses": 0}
    rem_req = 0
    rem_resp = 0
    req_keys = {p.name.replace(".request.json", "") for p in q.glob("*.request.json")}
    cached_keys = set()
    if conn is not None:
        all_keys = req_keys | {p.name.replace(".response.json", "") for p in q.glob("*.response.json")}
        if all_keys:
            marks = ",".join("?" for _ in all_keys)
            try:
                rows = conn.execute(f"SELECT key FROM llm_call WHERE key IN ({marks})", tuple(all_keys)).fetchall()
                cached_keys = {str(r["key"]) for r in rows}
            except sqlite3.Error:
                cached_keys = set()

    for p in list(q.glob("*.response.json")):
        key = p.name.replace(".response.json", "")
        if key not in req_keys or key in cached_keys:
            try:
                p.unlink(missing_ok=True)
                rem_resp += 1
            except OSError:
                pass

    for p in list(q.glob("*.request.json")):
        key = p.name.replace(".request.json", "")
        if key in cached_keys or (drop_request_names and p.name in drop_request_names):
            try:
                p.unlink(missing_ok=True)
                rem_req += 1
                resp = q / f"{key}.response.json"
                if resp.is_file():
                    resp.unlink(missing_ok=True)
                    rem_resp += 1
            except OSError:
                pass

    return {"removed_requests": rem_req, "removed_responses": rem_resp}
