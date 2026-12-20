"""Single source of truth for resolving the current DEEP analysis per `(CIK, strategy)`.

Reads from `company_strategy_state` when synced (current snapshot, no `cutoff`/`mode` filter)
and applies the exact same prevalence rule on historical cutoffs or mode-restricted lookups:
1. Newer financial results (`facts_as_of`, fallback `cutoff`) always win.
2. On the same financial results (`facts_as_of`), an LLM analysis always wins over a mechanical one.
3. Ties break by `cutoff` DESC, then `id` DESC.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from src.deep import llm
from src.labels import normalize_strategy_id


_FACTS_EXPR = "COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff)"
_PREVALENCE_ORDER = (
    f"{_FACTS_EXPR} DESC, "
    "CASE WHEN a.mode = 'llm' THEN 1 ELSE 0 END DESC, "
    "a.cutoff DESC, "
    "a.id DESC"
)

_SELECT_COLS = (
    "a.id, a.cik, a.fast_run_id, a.cutoff, a.stage, a.mode, "
    "a.strategy_id, "
    f"{_FACTS_EXPR} AS facts_as_of, "
    "a.deep_config_version, a.deep_profile_version, a.inputs_key, a.code_commit, a.price, a.created_at, a.updated_at, "
    "c.ticker, c.name, c.industry, c.sic, f.run_dir, f.data_cutoff, f.strategy_version"
)


def _norm_strategy(strategy_id: Optional[str]) -> str:
    return normalize_strategy_id(strategy_id, allow_external=False)


def current_analysis(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: Optional[str] = None,
    cutoff: Optional[str] = None,
    mode: Optional[str] = None,
    exclude_controls: bool = False,
) -> Optional[sqlite3.Row]:
    """Returns the current finished analysis for `(cik, strategy_id)` under the prevalence rule
    (with `cutoff`, as it was on that date: nothing analysed later)."""
    sid = _norm_strategy(strategy_id)
    ck = str(cik).strip()

    # Fast path: single lookup through `company_strategy_state` when no historical cutoff/mode filter
    if sid and not cutoff and not mode and not exclude_controls:
        st_row = conn.execute(
            f"SELECT {_SELECT_COLS} "
            "FROM company_strategy_state s "
            "JOIN analysis a ON a.id = s.current_analysis_id "
            "LEFT JOIN company c ON c.cik = a.cik "
            "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
            "WHERE s.cik = ? AND s.strategy_id = ? AND a.stage = 'done' LIMIT 1",
            (ck, sid),
        ).fetchone()
        if st_row is not None:
            return st_row

    where = ["a.cik = ?", "a.stage = 'done'"]
    params: List[Any] = [ck]
    if sid:
        where.append("UPPER(a.strategy_id) = ?")
        params.append(sid)
    if cutoff:
        where.append("a.cutoff <= ?")
        params.append(cutoff)
    if mode:
        where.append("a.mode = ?")
        params.append(mode)
    if exclude_controls:
        where.append("COALESCE(f.is_control, 0) = 0 AND instr(COALESCE(f.run_dir, ''), 'control_') = 0")
    sql = (
        f"SELECT {_SELECT_COLS} "
        "FROM analysis a "
        "LEFT JOIN company c ON c.cik = a.cik "
        "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
        f"WHERE {' AND '.join(where)} "
        f"ORDER BY {_PREVALENCE_ORDER} LIMIT 1"
    )
    return conn.execute(sql, tuple(params)).fetchone()


def current_analyses(
    conn: sqlite3.Connection,
    cutoff: Optional[str] = None,
    strategy: Optional[str] = None,
    only: Optional[Sequence[str]] = None,
    mode: Optional[str] = None,
    exclude_controls: bool = False,
) -> List[sqlite3.Row]:
    """Returns one current finished analysis per `(cik, strategy_id)` under the prevalence rule."""
    sid = _norm_strategy(strategy)

    # Fast path through `company_strategy_state` when no cutoff/mode filter and state table populated
    if not cutoff and not mode:
        has_state = conn.execute(
            "SELECT 1 FROM company_strategy_state WHERE current_analysis_id IS NOT NULL LIMIT 1"
        ).fetchone()
        if has_state:
            st_where = ["s.current_analysis_id IS NOT NULL", "a.stage = 'done'"]
            st_params: List[Any] = []
            if sid:
                st_where.append("s.strategy_id = ?")
                st_params.append(sid)
            if exclude_controls:
                st_where.append("COALESCE(f.is_control, 0) = 0 AND instr(COALESCE(f.run_dir, ''), 'control_') = 0")
            rows = conn.execute(
                f"SELECT {_SELECT_COLS} "
                "FROM company_strategy_state s "
                "JOIN analysis a ON a.id = s.current_analysis_id "
                "LEFT JOIN company c ON c.cik = a.cik "
                "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
                f"WHERE {' AND '.join(st_where)} "
                "ORDER BY c.ticker, s.strategy_id",
                tuple(st_params),
            ).fetchall()
            # Also ensure no unsynced `analysis` row is missed in minimal unit tests
            done_pairs = conn.execute(
                "SELECT COUNT(DISTINCT a.cik || ':' || a.strategy_id) FROM analysis a "
                "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
                "WHERE a.stage = 'done'"
                + (" AND COALESCE(f.is_control, 0) = 0 AND instr(COALESCE(f.run_dir, ''), 'control_') = 0" if exclude_controls else "")
                + (" AND a.strategy_id = ?" if sid else ""),
                ((sid,) if sid else ()),
            ).fetchone()[0]
            if len(rows) >= int(done_pairs):
                return _filter_only(rows, only)

    where = ["a.stage = 'done'"]
    params: List[Any] = []
    if cutoff:
        where.append("a.cutoff <= ?")
        params.append(cutoff)
    if mode:
        where.append("a.mode = ?")
        params.append(mode)
    if exclude_controls:
        where.append("COALESCE(f.is_control, 0) = 0 AND instr(COALESCE(f.run_dir, ''), 'control_') = 0")
    if sid:
        where.append("UPPER(a.strategy_id) = ?")
        params.append(sid)

    sql = (
        "WITH ranked AS ("
        f"  SELECT {_SELECT_COLS}, "
        f"         ROW_NUMBER() OVER (PARTITION BY a.cik, UPPER(a.strategy_id) ORDER BY {_PREVALENCE_ORDER}) AS rn "
        "  FROM analysis a "
        "  LEFT JOIN company c ON c.cik = a.cik "
        "  LEFT JOIN fast_run f ON f.id = a.fast_run_id "
        f"  WHERE {' AND '.join(where)}"
        ") "
        "SELECT * FROM ranked WHERE rn = 1 ORDER BY ticker, strategy_id"
    )
    rows = conn.execute(sql, tuple(params)).fetchall()
    return _filter_only(rows, only)



def ever_current_analyses(
    conn: sqlite3.Connection,
    cutoff: Optional[str] = None,
    exclude_controls: bool = False,
) -> List[sqlite3.Row]:
    """Every finished analysis that was the current one of its `(cik, strategy_id)` on some date up to `cutoff`.

    The current analysis only changes on an analysis cutoff, so this is the union of `current_analyses` at
    each of them. A re-run on the same cutoff replaces the earlier run and is the only one included."""
    where = "a.stage = 'done'" + (" AND a.cutoff <= ?" if cutoff else "")
    dates = [r[0] for r in conn.execute(
        f"SELECT DISTINCT a.cutoff FROM analysis a WHERE {where} ORDER BY a.cutoff", ((cutoff,) if cutoff else ())
    ).fetchall() if r[0]]
    by_id: Dict[int, sqlite3.Row] = {}
    for d in dates:
        for r in current_analyses(conn, cutoff=d, exclude_controls=exclude_controls):
            by_id.setdefault(int(r["id"]), r)
    return sorted(by_id.values(), key=lambda r: (str(r["cutoff"]), int(r["id"])))

def _filter_only(rows: List[sqlite3.Row], only: Optional[Sequence[str]]) -> List[sqlite3.Row]:
    if not only:
        return rows
    wanted = {x.strip().upper() for x in only if x and x.strip()}
    wanted_ciks = {x.strip().zfill(10) for x in only if x and x.strip().isdigit()}
    return [
        r for r in rows
        if (r["ticker"] or "").upper() in wanted or r["cik"] in wanted_ciks
    ]


def latest_for_mode(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    mode: str,
    cutoff: Optional[str] = None,
) -> Optional[sqlite3.Row]:
    """Most recent finished analysis for `(cik, strategy_id)` restricted to `mode` ('llm' | 'mechanical')."""
    return current_analysis(conn, cik, strategy_id, cutoff=cutoff, mode=mode)


def previous_analysis_id(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    before_id: int,
    mode: Optional[str] = None,
) -> Optional[int]:
    """Most recent finished analysis with `id < before_id` for `(cik, strategy_id)` (optionally same mode)."""
    where = ["a.cik = ?", "a.stage = 'done'", "a.id < ?"]
    params: List[Any] = [cik, before_id]
    sid = _norm_strategy(strategy_id)
    if sid:
        where.append("UPPER(a.strategy_id) = ?")
        params.append(sid)
    if mode:
        where.append("a.mode = ?")
        params.append(mode)
    row = conn.execute(
        "SELECT a.id FROM analysis a "
        f"WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT 1",
        tuple(params),
    ).fetchone()
    return int(row["id"]) if row else None


def superseded_llm_analysis(
    conn: sqlite3.Connection,
    analysis_row: Any,
) -> Optional[sqlite3.Row]:
    """When `analysis_row` is mechanical, returns the older LLM analysis it superseded (if any)."""
    if not analysis_row or analysis_row["mode"] != "mechanical":
        return None
    prev_llm = latest_for_mode(conn, analysis_row["cik"], analysis_row["strategy_id"], "llm")
    if prev_llm is None:
        return None
    cur_facts = analysis_row["facts_as_of"] or analysis_row["cutoff"] or ""
    llm_facts = prev_llm["facts_as_of"] or prev_llm["cutoff"] or ""
    if cur_facts > llm_facts:
        return prev_llm
    return None


def in_progress_analyses(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Unfinished analyses (`stage != 'done'`), newest per `(cik, strategy_id)`, excluding control runs
    and any unfinished row superseded by a newer finished analysis of the same mode (or newer results)."""
    rows = conn.execute(
        f"SELECT {_SELECT_COLS} "
        "FROM analysis a "
        "LEFT JOIN company c ON c.cik = a.cik "
        "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
        "WHERE a.stage != 'done' "
        "AND NOT EXISTS (SELECT 1 FROM result s WHERE s.analysis_id = a.id AND s.name = 'superseded') "
        "AND COALESCE(f.is_control, 0) = 0 "
        "AND instr(COALESCE(f.run_dir, ''), 'control_') = 0 "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM analysis b "
        "  WHERE b.cik = a.cik "
        "    AND UPPER(b.strategy_id) = UPPER(a.strategy_id) "
        "    AND b.stage = 'done' "
        "    AND b.id > a.id "
        "    AND (b.mode = a.mode OR COALESCE(NULLIF(b.facts_as_of, ''), b.cutoff) > COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff))"
        ") "
        "ORDER BY a.id DESC"
    ).fetchall()
    llm_on = llm.is_llm_enabled(conn)
    running = _running_deep_scopes(conn)
    seen = set()
    out: List[Dict[str, Any]] = []
    for r in rows:
        key = (r["cik"], _norm_strategy(r["strategy_id"]))
        if key in seen:
            continue
        seen.add(key)
        d = dict(r)
        d["paused_needs_llm"] = bool(d["mode"] == "llm" and not llm_on)
        fail = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='failure'", (d["id"],)).fetchone()
        d["failure"] = json.loads(fail["content"]) if fail else None
        d["running"] = d["failure"] is None and (
            key in running["pairs"] or running["all"] or key[1] in running["strategies"]
        )
        out.append(d)
    return out


# Background tasks that run DEEP: on one company, on every unfinished analysis, or FAST with its auto DEEP.
_DEEP_PAIR_ACTIONS = ("deep_single", "deep_review")


def _running_deep_scopes(conn: sqlite3.Connection) -> Dict[str, Any]:
    """What a background task is running right now: companies (CIK), whole strategies (FAST + auto DEEP)
    or every unfinished analysis (`deep resume`). An unfinished analysis outside these is paused, not running."""
    rows = conn.execute(
        "SELECT action, cik, strategy_id FROM background_task WHERE status = 'running'"
    ).fetchall()
    return {
        "pairs": {(r["cik"], _norm_strategy(r["strategy_id"])) for r in rows if r["action"] in _DEEP_PAIR_ACTIONS and r["cik"]},
        "strategies": {_norm_strategy(r["strategy_id"]) for r in rows if r["action"] == "fast_run" and r["strategy_id"]},
        "all": any(r["action"] == "deep_resume" for r in rows),
    }


def resolvable_without_llm_types() -> List[str]:
    from src.monitoring.config import load as monitoring_cfg
    return list(monitoring_cfg()["triggers"]["resolvable_without_llm"])


def pending_llm_triggers_map(conn: sqlite3.Connection) -> Dict[str, List[Dict[str, Any]]]:
    """Batch loader of all open LLM-requiring DEEP triggers grouped by CIK (one query)."""
    numeric = set(resolvable_without_llm_types())
    rows = conn.execute(
        "SELECT cik, UPPER(COALESCE(strategy_id, '')) AS strategy_id, "
        "id, event_type, event_date, title, detail, url, payload_json "
        "FROM monitoring_event "
        "WHERE recommends_deep = 1 AND status IN ('unread', 'read') "
        "ORDER BY event_date DESC, id DESC"
    ).fetchall()
    by_cik: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r["event_type"] not in numeric:
            by_cik.setdefault(str(r["cik"]), []).append(dict(r))
    return by_cik


def has_pending_llm_trigger(
    triggers_by_cik: Dict[str, List[Dict[str, Any]]],
    cik: str,
    strategy_id: Optional[str] = None,
) -> bool:
    from src.monitoring.triggers import event_applies

    sid = _norm_strategy(strategy_id)
    for ev in triggers_by_cik.get(str(cik), ()):
        if not sid or event_applies(ev, sid):
            return True
    return False


def pending_llm_triggers(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Open DEEP-review triggers for `(cik, strategy_id)` that require reading documents with an LLM."""
    numeric = set(resolvable_without_llm_types())
    sid = _norm_strategy(strategy_id)
    if sid:
        from src.monitoring.triggers import pair_event_params, pair_event_sql

        rows = conn.execute(
            "SELECT id, event_type, event_date, title, detail, url "
            f"FROM monitoring_event WHERE cik = ? AND {pair_event_sql()} "
            "AND recommends_deep = 1 AND status IN ('unread', 'read') "
            "ORDER BY event_date DESC, id DESC",
            (cik, *pair_event_params(sid)),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, event_type, event_date, title, detail, url "
            "FROM monitoring_event "
            "WHERE cik = ? AND recommends_deep = 1 AND status IN ('unread', 'read') "
            "ORDER BY event_date DESC, id DESC",
            (cik,),
        ).fetchall()
    return [dict(r) for r in rows if r["event_type"] not in numeric]
