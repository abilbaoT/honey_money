"""SQLite-backed background job manager for launching federales engines from the UI.

Guarantees enforced with SQLite (`background_task` + `idx_bg_task_active_scope`):
- Two running tasks on the exact same `scope_key` (e.g. same `(CIK, strategy_id)`) are
  physically rejected by the database (`TaskConflictError`).
- Full logs live in `background_task` (shown only in `/jobs`), while pages show a compact banner.
- Cancellation kills the full process tree on Windows (`taskkill /F /T /PID`) and closes stdout
  immediately so a cancelled task never hangs waiting forever.
- When a DEEP task finishes, `result_url` points directly to the finished analysis to read it.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from typing import Any, Deque, Dict, List, Optional
import uuid

from src import i18n
from src.db import connect, db_path
from src.paths import app_home_dir


REPO_ROOT = app_home_dir()


class TaskConflictError(RuntimeError):
    """Raised when SQLite rejects a second concurrent task on the same scope_key."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hhmmss(iso_ts: Optional[str]) -> str:
    if not iso_ts:
        return ""
    if "T" in iso_ts:
        try:
            dt = datetime.fromisoformat(iso_ts).astimezone()
            return dt.strftime("%H:%M:%S")
        except Exception:
            return iso_ts[11:19]
    return str(iso_ts)


def _pid_alive(pid: Optional[int]) -> bool:
    """Whether `pid` is still a running task of ours. Tasks are Python processes: a PID the system has
    since given to another program (frequent on Windows after a restart) is not a live task."""
    if not pid or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            return False
        for line in (res.stdout or "").splitlines():
            fields = [f.strip('"') for f in line.split('","')]
            if len(fields) > 1 and fields[1].strip('"') == str(pid):
                return fields[0].strip('"').lower().startswith("python")
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.is_file():
        try:
            return b"python" in cmdline.read_bytes().lower()
        except OSError:
            return True
    return True


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminates the subprocess and all its children (critical on Windows when agent.py spawns an assistant)."""
    pid = proc.pid
    if os.name == "nt" and pid:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except Exception:
        pass


def _extract_error_summary(logs: List[str]) -> str:
    """Returns the last meaningful error line from a failed job's log output."""
    for raw in reversed(logs or []):
        line = str(raw or "").strip()
        if not line:
            continue
        if line.startswith("---") or line.startswith("Traceback") or line.startswith('File "'):
            continue
        if len(line) > 220:
            return line[:217] + "…"
        return line
    return ""


@dataclass
class Job:
    id: str
    action: str
    scope_key: str
    label: str
    command_preview: str
    cik: Optional[str] = None
    strategy_id: Optional[str] = None
    ticker: str = ""
    status: str = "running"  # running | done | error | cancelled
    started_at: str = ""
    finished_at: Optional[str] = None
    return_code: Optional[int] = None
    result_url: str = ""
    logs: Deque[str] = field(default_factory=lambda: deque(maxlen=400))
    _proc: Optional[subprocess.Popen] = field(default=None, repr=False)
    _pre_queue_reqs: set = field(default_factory=set, repr=False)
    _worker_pid: Optional[int] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "scope_key": self.scope_key,
            "cik": self.cik,
            "strategy_id": self.strategy_id,
            "ticker": self.ticker,
            "label": self.label,
            "command_preview": self.command_preview,
            "status": self.status,
            "started_at": _hhmmss(self.started_at),
            "finished_at": _hhmmss(self.finished_at) if self.finished_at else None,
            "return_code": self.return_code,
            "result_url": self.result_url,
            "logs": list(self.logs),
            "error_summary": _extract_error_summary(list(self.logs)) if self.status == "error" else "",
        }


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, Job] = {}
        self._order: List[str] = []
        self._cleaned_stale = False

    def _cleanup_orphans_once(self) -> None:
        if self._cleaned_stale:
            return
        self._cleaned_stale = True
        if not db_path().is_file():
            return
        try:
            conn = connect()
            try:
                rows = conn.execute(
                    "SELECT id, pid FROM background_task WHERE status = 'running'"
                ).fetchall()
                for r in rows:
                    if not _pid_alive(r["pid"]):
                        conn.execute(
                            "UPDATE background_task SET status='error', finished_at=?, "
                            "log_text = log_text || '\n--- Proceso interrumpido anteriormente ---' WHERE id=?",
                            (_now_iso(), r["id"]),
                        )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    def _resolve_result_url(self, job: Job) -> str:
        """Resolves the best link to open when a task finishes (e.g. direct link to read DEEP analysis)."""
        if job.status != "done":
            return ""
        if job.action in ("deep_single", "deep_review", "deep_resume"):
            try:
                conn = connect()
                try:
                    from src.deep.current import current_analysis
                    if job.cik and job.strategy_id:
                        row = current_analysis(conn, job.cik, job.strategy_id)
                        if row:
                            return f"/deep/{row['id']}"
                    if job.ticker:
                        r = conn.execute(
                            "SELECT a.id FROM analysis a JOIN company c ON c.cik = a.cik "
                            "WHERE UPPER(c.ticker) = ? AND a.stage = 'done' ORDER BY a.id DESC LIMIT 1",
                            (job.ticker.upper(),),
                        ).fetchone()
                        if r:
                            return f"/deep/{r['id']}"
                    r = conn.execute("SELECT id FROM analysis WHERE stage = 'done' ORDER BY id DESC LIMIT 1").fetchone()
                    if r:
                        return f"/deep/{r['id']}"
                finally:
                    conn.close()
            except Exception:
                return "/deep"
        if job.action == "deep_reconcile":
            return job.result_url or "/deep"
        if job.action == "technical":
            if job.ticker and job.strategy_id:
                return f"/technical?ticker={job.ticker}&strategy={job.strategy_id}"
            if job.ticker:
                return f"/technical?ticker={job.ticker}"
            return "/technical"
        if job.action in ("macro", "update_full", "update_fast"):
            return "/macro" if job.action == "macro" else "/"
        if job.action == "fast_run":
            return "/fast"
        return job.result_url

    def start(
        self,
        action: str,
        label: str,
        cli_args: List[str],
        scope_key: Optional[str] = None,
        cik: Optional[str] = None,
        strategy_id: Optional[str] = None,
        ticker: str = "",
        result_url: str = "",
    ) -> Job:
        self._cleanup_orphans_once()
        job_id = uuid.uuid4().hex[:8]
        preview = "honey_money " + " ".join(cli_args)
        scope = scope_key or f"action:{action}"
        started = _now_iso()

        # Acquire hard SQLite lock via unique partial index `idx_bg_task_active_scope`
        conn = connect()
        try:
            if cik:
                from src import state as _st
                _st.ensure_company(conn, cik, ticker or cik)
            conn.execute(
                "INSERT INTO background_task "
                "(id, action, scope_key, cik, strategy_id, ticker, label, command_preview, status, result_url, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                (job_id, action, scope, cik, strategy_id, ticker.upper(), label, preview, result_url, started),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            active = conn.execute(
                "SELECT label, started_at FROM background_task WHERE scope_key = ? AND status = 'running' LIMIT 1",
                (scope,),
            ).fetchone()
            existing_lbl = active["label"] if active else label
            raise TaskConflictError(
                i18n.choose(
                    f"Ya hay una tarea en curso ({existing_lbl}). Espera a que termine o cancélala en el Centro de tareas.",
                    f"A task is already running ({existing_lbl}). Wait for it to finish or cancel it in the Task center.",
                )
            ) from None
        finally:
            conn.close()

        try:
            from src.deep import llm as _deep_llm
            _qd = _deep_llm.queue_dir()
            pre_reqs = {p.name for p in _qd.glob("*.request.json")} if _qd.is_dir() else set()
        except Exception:
            pre_reqs = set()

        job = Job(
            id=job_id,
            action=action,
            scope_key=scope,
            cik=cik,
            strategy_id=strategy_id,
            ticker=ticker.upper(),
            label=label,
            command_preview=preview,
            status="running",
            started_at=started,
            result_url=result_url,
            _pre_queue_reqs=pre_reqs,
        )
        with self._lock:
            self._jobs[job_id] = job
            self._order.insert(0, job_id)
            if len(self._order) > 30:
                old_id = self._order.pop()
                self._jobs.pop(old_id, None)

        thread = threading.Thread(target=self._run_worker, args=(job, cli_args), daemon=True)
        thread.start()
        return job

    def _cleanup_queue_files(self, job: Job, drop_new_requests: bool = False) -> None:
        """Prunes orphan `.response.json` files and (on cancellation) pending requests created by this job."""
        if not db_path().is_file():
            return
        try:
            from src.deep import llm as _deep_llm
            qd = _deep_llm.queue_dir()
            drop_set = None
            if drop_new_requests and job._worker_pid and qd.is_dir():
                drop_set = set()
                for path in qd.glob("*.request.json"):
                    if path.name in job._pre_queue_reqs:
                        continue
                    try:
                        item = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(item, dict) and item.get("pid") == job._worker_pid:
                            drop_set.add(path.name)
                    except (OSError, ValueError):
                        continue
            conn = connect()
            try:
                _deep_llm.prune_orphan_queue_files(conn, drop_request_names=drop_set)
            finally:
                conn.close()
        except Exception:
            pass

    def _persist_job(self, job: Job, pid: Optional[int] = None) -> None:
        try:
            conn = connect()
            try:
                log_str = "\n".join(list(job.logs)[-250:])
                conn.execute(
                    "UPDATE background_task SET status=?, pid=COALESCE(?, pid), return_code=?, "
                    "log_text=?, result_url=?, finished_at=? WHERE id=?",
                    (job.status, pid, job.return_code, log_str, job.result_url, job.finished_at, job.id),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    def _run_worker(self, job: Job, cli_args: List[str]) -> None:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["HONEY_MONEY_LANG"] = i18n.active_lang()
        code = "import sys; from src.cli import main; raise SystemExit(main(sys.argv[1:]))"
        cmd = [sys.executable, "-c", code, *cli_args]
        popen_kwargs: Dict[str, Any] = {
            "cwd": str(REPO_ROOT),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
            with self._lock:
                job._proc = proc
                job._worker_pid = proc.pid
                cancelled = job.status == "cancelled"
            if cancelled:
                _kill_process_tree(proc)
            self._persist_job(job, pid=proc.pid)

            assert proc.stdout is not None
            line_counter = 0
            try:
                for line in proc.stdout:
                    with self._lock:
                        if job.status == "cancelled":
                            break
                        job.logs.append(line.rstrip("\r\n"))
                    line_counter += 1
                    if line_counter % 8 == 0:
                        self._persist_job(job)
            except (ValueError, OSError):
                # stdout closed by cancel()
                pass

            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(proc)
                    rc = -1

            with self._lock:
                job.return_code = rc
                if job.status == "running":
                    job.status = "done" if rc == 0 else "error"
                if not job.finished_at:
                    job.finished_at = _now_iso()
                job._proc = None
            if job.status == "done":
                job.result_url = self._resolve_result_url(job)
            self._cleanup_queue_files(job, drop_new_requests=(job.status == "cancelled"))
            self._persist_job(job)
        except Exception as exc:
            with self._lock:
                job.logs.append(f"ERROR al lanzar proceso: {exc}")
                if job.status == "running":
                    job.status = "error"
                job.return_code = -1
                job.finished_at = _now_iso()
                job._proc = None
            self._persist_job(job)

    def cancel(self, job_id: str) -> bool:
        self._cleanup_orphans_once()
        proc_to_kill = None
        job_obj = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status == "running":
                job.status = "cancelled"
                job.finished_at = _now_iso()
                job.logs.append("--- Tarea cancelada ---")
                proc_to_kill = job._proc
                job._proc = None
                job_obj = job

        if proc_to_kill is not None:
            _kill_process_tree(proc_to_kill)

        if job_obj is not None:
            self._cleanup_queue_files(job_obj, drop_new_requests=True)
            self._persist_job(job_obj)
            return True

        # Fallback: cancel an orphan running row in SQLite (e.g. after server reload)
        try:
            conn = connect()
            try:
                row = conn.execute(
                    "SELECT id, pid, status FROM background_task WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if row and row["status"] == "running":
                    if row["pid"] and os.name == "nt":
                        try:
                            subprocess.run(
                                ["taskkill", "/F", "/T", "/PID", str(row["pid"])],
                                capture_output=True,
                                timeout=5,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            )
                        except Exception:
                            pass
                    conn.execute(
                        "UPDATE background_task SET status='cancelled', finished_at=?, "
                        "log_text = log_text || '\n--- Tarea cancelada ---' WHERE id=?",
                        (_now_iso(), job_id),
                    )
                    conn.commit()
                    return True
            finally:
                conn.close()
        except Exception:
            pass
        return False

    def _db_rows(self, limit: int = 25) -> List[Dict[str, Any]]:
        if not db_path().is_file():
            return []
        try:
            conn = connect()
            try:
                # Running tasks are always listed, however old, so they can be seen and cancelled.
                rows = conn.execute(
                    "SELECT * FROM background_task WHERE status = 'running' "
                    "UNION ALL SELECT * FROM (SELECT * FROM background_task WHERE status != 'running' "
                    "ORDER BY started_at DESC LIMIT ?) "
                    "ORDER BY started_at DESC",
                    (limit,),
                ).fetchall()
                out_rows = []
                for r in rows:
                    log_lines = (r["log_text"] or "").splitlines() if r["log_text"] else []
                    out_rows.append({
                        "id": r["id"],
                        "action": r["action"],
                        "scope_key": r["scope_key"],
                        "cik": r["cik"],
                        "strategy_id": r["strategy_id"],
                        "ticker": r["ticker"] or "",
                        "label": r["label"],
                        "command_preview": r["command_preview"] or "",
                        "status": r["status"],
                        "started_at": _hhmmss(r["started_at"]),
                        "finished_at": _hhmmss(r["finished_at"]) if r["finished_at"] else None,
                        "return_code": r["return_code"],
                        "result_url": r["result_url"] or "",
                        "logs": log_lines,
                        "error_summary": _extract_error_summary(log_lines) if r["status"] == "error" else "",
                    })
                return out_rows
            finally:
                conn.close()
        except Exception:
            return []

    def list_jobs(self) -> List[Dict[str, Any]]:
        self._cleanup_orphans_once()
        with self._lock:
            mem = {jid: self._jobs[jid].to_dict() for jid in self._order if jid in self._jobs}
            ordered = list(self._order)
        db_list = self._db_rows(limit=25)
        out: List[Dict[str, Any]] = []
        seen = set()
        for jid in ordered:
            if jid in mem:
                out.append(mem[jid])
                seen.add(jid)
        for d in db_list:
            if d["id"] not in seen:
                out.append(d)
                seen.add(d["id"])
        running = [j for j in out if j["status"] == "running"]
        return running + [j for j in out if j["status"] != "running"][: max(0, 25 - len(running))]

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        self._cleanup_orphans_once()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                return job.to_dict()
        for d in self._db_rows(limit=40):
            if d["id"] == job_id:
                return d
        return None

    def running_count(self) -> int:
        self._cleanup_orphans_once()
        with self._lock:
            mem_ids = {jid for jid, j in self._jobs.items() if j.status == "running"}
        if not db_path().is_file():
            return len(mem_ids)
        try:
            conn = connect()
            try:
                db_ids = {
                    r["id"]
                    for r in conn.execute("SELECT id FROM background_task WHERE status = 'running'").fetchall()
                }
                return len(mem_ids | db_ids)
            finally:
                conn.close()
        except Exception:
            return len(mem_ids)

    def active_scopes(self) -> Dict[str, Dict[str, Any]]:
        """Map `{scope_key: job_dict}` for every currently running task (to disable buttons cleanly)."""
        return {j["scope_key"]: j for j in self.list_jobs() if j["status"] == "running"}


job_manager = JobManager()
