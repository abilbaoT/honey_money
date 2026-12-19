"""Single source of truth for per-(CIK, strategy) state, allowed actions, freshness,
recommended user tasks, file-to-DB migration and retention cleanup.

Rules enforced here (in concert with SCHEMA_13 SQLite constraints):
- Primary key of the investment workflow is `(cik, strategy_id)` (Portfolio has at most one open
  position per `cik`, plus optional `EXTERNAL` broker positions outside the study funnel).
- An unfinished DEEP run (`stage != 'done'`) NEVER advances the stage of `(cik, strategy_id)`.
- Investable pairs are strictly those with valid FAST + DEEP + Technical.
- Watchlist requires FAST + DEEP (Technical is optional for Watchlist and required to become
  investable for Portfolio's recommended dropdown).
- «Revisar DEEP» is NEVER offered unless a finished DEEP exists AND there is an active trigger,
  staleness, a newer FAST cut where the company qualifies again, or a major/minor version bump.
- Version bump rule: major or minor (`X.Y`) marks prior output outdated; patch (`X.Y.Z`) does not.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import html
import json
from pathlib import Path
import re
import sqlite3
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src import i18n
from src.db import stored_path, upsert
from src.scoring.selection import gate_for, selection_config
from src.labels import (
    EXTERNAL_STRATEGY_ID,
    action_label,
    known_strategy_ids,
    normalize_strategy_id,
    review_kind_label,
    stage_color,
    stage_label,
    strategy_cli_key,
    strategy_label,
    valid_strategy_ids,
)
from src.paths import config_dir
from src.strategy_registry import sync_strategy_registry
from src.screening.config.settings import settings

CONFIG_DIR = config_dir()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_iso(as_of: Optional[str] = None) -> str:
    return (as_of or date.today().isoformat())[:10]


def _days_between(older_iso: Optional[str], newer_iso: str) -> Optional[int]:
    if not older_iso:
        return None
    try:
        return (date.fromisoformat(str(newer_iso)[:10]) - date.fromisoformat(str(older_iso)[:10])).days
    except ValueError:
        return None


def _major_minor(version: Optional[str]) -> Optional[Tuple[int, int]]:
    if not version:
        return None
    nums = [int(x) for x in re.findall(r"\d+", str(version))]
    if len(nums) >= 2:
        return (nums[0], nums[1])
    if len(nums) == 1:
        return (nums[0], 0)
    return None


def version_outdated(recorded_version: Optional[str], active_version: Optional[str]) -> bool:
    """True only when major or minor version changed (X.Y); patch bumps (X.Y.Z) keep validity."""
    rec = _major_minor(recorded_version)
    act = _major_minor(active_version)
    if rec is None or act is None:
        return False
    return rec < act


def freshness_config() -> Dict[str, int]:
    from src.monitoring.config import load as load_mon_cfg

    f = dict((load_mon_cfg().get("triggers") or {}).get("freshness") or {})
    return {
        "macro_max_days": int(f["macro_max_days"]),
        "fast_max_days": int(f["fast_max_days"]),
        "portfolio_max_days": int(f["portfolio_max_days"]),
        "watchlist_max_days": int(f["watchlist_max_days"]),
        "candidate_max_days": int(f["candidate_max_days"]),
        "technical_max_days": int(f["technical_max_days"]),
        "retention_days": int(f["retention_days"]),
        "macro_retention_days": int(f["macro_retention_days"]),
    }


def _version_files() -> Tuple[Tuple[str, int], ...]:
    from src import strategy_registry as _reg

    files: List[Path] = []
    for d in _reg.strategy_dirs():
        if d.is_dir():
            files.extend(sorted(d.glob("*.json")))
    for d in _reg.deep_strategy_dirs():
        if d.is_dir():
            files.extend(sorted(d.glob("*.json")))
    files.extend(CONFIG_DIR / n for n in ("deep.json", "technical.json", "macro.json"))
    return tuple((str(f), f.stat().st_mtime_ns) for f in files if f.is_file())


def active_versions() -> Dict[str, Any]:
    """Current active versions from config/ (FAST per strategy, DEEP config/profiles, Technical, Macro).
    Read once per change of those files (a full state rebuild asks for them thousands of times)."""
    return copy.deepcopy(_active_versions(_version_files()))


@lru_cache(maxsize=4)
def _active_versions(_files_key: Tuple[Tuple[str, int], ...]) -> Dict[str, Any]:
    from src import strategy_registry as _reg

    fast_v: Dict[str, str] = {}
    for strat_dir in _reg.strategy_dirs():
        if strat_dir.is_dir():
            for p in sorted(strat_dir.glob("*.json")):
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    sid = str(raw.get("strategy_id") or "").upper()
                    if sid:
                        fast_v[sid] = str(raw.get("strategy_version") or "")
                except Exception:
                    continue

    deep_cfg_v = ""
    try:
        deep_cfg_v = str(json.loads((CONFIG_DIR / "deep.json").read_text(encoding="utf-8")).get("version") or "")
    except Exception:
        pass

    deep_prof_v: Dict[str, str] = {}
    for deep_prof_dir in _reg.deep_strategy_dirs():
        if deep_prof_dir.is_dir():
            for p in sorted(deep_prof_dir.glob("*.json")):
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    sid = str(raw.get("strategy_id") or "").upper()
                    if sid:
                        deep_prof_v[sid] = str(raw.get("version") or "")
                except Exception:
                    continue

    tech_cfg_v = ""
    try:
        tech_cfg_v = str(json.loads((CONFIG_DIR / "technical.json").read_text(encoding="utf-8")).get("version") or "")
    except Exception:
        pass

    macro_cfg_v = ""
    try:
        macro_cfg_v = str(json.loads((CONFIG_DIR / "macro.json").read_text(encoding="utf-8")).get("version") or "")
    except Exception:
        pass

    return {
        "fast": fast_v,
        "deep": deep_cfg_v,
        "deep_profiles": deep_prof_v,
        "technical": tech_cfg_v,
        "macro": macro_cfg_v,
    }


def ensure_company(
    conn: sqlite3.Connection,
    cik: str,
    ticker: str = "",
    name: str = "",
    sic: str = "",
    industry: str = "",
    is_external: bool = False,
) -> None:
    """Ensures a row exists in `company` so FK references always hold."""
    ck = str(cik).strip()
    existing = conn.execute("SELECT cik, ticker, name, sic, industry, is_external FROM company WHERE cik=?", (ck,)).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO company (cik, ticker, name, sic, industry, is_external) VALUES (?, ?, ?, ?, ?, ?)",
            (ck, (ticker or ck).upper(), name or ticker or ck, sic or "", industry or "", 1 if is_external else 0),
        )
    else:
        new_tk = (ticker or existing["ticker"] or ck).upper()
        new_nm = name or existing["name"] or new_tk
        new_sic = sic or existing["sic"] or ""
        new_ind = industry or existing["industry"] or ""
        # Once studied in FAST/DEEP, a company is no longer purely external
        new_ext = existing["is_external"] if is_external else 0
        if (new_tk, new_nm, new_sic, new_ind, new_ext) != (
            existing["ticker"], existing["name"], existing["sic"], existing["industry"], existing["is_external"]
        ):
            conn.execute(
                "UPDATE company SET ticker=?, name=?, sic=?, industry=?, is_external=? WHERE cik=?",
                (new_tk, new_nm, new_sic, new_ind, new_ext, ck),
            )


# ---------------------------------------------------------------------------
# Syncing `company_strategy_state` (single source of truth)
# ---------------------------------------------------------------------------

def _latest_fast_run_for_strategy(conn: sqlite3.Connection, strategy_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM fast_run WHERE strategy_id = ? AND is_control = 0 "
        "ORDER BY is_latest DESC, data_cutoff DESC, id DESC LIMIT 1",
        (strategy_id,),
    ).fetchone()


def fast_entry_veto(conn: sqlite3.Connection, cik: str, strategy_id: str, cutoff: str) -> Optional[str]:
    """Return a proven veto from the latest eligible FAST cut at this date."""
    row = conn.execute(
        "SELECT r.failure_reasons FROM fast_company_result r WHERE r.cik=? AND r.failure_type='ENTRY_VETO' "
        "AND r.fast_run_id=(SELECT id FROM fast_run WHERE strategy_id=? AND is_control=0 AND data_cutoff<=? "
        "ORDER BY data_cutoff DESC, id DESC LIMIT 1)",
        (cik, strategy_id, cutoff),
    ).fetchone()
    return (row["failure_reasons"] or "Veto de entrada FAST") if row else None


def fast_entry_vetos_map(conn: sqlite3.Connection, cutoff: str) -> Dict[Tuple[str, str], str]:
    """Batch version of `fast_entry_veto` across all strategies in one query."""
    rows = conn.execute(
        "SELECT r.cik, f.strategy_id, r.failure_reasons "
        "FROM fast_company_result r "
        "JOIN fast_run f ON f.id = r.fast_run_id "
        "WHERE r.failure_type = 'ENTRY_VETO' "
        "AND f.id IN ("
        "  SELECT (SELECT id FROM fast_run f2 WHERE f2.strategy_id = f1.strategy_id "
        "          AND f2.is_control = 0 AND f2.data_cutoff <= ? "
        "          ORDER BY f2.data_cutoff DESC, f2.id DESC LIMIT 1) "
        "  FROM (SELECT DISTINCT strategy_id FROM fast_run WHERE is_control = 0 AND data_cutoff <= ?) f1"
        ")",
        (cutoff, cutoff),
    ).fetchall()
    return {
        (str(r["cik"]), str(r["strategy_id"])): (r["failure_reasons"] or "Veto de entrada FAST")
        for r in rows
    }


def _resolve_current_analysis_row(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    cutoff: Optional[str] = None,
) -> Optional[sqlite3.Row]:
    """Prevalence rule: newer `facts_as_of` always wins; on same facts, LLM wins over mechanical."""
    where = ["a.cik = ?", "a.strategy_id = ?", "a.stage = 'done'", "COALESCE(f.is_control, 0) = 0"]
    params: List[Any] = [cik, strategy_id]
    if cutoff:
        where.append("a.cutoff <= ?")
        params.append(cutoff)
    return conn.execute(
        "SELECT a.*, f.strategy_version AS fast_strategy_version "
        "FROM analysis a LEFT JOIN fast_run f ON f.id = a.fast_run_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) DESC, "
        "CASE WHEN a.mode = 'llm' THEN 1 ELSE 0 END DESC, "
        "a.cutoff DESC, a.id DESC LIMIT 1",
        tuple(params),
    ).fetchone()


def _resolve_in_progress_analysis_row(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    current_row: Optional[sqlite3.Row],
) -> Optional[sqlite3.Row]:
    row = conn.execute(
        "SELECT a.* FROM analysis a LEFT JOIN fast_run f ON f.id = a.fast_run_id "
        "WHERE a.cik = ? AND a.strategy_id = ? AND a.stage != 'done' AND COALESCE(f.is_control, 0) = 0 "
        "ORDER BY a.id DESC LIMIT 1",
        (cik, strategy_id),
    ).fetchone()
    if row is None:
        return None
    if current_row is not None and int(current_row["id"]) > int(row["id"]):
        cur_facts = current_row["facts_as_of"] or current_row["cutoff"] or ""
        row_facts = row["facts_as_of"] or row["cutoff"] or ""
        if current_row["mode"] == row["mode"] or cur_facts > row_facts:
            return None
    return row


def sync_pair_state(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    as_of: Optional[str] = None,
    commit: bool = False,
) -> Optional[Dict[str, Any]]:
    """Recomputes and persists the single authoritative state row in `company_strategy_state`."""
    sid = normalize_strategy_id(strategy_id, allow_external=False)
    if not sid or sid in ("EXTERNAL", "UNASSIGNED"):
        return None
    ck = str(cik).strip().zfill(10)
    today = _today_iso(as_of)
    fcfg = freshness_config()
    vers = active_versions()

    # Ensure company row exists if we have evidence anywhere
    if conn.execute("SELECT 1 FROM company WHERE cik=?", (ck,)).fetchone() is None:
        return None

    # 1. FAST result of (cik, strategy_id) in the latest cut of the strategy. A company that an earlier cut scored
    #    but the latest one left out (outside the size range, failed mandate...) is no longer a candidate.
    latest_run = _latest_fast_run_for_strategy(conn, sid)
    fast_res = None if latest_run is None else conn.execute(
        "SELECT fr.*, f.data_cutoff, f.strategy_version "
        "FROM fast_company_result fr JOIN fast_run f ON f.id = fr.fast_run_id "
        "WHERE fr.cik = ? AND fr.fast_run_id = ?",
        (ck, latest_run["id"]),
    ).fetchone()
    ds = None
    out_of_latest = False
    if fast_res is None:
        out_of_latest = latest_run is not None and conn.execute(
            "SELECT 1 FROM fast_company_result fr JOIN fast_run f ON f.id = fr.fast_run_id "
            "WHERE fr.cik = ? AND f.strategy_id = ? AND f.is_control = 0 LIMIT 1",
            (ck, sid),
        ).fetchone() is not None
        if not out_of_latest:
            # Check legacy deep_selection fallback if fast_company_result not populated yet
            ds = conn.execute(
                "SELECT ds.*, f.id AS fast_run_id, f.data_cutoff, f.strategy_version "
                "FROM deep_selection ds JOIN fast_run f ON f.id = ds.fast_run_id "
                "WHERE ds.cik = ? AND f.strategy_id = ? AND f.is_control = 0 "
                "ORDER BY f.data_cutoff DESC, f.id DESC LIMIT 1",
                (ck, sid),
            ).fetchone()

    if out_of_latest:
        latest_fast_run_id, fast_cutoff = int(latest_run["id"]), latest_run["data_cutoff"]
        fast_strat_ver, fast_gate = latest_run["strategy_version"], "blocked"
        fast_combined = fast_quality = fast_valuation = fast_vprof = None
    else:
        latest_fast_run_id = int(fast_res["fast_run_id"]) if fast_res else (int(ds["fast_run_id"]) if ds else None)
        fast_cutoff = fast_res["data_cutoff"] if fast_res else (ds["data_cutoff"] if ds else None)
        fast_strat_ver = fast_res["strategy_version"] if fast_res else (ds["strategy_version"] if ds else None)
        fast_gate = fast_res["gate"] if fast_res else ("auto" if ds else None)
        fast_combined = fast_res["combined"] if fast_res else (ds["combined"] if ds else None)
        fast_quality = fast_res["quality"] if fast_res else (ds["quality"] if ds else None)
        fast_valuation = fast_res["valuation"] if fast_res else (ds["valuation"] if ds else None)
        fast_vprof = fast_res["vprof"] if fast_res else None

    # 2. Current finished DEEP analysis + any unfinished DEEP analysis
    cur_deep = _resolve_current_analysis_row(conn, ck, sid, cutoff=today)
    in_prog = _resolve_in_progress_analysis_row(conn, ck, sid, cur_deep)
    cur_aid = int(cur_deep["id"]) if cur_deep else None
    in_prog_aid = int(in_prog["id"]) if in_prog else None
    deep_cutoff = cur_deep["cutoff"] if cur_deep else None
    deep_cfg_ver = cur_deep["deep_config_version"] if cur_deep else None
    deep_prof_ver = (
        cur_deep["deep_profile_version"]
        if (cur_deep and "deep_profile_version" in cur_deep.keys() and cur_deep["deep_profile_version"])
        else None
    )
    deep_strat_ver = cur_deep["fast_strategy_version"] if cur_deep else None
    deep_mode = cur_deep["mode"] if cur_deep else None
    deep_facts_as_of = (cur_deep["facts_as_of"] or cur_deep["cutoff"]) if cur_deep else None

    # 3. Current Technical plan (must match current_analysis_id to be valid/current)
    cur_tech = None
    if cur_aid is not None:
        cur_tech = conn.execute(
            "SELECT * FROM technical_plan WHERE cik = ? AND strategy_id = ? AND analysis_id = ? "
            "AND cutoff<=? ORDER BY cutoff DESC, id DESC LIMIT 1",
            (ck, sid, cur_aid, today),
        ).fetchone()
    cur_tpid = int(cur_tech["id"]) if cur_tech else None
    tech_cutoff = cur_tech["cutoff"] if cur_tech else None
    tech_cfg_ver = cur_tech["config_version"] if cur_tech else None
    tech_status = cur_tech["plan_status"] if cur_tech else None
    veto = fast_entry_veto(conn, ck, sid, today)

    # 4. Portfolio & Watchlist membership
    pos_open = conn.execute(
        "SELECT id FROM portfolio_position WHERE cik = ? AND strategy_id = ? AND status = 'open' LIMIT 1",
        (ck, sid),
    ).fetchone()
    pos_closed = conn.execute(
        "SELECT id FROM portfolio_position WHERE cik = ? AND strategy_id = ? AND status = 'closed' LIMIT 1",
        (ck, sid),
    ).fetchone()
    wl_active = conn.execute(
        "SELECT id FROM watchlist_item WHERE cik = ? AND strategy_id = ? AND status = 'active' LIMIT 1",
        (ck, sid),
    ).fetchone()

    # If the pair has nothing at all, remove stale row if any
    if not any((latest_fast_run_id, cur_aid, in_prog_aid, cur_tpid, pos_open, pos_closed, wl_active)):
        conn.execute("DELETE FROM company_strategy_state WHERE cik = ? AND strategy_id = ?", (ck, sid))
        if commit:
            conn.commit()
        return None

    # 5. Stage determination — an unfinished DEEP run NEVER advances an already-reached stage!
    if pos_open is not None:
        stage = "portfolio"
    elif wl_active is not None:
        stage = "watchlist"
    elif cur_tpid is not None and cur_aid is not None:
        stage = "technical_done"
    elif cur_aid is not None:
        stage = "deep_done"
    elif in_prog_aid is not None:
        stage = "deep_in_progress"
    elif pos_closed is not None:
        stage = "exited"
    elif fast_gate in ("auto", "manual"):
        stage = "fast_candidate"
    else:
        stage = "fast_blocked"

    # 6. Freshness & version checks
    deep_age = _days_between(deep_cutoff, today)
    deep_max = (
        fcfg["portfolio_max_days"] if pos_open is not None
        else (fcfg["watchlist_max_days"] if wl_active is not None else fcfg["candidate_max_days"])
    )
    deep_stale = bool(cur_aid is not None and deep_age is not None and deep_age > deep_max)
    deep_ver_outdated = bool(
        cur_aid is not None and (
            version_outdated(deep_cfg_ver, vers["deep"])
            or version_outdated(deep_prof_ver, (vers.get("deep_profiles") or {}).get(sid))
        )
    )

    tech_age = _days_between(tech_cutoff, today)
    tech_stale = bool(cur_tpid is not None and tech_age is not None and tech_age > fcfg["technical_max_days"])
    tech_ver_outdated = bool(cur_tpid is not None and version_outdated(tech_cfg_ver, vers["technical"]))

    # 7. Active objective triggers recommending DEEP (ONLY valid when a finished DEEP exists!)
    open_deep_triggers = 0
    if cur_aid is not None:
        from src.monitoring.triggers import pair_event_params, pair_event_sql

        open_deep_triggers = int(conn.execute(
            f"SELECT COUNT(*) FROM monitoring_event WHERE cik = ? AND {pair_event_sql()} "
            "AND event_date<=? AND recommends_deep = 1 AND status IN ('unread', 'read')",
            (ck, *pair_event_params(sid), today),
        ).fetchone()[0])
        # Also check latest review thesis/alert gate using the single shared contract
        rev = conn.execute(
            "SELECT alert_level, thesis_state, alert_cause FROM review WHERE analysis_id = ? AND cutoff<=? ORDER BY cutoff DESC, id DESC LIMIT 1",
            (cur_aid, today),
        ).fetchone()
        if rev:
            from src.technical.planner import evaluate_thesis_entry_gate

            gate = evaluate_thesis_entry_gate(
                rev["thesis_state"], rev["alert_level"], rev["alert_cause"], pending_review=False
            )
            if gate["fundamental_blocked"]:
                open_deep_triggers = max(open_deep_triggers, 1)

    needs_deep_review = 1 if (cur_aid is not None and (open_deep_triggers > 0 or deep_stale)) else 0

    # `can_rerun_deep`: NEVER always on! Allowed ONLY when:
    # - there is an active DEEP review need (trigger or staleness), OR
    # - the company qualified again in a newer FAST cut after the last DEEP, OR
    # - major/minor strategy/DEEP version bumped.
    newer_fast_eligible = bool(
        cur_aid is not None
        and fast_cutoff
        and deep_cutoff
        and fast_cutoff > deep_cutoff
        and fast_gate in ("auto", "manual")
    )
    can_rerun_deep = 1 if (cur_aid is not None and (needs_deep_review or newer_fast_eligible or deep_ver_outdated)) else 0

    if needs_deep_review:
        review_kind = "deep_required"
    elif cur_aid is not None and (pos_open is not None or wl_active is not None):
        review_kind = "price_only"
    else:
        review_kind = "none"

    # Investable = passed all 3 stages (FAST + finished DEEP + Technical matching current DEEP)
    # and neither DEEP nor Technical has expired by age (version bump marks outdated & enables rerun
    # without erasing/blocking already completed analyses).
    has_fast_ok = bool(latest_fast_run_id is not None and (fast_gate in ("auto", "manual") or cur_aid is not None))
    is_investable = 1 if (
        has_fast_ok
        and cur_aid is not None
        and cur_tpid is not None
        and not deep_stale
        and not tech_stale
        and not needs_deep_review
        and not veto
        and tech_status in ("ENTER_INITIAL", "ENTER_PARTIAL")
    ) else 0

    row_data = {
        "cik": ck,
        "strategy_id": sid,
        "stage": stage,
        "latest_fast_run_id": latest_fast_run_id,
        "fast_cutoff": fast_cutoff,
        "fast_strategy_version": fast_strat_ver,
        "fast_gate": fast_gate,
        "fast_combined": fast_combined,
        "fast_quality": fast_quality,
        "fast_valuation": fast_valuation,
        "fast_vprof": fast_vprof,
        "current_analysis_id": cur_aid,
        "in_progress_analysis_id": in_prog_aid,
        "deep_cutoff": deep_cutoff,
        "deep_config_version": deep_cfg_ver,
        "deep_profile_version": deep_prof_ver,
        "deep_strategy_version": deep_strat_ver,
        "deep_mode": deep_mode,
        "deep_facts_as_of": deep_facts_as_of,
        "current_technical_plan_id": cur_tpid,
        "technical_cutoff": tech_cutoff,
        "technical_config_version": tech_cfg_ver,
        "technical_plan_status": tech_status,
        "needs_deep_review": needs_deep_review,
        "review_kind": review_kind,
        "can_rerun_deep": can_rerun_deep,
        "is_investable": is_investable,
        "updated_at": _now(),
    }
    upsert(conn, "company_strategy_state", row_data, ["cik", "strategy_id"])
    if commit:
        conn.commit()
    return row_data


def sync_all_states(conn: sqlite3.Connection, as_of: Optional[str] = None) -> int:
    """Rebuilds `company_strategy_state` for every known `(cik, strategy_id)` pair in SQLite."""
    sync_strategy_registry(conn, commit=False)
    pairs = set()
    queries = (
        "SELECT fr.cik, f.strategy_id FROM fast_company_result fr JOIN fast_run f ON f.id = fr.fast_run_id WHERE f.is_control = 0",
        "SELECT ds.cik, f.strategy_id FROM deep_selection ds JOIN fast_run f ON f.id = ds.fast_run_id WHERE f.is_control = 0",
        "SELECT a.cik, a.strategy_id FROM analysis a LEFT JOIN fast_run f ON f.id = a.fast_run_id WHERE COALESCE(f.is_control, 0) = 0",
        "SELECT cik, strategy_id FROM technical_plan",
        "SELECT cik, strategy_id FROM watchlist_item",
        "SELECT cik, strategy_id FROM portfolio_position WHERE strategy_id != 'EXTERNAL'",
        "SELECT cik, strategy_id FROM company_strategy_state",
    )
    for sql in queries:
        for r in conn.execute(sql).fetchall():
            sid = normalize_strategy_id(r["strategy_id"], allow_external=False)
            if r["cik"] and sid and sid not in ("EXTERNAL", "UNASSIGNED"):
                pairs.add((str(r["cik"]).zfill(10), sid))

    count = 0
    for ck, sid in sorted(pairs):
        if sync_pair_state(conn, ck, sid, as_of=as_of, commit=False) is not None:
            count += 1
    conn.commit()
    return count


# ---------------------------------------------------------------------------
# Single-query reader + single allowed action per (CIK, strategy_id)
# ---------------------------------------------------------------------------

def enrich_state_row(
    row: Dict[str, Any],
    as_of: Optional[str] = None,
    *,
    conn=None,
    _fcfg: Optional[Dict[str, int]] = None,
    _vers: Optional[Dict[str, Any]] = None,
    _llm_enabled: Optional[bool] = None,
    _vetos: Optional[Dict[Tuple[str, str], str]] = None,
    _val_avail_aids: Optional[set] = None,
    _tech_ceilings: Optional[Dict[int, Optional[float]]] = None,
    _strat_labels: Optional[Dict[str, str]] = None,
    _strat_cli_keys: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Computes freshness flags and the ONE primary allowed action for a state row."""
    today = _today_iso(as_of)
    fcfg = _fcfg if _fcfg is not None else freshness_config()
    vers = _vers if _vers is not None else active_versions()
    sid = row["strategy_id"]
    ticker = (row.get("ticker") or row["cik"]).upper()

    fast_age = _days_between(row.get("fast_cutoff"), today)
    fast_expired = bool(fast_age is not None and fast_age > fcfg["fast_max_days"])
    fast_ver_old = version_outdated(row.get("fast_strategy_version"), vers["fast"].get(sid))

    deep_age = _days_between(row.get("deep_cutoff"), today)
    deep_max = (
        fcfg["portfolio_max_days"] if row["stage"] == "portfolio"
        else (fcfg["watchlist_max_days"] if row["stage"] == "watchlist" else fcfg["candidate_max_days"])
    )
    deep_expired = bool(row.get("current_analysis_id") and deep_age is not None and deep_age > deep_max)
    deep_ver_old = bool(
        row.get("current_analysis_id") and (
            version_outdated(row.get("deep_config_version"), vers["deep"])
            or version_outdated(row.get("deep_profile_version"), (vers.get("deep_profiles") or {}).get(sid))
        )
    )

    tech_age = _days_between(row.get("technical_cutoff"), today)
    tech_expired = bool(row.get("current_technical_plan_id") and tech_age is not None and tech_age > fcfg["technical_max_days"])
    tech_ver_old = bool(
        row.get("current_technical_plan_id") and version_outdated(row.get("technical_config_version"), vers["technical"])
    )

    # Strict single primary action according to stage order (points 29, 30, 42):
    # - FAST eligible (no DEEP) -> run_deep (or continue_deep if one is in progress)
    # - DEEP done, needs review -> review_deep (ONLY if can_rerun_deep == 1)
    # - DEEP done, no valid Technical -> run_technical (Watchlist is also permitted from DEEP)
    # - FAST + DEEP + Technical valid -> investable (Cartera or Watchlist) / monitor if already tracked
    stage = row["stage"]
    has_deep = bool(row.get("current_analysis_id"))
    has_in_prog = bool(row.get("in_progress_analysis_id"))
    has_valid_tech = bool(row.get("current_technical_plan_id") and not tech_expired and not tech_ver_old)
    # Age is measured at read time: a row synced weeks ago must not hide an analysis that expired since.
    needs_rev = bool(row.get("needs_deep_review")) or deep_expired
    can_rerun = bool(row.get("can_rerun_deep")) or deep_expired
    review_kind = "deep_required" if needs_rev else row.get("review_kind")
    veto = (
        _vetos.get((str(row["cik"]), sid))
        if _vetos is not None
        else (fast_entry_veto(conn, row["cik"], sid, today) if conn is not None else None)
    )
    valuation_available = has_deep
    upgrade = False
    if conn is not None and has_deep:
        cur_aid = int(row["current_analysis_id"])
        if _val_avail_aids is not None:
            valuation_available = cur_aid in _val_avail_aids
        else:
            valuation_available = bool(conn.execute(
                "SELECT EXISTS(SELECT 1 FROM scenario WHERE analysis_id=? AND name='base' AND value_low>0) "
                "OR EXISTS(SELECT 1 FROM result WHERE analysis_id=? AND name='numbers' "
                "AND json_extract(content, '$.comparison.weighted_value')>0)",
                (cur_aid, cur_aid),
            ).fetchone()[0])
        if row.get("deep_mode") == "mechanical" and not has_in_prog:
            if _llm_enabled is not None:
                upgrade = _llm_enabled
            else:
                from src.deep.llm import is_llm_enabled

                upgrade = is_llm_enabled(conn)
    investable = bool(row.get("is_investable") and valuation_available and has_valid_tech and not deep_expired and not needs_rev
                      and not veto and row.get("technical_plan_status") in ("ENTER_INITIAL", "ENTER_PARTIAL"))
    if conn is not None and investable:
        from src.technical.bridge import load_events
        from src.technical.config import load as technical_config
        from src.technical.planner import imminent_events

        config = technical_config()
        events = load_events(conn, row["cik"], today, config)
        investable = not imminent_events(events, config["planning"]["event_pause_sessions"])
    if conn is not None and investable:
        latest_price = conn.execute(
            "SELECT price_usd, max_acceptable_price FROM tracking_snapshot WHERE cik=? AND strategy_id=? "
            "AND as_of BETWEEN ? AND ? AND price_usd IS NOT NULL ORDER BY as_of DESC LIMIT 1",
            (row["cik"], sid, row["technical_cutoff"], today),
        ).fetchone()
        if latest_price is not None:
            tpid = int(row["current_technical_plan_id"])
            if _tech_ceilings is not None and tpid in _tech_ceilings:
                max_p = _tech_ceilings[tpid]
            else:
                ceiling = conn.execute(
                    "SELECT max_acceptable_price FROM technical_plan WHERE id=?", (tpid,),
                ).fetchone()
                max_p = ceiling["max_acceptable_price"] if ceiling else None
            current_limit = latest_price["max_acceptable_price"]
            investable = bool(max_p is not None and latest_price["price_usd"] <= max_p
                              and (current_limit is None or latest_price["price_usd"] <= current_limit))

    if has_in_prog and not has_deep:
        allowed_action = "continue_deep"
        action_url = f"/deep"
    elif not has_deep:
        if row.get("fast_gate") in ("auto", "manual") and not veto:
            allowed_action = "run_deep"
            action_url = f"/fast"
        else:
            allowed_action = "none"
            action_url = f"/fast"
    elif (needs_rev and can_rerun) or upgrade:
        allowed_action = "review_deep"
        action_url = f"/deep/{row['current_analysis_id']}"
    elif not has_valid_tech and valuation_available and not veto:
        allowed_action = "run_technical"
        action_url = f"/technical?ticker={ticker}&strategy={sid}"
    elif stage in ("portfolio", "watchlist"):
        allowed_action = "monitor"
        action_url = f"/company/{ticker}?strategy={sid}&tab=seguimiento"
    elif investable:
        allowed_action = "investable"
        action_url = f"/portfolio?prefill_ticker={ticker}&prefill_strategy={sid}"
    else:
        allowed_action = "none"
        action_url = f"/company/{ticker}?strategy={sid}&tab=tecnico"

    return {
        **row,
        "ticker": ticker,
        "strategy_label": _strat_labels[sid] if (_strat_labels is not None and sid in _strat_labels) else strategy_label(sid),
        "strategy_cli_key": _strat_cli_keys[sid] if (_strat_cli_keys is not None and sid in _strat_cli_keys) else strategy_cli_key(sid),
        "stage_label": i18n.choose("Entrada habilitada", "Entry enabled") if stage == "technical_done" and investable else stage_label(stage),
        "stage_color": "green" if stage == "technical_done" and investable else stage_color(stage),
        "needs_deep_review": 1 if needs_rev else 0,
        "review_kind": review_kind,
        "review_kind_label": review_kind_label(review_kind),
        "can_add_watchlist": bool(has_deep and not deep_expired),
        "can_run_technical": bool(valuation_available and not veto),
        "can_rerun_deep": can_rerun or upgrade,
        "can_upgrade_deep": upgrade,
        "entry_veto": veto,
        "is_investable": investable,
        "can_add_portfolio_recommended": investable,
        "allowed_action": allowed_action,
        "allowed_action_label": action_label(allowed_action),
        "allowed_action_url": action_url,
        "freshness": {
            "fast_age_days": fast_age,
            "fast_expired": fast_expired,
            "fast_version_outdated": fast_ver_old,
            "deep_age_days": deep_age,
            "deep_max_days": deep_max,
            "deep_expired": deep_expired,
            "deep_version_outdated": deep_ver_old,
            "technical_age_days": tech_age,
            "technical_max_days": fcfg["technical_max_days"],
            "technical_expired": tech_expired,
            "technical_version_outdated": tech_ver_old,
        },
    }


def get_pair_state(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    as_of: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Single function to read the authoritative state + allowed action of `(cik, strategy_id)`."""
    sid = normalize_strategy_id(strategy_id, allow_external=False)
    if not sid or sid in ("EXTERNAL", "UNASSIGNED"):
        return None
    ck = str(cik).strip().zfill(10)
    r = conn.execute(
        "SELECT s.*, c.ticker, c.name, c.industry, c.sic "
        "FROM company_strategy_state s JOIN company c ON c.cik = s.cik "
        "WHERE s.cik = ? AND s.strategy_id = ?",
        (ck, sid),
    ).fetchone()
    if r is None:
        return None
    return enrich_state_row(dict(r), as_of=as_of, conn=conn)


def list_states(
    conn: sqlite3.Connection,
    strategy_id: Optional[str] = None,
    stage: Optional[str] = None,
    investable_only: bool = False,
    with_deep_only: bool = False,
    as_of: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Lists authoritative `(cik, strategy_id)` states from `company_strategy_state`."""
    where = ["1=1"]
    params: List[Any] = []
    if strategy_id:
        sid = normalize_strategy_id(strategy_id, allow_external=False)
        if sid:
            where.append("s.strategy_id = ?")
            params.append(sid)
    if stage:
        where.append("s.stage = ?")
        params.append(stage)
    if investable_only:
        where.append("s.is_investable = 1")
    if with_deep_only:
        where.append("s.current_analysis_id IS NOT NULL")
    rows = conn.execute(
        "SELECT s.*, c.ticker, c.name, c.industry, c.sic "
        "FROM company_strategy_state s JOIN company c ON c.cik = s.cik "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY c.ticker, s.strategy_id",
        tuple(params),
    ).fetchall()
    fcfg = freshness_config()
    vers = active_versions()
    today = _today_iso(as_of)
    from src.deep.llm import is_llm_enabled

    llm_on = is_llm_enabled(conn)
    vetos = fast_entry_vetos_map(conn, today)

    aids = sorted({int(r["current_analysis_id"]) for r in rows if r["current_analysis_id"] is not None})
    val_avail_aids: set = set()
    if aids:
        marks = ",".join("?" for _ in aids)
        for ar in conn.execute(
            f"SELECT DISTINCT analysis_id FROM scenario WHERE analysis_id IN ({marks}) AND name='base' AND value_low>0 "
            f"UNION "
            f"SELECT DISTINCT analysis_id FROM result WHERE analysis_id IN ({marks}) AND name='numbers' "
            f"AND json_extract(content, '$.comparison.weighted_value')>0",
            (*aids, *aids),
        ).fetchall():
            val_avail_aids.add(int(ar[0]))

    tpids = sorted({int(r["current_technical_plan_id"]) for r in rows if r["current_technical_plan_id"] is not None})
    tech_ceilings: Dict[int, Optional[float]] = {}
    if tpids:
        marks = ",".join("?" for _ in tpids)
        for tr in conn.execute(
            f"SELECT id, max_acceptable_price FROM technical_plan WHERE id IN ({marks})",
            tuple(tpids),
        ).fetchall():
            tech_ceilings[int(tr["id"])] = tr["max_acceptable_price"]

    unique_sids = {str(r["strategy_id"]) for r in rows if r["strategy_id"]}
    strat_labels = {s: strategy_label(s) for s in unique_sids}
    strat_cli_keys = {s: strategy_cli_key(s) for s in unique_sids}

    states = [
        enrich_state_row(
            dict(r),
            as_of=as_of,
            conn=conn,
            _fcfg=fcfg,
            _vers=vers,
            _llm_enabled=llm_on,
            _vetos=vetos,
            _val_avail_aids=val_avail_aids,
            _tech_ceilings=tech_ceilings,
            _strat_labels=strat_labels,
            _strat_cli_keys=strat_cli_keys,
        )
        for r in rows
    ]
    return [state for state in states if state["is_investable"]] if investable_only else states


def list_investable_pairs(conn: sqlite3.Connection, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
    """Pairs that have completed FAST + DEEP + valid Technical (eligible for recommended Portfolio dropdown)."""
    return list_states(conn, investable_only=True, as_of=as_of)


def list_watchlist_eligible_pairs(conn: sqlite3.Connection, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
    """Pairs with a finished DEEP analysis (eligible for Watchlist)."""
    rows = list_states(conn, with_deep_only=True, as_of=as_of)
    return [r for r in rows if r["can_add_watchlist"]]


# ---------------------------------------------------------------------------
# Closed catalog of recommended user tasks (points 33, 42, 62)
# ---------------------------------------------------------------------------

def recommended_tasks(conn: sqlite3.Connection, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
    """Closed catalog of 6 non-nagging user tasks; every item links to its single execution page."""
    today = _today_iso(as_of)
    fcfg = freshness_config()
    vers = active_versions()
    tasks: List[Dict[str, Any]] = []

    # 1. Revisar Macro (Actualización general) if missing or > macro_max_days
    macro_row = conn.execute(
        "SELECT cutoff, alert_level, alert_label, payload_json FROM macro_snapshot WHERE complete = 1 "
        "ORDER BY cutoff DESC LIMIT 1"
    ).fetchone()
    incomplete_row = conn.execute(
        "SELECT cutoff, payload_json FROM macro_snapshot WHERE complete = 0 AND cutoff > ? ORDER BY cutoff DESC LIMIT 1",
        (macro_row["cutoff"] if macro_row else "",),
    ).fetchone()
    macro_age = _days_between(macro_row["cutoff"], today) if macro_row else None
    if incomplete_row is not None:
        missing = ", ".join(json.loads(incomplete_row["payload_json"]).get("incomplete_series") or [])
        tasks.append({
            "kind": "macro_incomplete",
            "priority": 1,
            "severity": "amber",
            "title": i18n.choose("Lectura Macro incompleta", "Incomplete Macro reading"),
            "detail": i18n.choose(
                f"El corte del {incomplete_row['cutoff']} no puede probar la vigencia de: {missing}. "
                f"Los tramos y avisos siguen el último cálculo completo"
                + (f" ({macro_row['cutoff']})." if macro_row else "; aún no hay ninguno."),
                f"The {incomplete_row['cutoff']} reading cannot prove these series are current: {missing}. "
                f"Tranches and alerts follow the last complete reading"
                + (f" ({macro_row['cutoff']})." if macro_row else "; there is none yet."),
            ),
            "url": "/macro",
            "cta": i18n.choose("Ir a Macro", "Go to Macro"),
        })
    elif macro_row is None or (macro_age is not None and macro_age > fcfg["macro_max_days"]):
        tasks.append({
            "kind": "macro_update",
            "priority": 1,
            "severity": "amber",
            "title": i18n.choose(
                "Ejecutar Actualización general (Macro y empresas seguidas)",
                "Run General Update (Macro & tracked companies)",
            ),
            "detail": (
                i18n.choose("Todavía no hay corte Macro registrado.", "No Macro snapshot recorded yet.")
                if macro_row is None
                else i18n.choose(
                    f"El último corte Macro tiene {macro_age} días (recomendado cada {fcfg['macro_max_days']} días).",
                    f"The latest Macro snapshot is {macro_age} days old (recommended every {fcfg['macro_max_days']} days).",
                )
            ),
            "url": "/macro",
            "cta": i18n.choose("Ir a Macro", "Go to Macro"),
        })

    # 2. Actualizar FAST de <Estrategia> if stale (> 45d), version outdated, or suggested by Macro
    macro_suggested_strats, transition = _macro_fast_suggestions(conn, macro_row)
    for sid in valid_strategy_ids():
        fr = _latest_fast_run_for_strategy(conn, sid)
        lbl = strategy_label(sid, conn=conn)
        if fr is None:
            tasks.append({
                "kind": "run_fast",
                "priority": 2,
                "severity": "blue",
                "strategy_id": sid,
                "title": i18n.choose(f"Lanzar FAST de {lbl}", f"Run FAST for {lbl}"),
                "detail": i18n.choose(
                    f"Aún no existe ningún corte FAST guardado para {lbl}.",
                    f"No saved FAST run for {lbl} yet.",
                ),
                "url": "/fast",
                "cta": i18n.choose("Ir a FAST", "Go to FAST"),
            })
            continue
        age = _days_between(fr["data_cutoff"], today)
        ver_old = version_outdated(fr["strategy_version"], vers["fast"].get(sid))
        reasons = []
        if age is not None and age > fcfg["fast_max_days"]:
            reasons.append(i18n.choose(
                f"el último corte tiene {age} días (máx. {fcfg['fast_max_days']})",
                f"the latest cutoff is {age} days old (max {fcfg['fast_max_days']})",
            ))
        if ver_old:
            reasons.append(i18n.choose(
                f"hay una nueva versión de la estrategia (v{vers['fast'].get(sid)})",
                f"there is a new strategy version (v{vers['fast'].get(sid)})",
            ))
        if sid in macro_suggested_strats and (
            fr["data_cutoff"] < transition["cutoff"]
            or (fr["data_cutoff"] == transition["cutoff"] and fr["imported_at"] < transition["created_at"])
        ):
            reasons.append(i18n.choose(
                "cambió el nivel de alerta Macro y subió el peso orientativo de esta estrategia",
                "the Macro alert level changed and this strategy's indicative weight increased",
            ))
        if reasons:
            conj = i18n.choose(" y ", " and ")
            tasks.append({
                "kind": "run_fast",
                "priority": 2,
                "severity": "amber" if (ver_old or (age or 0) > fcfg["fast_max_days"]) else "blue",
                "strategy_id": sid,
                "title": i18n.choose(f"Actualizar FAST de {lbl}", f"Refresh FAST for {lbl}"),
                "detail": i18n.choose("Conviene rehacer el filtro porque ", "Worth re-running the screen because ") + conj.join(reasons) + ".",
                "url": "/fast",
                "cta": i18n.choose("Ir a FAST", "Go to FAST"),
            })

    # 3 & 4 & 5. Per-company tasks from company_strategy_state (targeted queries: avoid hydrating 1,300+ rows)
    from src.portfolio.config import load as load_portfolio_cfg

    near_ceiling_mult = 1.0 + float(load_portfolio_cfg()["watchlist"]["near_ceiling_pct"])
    deep_states = list_states(conn, with_deep_only=True, as_of=today)
    deep_states_by_pair = {(s["cik"], s["strategy_id"]): s for s in deep_states}
    auto_cand_rows = conn.execute(
        "SELECT s.cik, s.strategy_id, c.ticker "
        "FROM company_strategy_state s JOIN company c ON c.cik = s.cik "
        "WHERE s.stage = 'fast_candidate' AND s.fast_gate = 'auto' "
        "ORDER BY COALESCE(s.fast_combined, 0) DESC, c.ticker, s.strategy_id"
    ).fetchall()
    new_deep_candidates = [
        {"cik": r["cik"], "ticker": (r["ticker"] or r["cik"]).upper(), "strategy_label": strategy_label(r["strategy_id"])}
        for r in auto_cand_rows
    ]
    for s in deep_states:
        if s["needs_deep_review"] and s["current_analysis_id"]:
            tasks.append({
                "kind": "review_deep",
                "priority": 1,
                "severity": "red",
                "cik": s["cik"],
                "ticker": s["ticker"],
                "strategy_id": s["strategy_id"],
                "title": i18n.choose(
                    f"Revisar DEEP de {s['ticker']} ({s['strategy_label']})",
                    f"Review DEEP for {s['ticker']} ({s['strategy_label']})",
                ),
                "detail": (
                    i18n.choose(
                        f"Análisis DEEP caducado ({s['freshness']['deep_age_days']} días).",
                        f"DEEP analysis expired ({s['freshness']['deep_age_days']} days old).",
                    )
                    if s["freshness"]["deep_expired"]
                    else i18n.choose(
                        "Hay disparadores objetivos abiertos sobre esta empresa.",
                        "There are open objective triggers on this company.",
                    )
                ),
                "url": f"/deep/{s['current_analysis_id']}",
                "cta": i18n.choose("Abrir DEEP", "Open DEEP"),
            })
        elif s["can_run_technical"] and not s["current_technical_plan_id"]:
            # 2-stage Watchlist harmony: skip nagging for Technical when price is clearly above DEEP ceiling (> +5%)
            aid_cur = s["current_analysis_id"]
            skip_far_above = False
            if aid_cur:
                px_r = conn.execute(
                    "SELECT price_usd FROM tracking_snapshot WHERE cik=? AND price_usd IS NOT NULL "
                    "ORDER BY as_of DESC LIMIT 1",
                    (s["cik"],),
                ).fetchone()
                cur_px = float(px_r["price_usd"]) if px_r else None
                if cur_px is None:
                    a_px = conn.execute("SELECT price FROM analysis WHERE id=?", (aid_cur,)).fetchone()
                    cur_px = float(a_px["price"]) if (a_px and a_px["price"]) else None
                sc_b = conn.execute(
                    "SELECT value_low FROM scenario WHERE analysis_id=? AND name='base' LIMIT 1", (aid_cur,)
                ).fetchone()
                num_w = conn.execute(
                    "SELECT json_extract(content, '$.comparison.weighted_value') AS wv "
                    "FROM result WHERE analysis_id=? AND name='numbers' LIMIT 1", (aid_cur,)
                ).fetchone()
                from src.deep.valuation import maximum_acceptable_price

                ceiling = maximum_acceptable_price(sc_b["value_low"] if sc_b else None, num_w["wv"] if num_w else None)
                if cur_px and ceiling and cur_px > ceiling * near_ceiling_mult:
                    skip_far_above = True
            if not skip_far_above:
                tasks.append({
                    "kind": "run_technical",
                    "priority": 3,
                    "severity": "blue",
                    "cik": s["cik"],
                    "ticker": s["ticker"],
                    "strategy_id": s["strategy_id"],
                    "title": i18n.choose(
                        f"Análisis técnico de {s['ticker']} ({s['strategy_label']})",
                        f"Technical analysis for {s['ticker']} ({s['strategy_label']})",
                    ),
                    "detail": i18n.choose(
                        "DEEP completado y cerca o bajo precio máximo. El análisis técnico propone los tramos de entrada.",
                        "DEEP complete and near or below max price. Technical analysis outlines staged entry tranches.",
                    ),
                    "url": f"/technical?ticker={s['ticker']}&strategy={s['strategy_id']}",
                    "cta": i18n.choose("Ir a Análisis técnico", "Go to Technical"),
                })

    if new_deep_candidates:
        sample = ", ".join(f"{c['ticker']} ({c['strategy_label']})" for c in new_deep_candidates[:4])
        extra = (
            i18n.choose(f" y {len(new_deep_candidates) - 4} más", f" and {len(new_deep_candidates) - 4} more")
            if len(new_deep_candidates) > 4 else ""
        )
        tasks.append({
            "kind": "run_deep",
            "priority": 3,
            "severity": "blue",
            "title": i18n.choose(
                f"Analizar DEEP ({len(new_deep_candidates)} candidata(s) FAST)",
                f"Run DEEP ({len(new_deep_candidates)} FAST candidate(s))",
            ),
            "detail": i18n.choose(
                f"Seleccionadas automáticamente sin DEEP aún: {sample}{extra}.",
                f"Auto-selected without DEEP yet: {sample}{extra}.",
            ),
            "url": "/fast",
            "cta": i18n.choose("Ver candidatas en FAST", "View candidates in FAST"),
        })

    # 5b. Overextension technical-exit tasks for open Portfolio positions (vProf < threshold -> run/check Technical)
    ov_rows = conn.execute(
        "SELECT e.cik, e.strategy_id, e.ticker, e.event_type, e.event_date, e.title, e.payload_json "
        "FROM monitoring_event e "
        "JOIN portfolio_position p ON p.cik = e.cik AND p.strategy_id = e.strategy_id AND p.status = 'open' "
        "WHERE e.event_type IN ('overextension_watch', 'overextension_step1', 'overextension_exit') "
        "AND e.status IN ('unread', 'read') "
        "ORDER BY CASE e.event_type WHEN 'overextension_exit' THEN 0 WHEN 'overextension_step1' THEN 1 ELSE 2 END, "
        "e.event_date DESC, e.id DESC"
    ).fetchall()
    seen_ov_pairs = set()
    for ovr in ov_rows:
        pair_key = (ovr["cik"], ovr["strategy_id"])
        if pair_key in seen_ov_pairs:
            continue
        seen_ov_pairs.add(pair_key)
        tk = (ovr["ticker"] or ovr["cik"]).upper()
        sid = ovr["strategy_id"]
        lbl = strategy_label(sid)
        et = ovr["event_type"]
        try:
            pl = json.loads(ovr["payload_json"] or "{}")
        except Exception:
            pl = {}
        fast_cut = str(pl.get("fast_cutoff") or ovr["event_date"] or "")
        st = deep_states_by_pair.get(pair_key)
        tech_cut = (st.get("technical_cutoff") or "") if st else ""
        tech_expired = bool((st.get("freshness") or {}).get("technical_expired")) if st else True
        has_fresh_tech = bool(st and st.get("current_technical_plan_id") and not tech_expired and tech_cut >= fast_cut)
        if et in ("overextension_exit", "overextension_step1"):
            is_final = et == "overextension_exit"
            tasks.append({
                "kind": "run_technical_exit",
                "priority": 1,
                "severity": "red" if is_final else "amber",
                "cik": ovr["cik"],
                "ticker": tk,
                "strategy_id": sid,
                "title": (
                    i18n.choose(f"Revisar salida definitiva de {tk} ({lbl})", f"Review final exit for {tk} ({lbl})")
                    if is_final else i18n.choose(f"Revisar 1.er escalón de salida de {tk} ({lbl})", f"Review 1st exit step for {tk} ({lbl})")
                ),
                "detail": ovr["title"] or i18n.choose(
                    "Sobreextensión con señal técnica de salida activada.",
                    "Overextension with technical exit signal triggered.",
                ),
                "url": f"/company/{tk}?strategy={sid}&tab=tecnico" if has_fresh_tech else f"/technical?ticker={tk}&strategy={sid}",
                "cta": i18n.choose("Ver salida en Técnico", "View exit in Technical") if has_fresh_tech else i18n.choose("Actualizar Técnico", "Refresh Technical"),
            })
        elif not has_fresh_tech:
            vprof_v = pl.get("vprof")
            vprof_th = pl.get("vprof_threshold")
            vp_txt = f" (vProf {float(vprof_v):.1f} < {float(vprof_th):.0f})" if (vprof_v is not None and vprof_th is not None) else ""
            tasks.append({
                "kind": "run_technical_exit",
                "priority": 2,
                "severity": "amber",
                "cik": ovr["cik"],
                "ticker": tk,
                "strategy_id": sid,
                "title": i18n.choose(f"Análisis técnico de salida de {tk} ({lbl})", f"Technical exit analysis for {tk} ({lbl})"),
                "detail": i18n.choose(
                    f"Valoración exigente{vp_txt} en cartera. Ejecuta el análisis técnico para fijar los 2 escalones de salida por tendencia.",
                    f"Stretched valuation{vp_txt} in portfolio. Run technical analysis to set the 2 trend exit steps.",
                ),
                "url": f"/technical?ticker={tk}&strategy={sid}",
                "cta": i18n.choose("Ir a Análisis técnico", "Go to Technical"),
            })

    # 6. Volatility notice linking to Watchlist when Macro alert >= 2 (Tensión / Pánico)
    if macro_row and int(macro_row["alert_level"] or 0) >= 2:
        wl_cnt = int(conn.execute("SELECT COUNT(*) FROM watchlist_item WHERE status = 'active'").fetchone()[0])
        if wl_cnt > 0:
            tasks.append({
                "kind": "review_watchlist",
                "priority": 2,
                "severity": "red" if int(macro_row["alert_level"]) >= 3 else "amber",
                "title": i18n.choose(
                    f"Volatilidad alta ({macro_row['alert_label']})",
                    f"Elevated volatility ({macro_row['alert_label']})",
                ),
                "detail": i18n.choose(
                    f"El mercado está tenso; consulta tus {wl_cnt} empresa(s) en Watchlist por si alguna ha bajado a precio atractivo.",
                    f"The market is stressed; check your {wl_cnt} Watchlist company(ies) in case any entered attractive range.",
                ),
                "url": "/watchlist",
                "cta": i18n.choose("Abrir Watchlist", "Open Watchlist"),
            })

    _sev_rank = {"red": 0, "amber": 1, "blue": 2, "green": 3, "none": 4}
    tasks.sort(key=lambda t: (_sev_rank.get(t.get("severity", "none"), 9), t["priority"], t["title"]))
    return tasks


# ---------------------------------------------------------------------------
# Importing FAST, Macro & Technical artifacts into SQLite (no more UI disk reads)
# ---------------------------------------------------------------------------

def _macro_fast_suggestions(conn, latest):
    if latest is None:
        return set(), None
    previous = conn.execute(
        "SELECT cutoff, payload_json FROM macro_snapshot WHERE cutoff < ? AND alert_level <> ? AND complete = 1 "
        "ORDER BY cutoff DESC LIMIT 1", (latest["cutoff"], latest["alert_level"]),
    ).fetchone()
    if previous is None:
        return set(), None
    transition = conn.execute(
        "SELECT cutoff, created_at, payload_json FROM macro_snapshot WHERE cutoff > ? AND cutoff <= ? AND complete = 1 "
        "ORDER BY cutoff LIMIT 1", (previous["cutoff"], latest["cutoff"]),
    ).fetchone()
    before = (json.loads(previous["payload_json"]).get("allocation") or {}).get("suggested_weights") or {}
    after = (json.loads(transition["payload_json"]).get("allocation") or {}).get("suggested_weights") or {}
    return {sid for sid in valid_strategy_ids() if sid in before and sid in after and after[sid] > before[sid]}, transition


_BIAS_GROUP_LABELS: Dict[str, Tuple[str, str]] = {
    "universe": ("Universo", "Universe"),
    "survivors": ("Supervivientes", "Survivors"),
    "scored": ("Puntuadas", "Scored"),
    "selected": ("Seleccionadas", "Selected"),
    "top_decile": ("Top 10 %", "Top 10%"),
    "top_10": ("Top 10", "Top 10"),
    "top_20": ("Top 20", "Top 20"),
    "top_30": ("Top 30", "Top 30"),
    "manual": ("Zona manual", "Manual zone"),
    "blocked": ("Descartadas", "Discarded"),
}

_BIAS_METRIC_LABELS: Dict[str, Tuple[str, str, str]] = {
    "count": ("Número de empresas", "Number of companies", "int"),
    "market_cap_usd_median": ("Capitalización mediana", "Median market cap", "musd"),
    "revenue_ttm_median": ("Ingresos 12m (mediana)", "Revenue TTM (median)", "musd"),
    "revenue_cagr_3y_median": ("Crecimiento ingresos 3a (mediana)", "Revenue growth 3y (median)", "pct"),
    "revenue_growth_ttm_yoy_median": ("Crecimiento ingresos 12m (mediana)", "Revenue growth TTM (median)", "pct"),
    "roic_median": ("ROIC mediano", "Median ROIC", "pct"),
    "operating_margin_median": ("Margen operativo mediano", "Median operating margin", "pct"),
    "fcf_margin_median": ("Margen FCF mediano", "Median FCF margin", "pct"),
    "dividend_payers_share": ("Empresas con dividendo", "Dividend payers", "pct"),
    "dividend_yield_median": ("Rentabilidad por dividendo (mediana)", "Dividend yield (median)", "pct"),
    "dividend_yield_mean": ("Rentabilidad por dividendo (media)", "Dividend yield (mean)", "pct"),
    "shareholder_yield_median": ("Retorno al accionista (mediana)", "Shareholder yield (median)", "pct"),
    "shareholder_yield_mean": ("Retorno al accionista (media)", "Shareholder yield (mean)", "pct"),
    "quality_median": ("Calidad mediana", "Median quality", "num1"),
    "valuation_median": ("Valoración mediana", "Median valuation", "num1"),
    "combined_median": ("Puntuación combinada mediana", "Median combined score", "num1"),
    "net_debt_to_ebitda_median": ("Deuda neta / EBITDA (mediana)", "Net debt / EBITDA (median)", "num1"),
    "beta_median": ("Beta mediana", "Median beta", "num2"),
    "age_years_median": ("Antigüedad cotizada (años)", "Years listed", "num1"),
    "profitability_share": ("Empresas rentables", "Profitable companies", "pct"),
    "positive_fcf_share": ("Con flujo de caja positivo", "Positive free cash flow", "pct"),
}


def localize_bias_html(bias_html: str, lang: Optional[str] = None) -> str:
    """Display saved FAST cohorts in either language without rewriting historical runs."""
    if not bias_html:
        return ""
    to_en = i18n.active_lang(lang) == "en"
    # All imports include this heading. Never interpret a localized decimal as a thousands separator.
    source_en = "Active thresholds: minimum quality " in bias_html or "<th>Indicator</th>" in bias_html
    if source_en == to_en:
        return bias_html
    out = bias_html
    phrases = [
        ("Umbrales activos: calidad mínima ", "Active thresholds: minimum quality "),
        (" · selección automática ", " · automatic selection "),
        (" · zona manual ", " · manual zone "),
        ("Empresas seleccionables (automáticas y manuales)", "Eligible companies (automatic and manual)"),
        ("<th>Indicador</th>", "<th>Indicator</th>"),
        ("<th>Empresa</th><th>Puerta</th><th class='text-end'>Combinada</th><th class='text-end'>Calidad</th>",
         "<th>Company</th><th>Gate</th><th class='text-end'>Combined</th><th class='text-end'>Quality</th>"),
        (">Automática<", ">Automatic<"),
        (">Sí<", ">Yes<"),
    ]
    for es, en in phrases:
        out = out.replace(es, en) if to_en else out.replace(en, es)
    for es, en in [*_BIAS_GROUP_LABELS.values(), *((es, en) for es, en, _ in _BIAS_METRIC_LABELS.values())]:
        src, dst = (es, en) if to_en else (en, es)
        out = out.replace(f">{src}<", f">{dst}<")
        out = out.replace(f"<strong>{src}:</strong>", f"<strong>{dst}:</strong>")

    def _number(m: re.Match) -> str:
        prefix, inner, suffix = m.groups()
        t = inner.strip()
        if to_en and t.endswith(" M$"):
            sign = "-" if t.startswith("-") else ""
            t = sign + "$" + t.removeprefix("-")[:-3].replace(".", ",") + "M"
        elif not to_en and re.fullmatch(r"-?\$[\d,]+M", t):
            t = t[:-1].replace("$", "").replace(",", ".") + " M$"
        elif re.fullmatch(r"-?[\d.,]+(?: ?%)?", t):
            t = t.translate(str.maketrans(".,", ",."))
            t = t.replace(" %", "%") if to_en else t.replace("%", " %")
        return f"{prefix}{t}{suffix}"

    return re.sub(r"(<td class=['\"][^'\"]*\bnum\b[^'\"]*['\"]>)([^<]+)(</td>)", _number, out)


def _bias_label(key: str) -> Tuple[str, str]:
    """(label in the active language, value kind) of a bias metric."""
    if key in _BIAS_METRIC_LABELS:
        es, en, kind = _BIAS_METRIC_LABELS[key]
        return i18n.choose(es, en), kind
    return key.replace("_", " ").capitalize(), "auto"


def _fmt_bias_val(key: str, val: Any, kind: str = "auto") -> str:
    """A bias table cell, written with the number format of the active language."""
    if val is None or val == "":
        return "—"
    if isinstance(val, bool):
        return i18n.choose("Sí", "Yes") if val else "No"
    if isinstance(val, (int, float)):
        fv = float(val)
        if kind == "int" or key.endswith("_count") or key == "count":
            return i18n.fmt_num(fv, 0)
        if kind == "musd" or "market_cap" in key or ("usd" in key and abs(fv) >= 1e5):
            return i18n.fmt_usd_m(fv, 0)
        if kind == "pct" or key.endswith(("_share", "_pct", "_yield_median", "_margin_median", "_cagr_3y_median", "_yoy_median")):
            return i18n.fmt_pct(fv, 1)
        if kind == "num2":
            return i18n.fmt_num(fv, 2)
        return i18n.fmt_num(fv, 1)
    if isinstance(val, dict):
        pairs = []
        for sk, sv in list(val.items())[:5]:
            s_txt = i18n.fmt_pct(sv, 1) if isinstance(sv, float) and 0 <= sv <= 1 else str(sv)
            pairs.append(f"{sk}: {s_txt}")
        return " · ".join(pairs)
    return str(val)


def _render_bias_html(bias_report: Any, scores_payload: Dict[str, Any], sel_cfg: Dict[str, Any]) -> str:
    """Comparison table of FAST cohort statistics + selectable companies, in the language active at import."""
    ch = i18n.choose
    auto_t = float(sel_cfg["auto_threshold"])
    manual_t = float(sel_cfg["manual_threshold"])
    qmin = float(sel_cfg["min_quality"])
    parts: List[str] = [
        "<p class='small text-secondary mb-3'>"
        + ch(f"Umbrales activos: calidad mínima <strong>{qmin:g}</strong> · "
             f"selección automática <strong>≥ {auto_t:g}</strong> · zona manual <strong>{manual_t:g}–{auto_t:g}</strong>.",
             f"Active thresholds: minimum quality <strong>{qmin:g}</strong> · "
             f"automatic selection <strong>≥ {auto_t:g}</strong> · manual zone <strong>{manual_t:g}–{auto_t:g}</strong>.")
        + "</p>"
    ]
    if isinstance(bias_report, dict):
        cohort_keys = [k for k, v in bias_report.items() if isinstance(v, dict) and k in _BIAS_GROUP_LABELS]
        if not cohort_keys:
            cohort_keys = [
                k for k, v in bias_report.items()
                if isinstance(v, dict) and any(isinstance(sv, (int, float)) for sv in v.values())
            ]
        if cohort_keys:
            metric_keys: List[str] = []
            for ck in cohort_keys:
                for mk, mv in bias_report[ck].items():
                    if isinstance(mv, (int, float, bool)) or mv is None:
                        if mk not in metric_keys:
                            metric_keys.append(mk)
            if metric_keys:
                parts.append("<div class='table-responsive mb-3'><table class='table table-sm align-middle mb-0'>")
                parts.append(f"<thead><tr><th>{ch('Indicador', 'Indicator')}</th>")
                for ck in cohort_keys:
                    grp = _BIAS_GROUP_LABELS.get(ck)
                    col_lbl = ch(*grp) if grp else ck.replace("_", " ").capitalize()
                    parts.append(f"<th class='text-end'>{html.escape(col_lbl)}</th>")
                parts.append("</tr></thead><tbody>")
                for mk in metric_keys:
                    mlbl, mkind = _bias_label(mk)
                    parts.append(f"<tr><td class='small'>{html.escape(mlbl)}</td>")
                    for ck in cohort_keys:
                        cell = _fmt_bias_val(mk, bias_report[ck].get(mk), mkind)
                        parts.append(f"<td class='text-end small num'>{html.escape(cell)}</td>")
                    parts.append("</tr>")
                parts.append("</tbody></table></div>")

        # Remaining scalar or sector breakdown highlights
        extras: List[str] = []
        for k, v in bias_report.items():
            if k in cohort_keys or k in ("strategy_id", "data_cutoff", "generated_at"):
                continue
            lbl, kind = _bias_label(k)
            if isinstance(v, (int, float, str)):
                extras.append(f"<li><strong>{html.escape(lbl)}:</strong> {html.escape(_fmt_bias_val(k, v, kind))}</li>")
            elif isinstance(v, dict) and v:
                extras.append(f"<li><strong>{html.escape(lbl)}:</strong> {html.escape(_fmt_bias_val(k, v, kind))}</li>")
        if extras:
            parts.append("<ul class='small mb-3'>" + "".join(extras[:10]) + "</ul>")
    elif isinstance(bias_report, str) and bias_report.strip():
        lines = [ln.strip() for ln in bias_report.splitlines() if ln.strip()][:20]
        parts.append("<ul class='small mb-3'>" + "".join(f"<li>{html.escape(ln.lstrip('#-* '))}</li>" for ln in lines) + "</ul>")

    comps = scores_payload.get("companies") or []
    sel_rows = []
    for rec in comps:
        sel = rec.get("selection") or {}
        gate = str(sel.get("gate") or ("auto" if sel.get("selected") else "blocked")).lower()
        if gate in ("auto", "manual"):
            sel_rows.append((gate, rec.get("ticker", ""), rec.get("name", ""), sel.get("combined"), (rec.get("quality") or {}).get("score")))
    if sel_rows:
        parts.append(f"<div class='small fw-semibold mb-2'>{ch('Empresas seleccionables (automáticas y manuales)', 'Eligible companies (automatic and manual)')}</div>")
        parts.append("<div class='table-responsive'><table class='table table-sm align-middle mb-0'>")
        parts.append(f"<thead><tr><th>{ch('Empresa', 'Company')}</th><th>{ch('Puerta', 'Gate')}</th>"
                     f"<th class='text-end'>{ch('Combinada', 'Combined')}</th><th class='text-end'>{ch('Calidad', 'Quality')}</th></tr></thead><tbody>")
        for gate, tk, nm, comb, qual in sel_rows[:25]:
            badge = (f"<span class='pill pill-green'>{ch('Automática', 'Automatic')}</span>" if gate == "auto"
                     else "<span class='pill pill-blue'>Manual</span>")
            c_txt = i18n.fmt_num(float(comb), 1) if comb is not None else "—"
            q_txt = i18n.fmt_num(float(qual), 1) if qual is not None else "—"
            parts.append(
                f"<tr><td class='small'><strong>{html.escape(str(tk))}</strong> <span class='text-secondary'>{html.escape(str(nm))}</span></td>"
                f"<td>{badge}</td><td class='text-end small num'>{c_txt}</td><td class='text-end small num'>{q_txt}</td></tr>"
            )
        parts.append("</tbody></table></div>")
    return "\n".join(parts)


def import_fast_run_to_db(conn: sqlite3.Connection, run_dir: Path) -> Optional[int]:
    """Imports one FAST run directory (`run.json`, `company_scores.json`, `filter.json`) into SQLite."""
    rpath = Path(run_dir).resolve()
    scores_path = rpath / "company_scores.json"
    if not scores_path.is_file():
        return None
    run_meta = json.loads((rpath / "run.json").read_text(encoding="utf-8")) if (rpath / "run.json").is_file() else {}
    scores = json.loads(scores_path.read_text(encoding="utf-8"))

    raw_sid = run_meta.get("strategy_id") or scores.get("strategy_id") or ""
    sid = normalize_strategy_id(raw_sid, allow_external=False)
    if not sid or sid == EXTERNAL_STRATEGY_ID:
        return None
    cutoff = str(run_meta.get("data_cutoff") or scores.get("data_cutoff") or rpath.name[:10])[:10]
    strat_ver = str(run_meta.get("strategy_version") or scores.get("strategy_version") or "")
    commit_sha = str(run_meta.get("code_commit") or scores.get("code_commit") or "")
    cf_mod = str(((run_meta.get("companyfacts_zip") or {}).get("sec_last_modified")) or "")
    # Control cases and test cuts of a few issuers (`--limit`) never become the strategy's latest cut
    is_control = 1 if ("control_" in str(rpath).lower() or run_meta.get("universe_limit")) else 0

    # The thresholds the run itself applied (written by `score`); older runs did not record them
    sel_cfg = scores.get("selection_config")
    if not sel_cfg:
        try:
            sel_cfg = selection_config(sid)
        except KeyError:
            strat_ref = run_meta.get("strategy")
            if not strat_ref:
                return None
            from src.strategy import load as load_strategy
            sel_cfg = load_strategy(str(strat_ref))["selection"]
    qmin = float(sel_cfg["min_quality"])
    auto_t = float(sel_cfg["auto_threshold"])
    manual_t = float(sel_cfg["manual_threshold"])
    max_auto = int(sel_cfg["max_auto_companies"])

    # Build funnel counts from filter.json if present
    filter_counts: Dict[str, Any] = {}
    filter_meta: Dict[str, Any] = {}
    filter_by_cik: Dict[str, Dict[str, Any]] = {}
    fpath = rpath / "filter.json"
    if fpath.is_file():
        try:
            fdata = json.loads(fpath.read_text(encoding="utf-8"))
            filter_counts = dict(fdata.get("counts") or {})
            filter_meta = {k: fdata.get(k) for k in ("issuers", "with_facts")}
            for rec in fdata.get("companies") or []:
                ck = str(rec.get("cik") or "").zfill(10)
                if ck:
                    filter_by_cik[ck] = rec
        except Exception:
            pass

    bias_src = scores.get("bias_report")
    if not bias_src and (rpath / "bias_report.md").is_file():
        bias_src = (rpath / "bias_report.md").read_text(encoding="utf-8", errors="replace")
    bias_html = _render_bias_html(bias_src, scores, sel_cfg)

    # Check if run_dir already registered in fast_run
    existing = conn.execute("SELECT id FROM fast_run WHERE run_dir = ?", (stored_path(rpath),)).fetchone()
    if existing is None:
        # Also match by run_name + strategy_id + data_cutoff
        existing = conn.execute(
            "SELECT id FROM fast_run WHERE run_name = ? AND strategy_id = ? AND data_cutoff = ?",
            (rpath.name, sid, cutoff),
        ).fetchone()

    comps_in = scores.get("companies") or []
    auto_used = 0
    prepared: List[Dict[str, Any]] = []
    seen_ciks: set = set()
    for idx, rec in enumerate(comps_in, start=1):
        ck = str(rec.get("cik") or "").zfill(10)
        if not ck or ck in seen_ciks:
            continue
        seen_ciks.add(ck)
        tk = str(rec.get("ticker") or ck).upper()
        nm = str(rec.get("name") or tk)
        q_d = rec.get("quality") or {}
        v_d = rec.get("valuation") or {}
        sel_d = rec.get("selection") or {}
        cls_d = rec.get("classification") or {}
        ten_k_d = rec.get("ten_k_check") or {}
        ten_k_st = str(ten_k_d.get("status") if isinstance(ten_k_d, dict) else ten_k_d or "").strip()

        qual = q_d.get("score")
        comb = sel_d.get("combined")
        covered = bool(q_d.get("covered", True))
        if sel_d.get("gate") in ("auto", "manual", "blocked"):
            gate = sel_d["gate"]          # the run's own decision, with the thresholds of its strategy version
        else:                             # runs written before the gate was stored
            gate, auto_used = gate_for(qual, comb, covered, ten_k_st == "BLOCKED", sel_cfg, auto_used)

        pen_list = q_d.get("penalties") or []
        if isinstance(pen_list, list):
            pen_txt = "; ".join(
                f"{p.get('id', '')} {p.get('points', p.get('factor', ''))}".strip()
                if isinstance(p, dict) else str(p)
                for p in pen_list
            )
        else:
            pen_txt = str(pen_list or "")

        pillars = {}
        for pk, pv in (q_d.get("pillars") or {}).items():
            pillars[pk] = pv.get("score") if isinstance(pv, dict) else pv

        vprof = v_d.get("profitable_score")

        prepared.append({
            "cik": ck,
            "ticker": tk,
            "name": nm,
            "sic": str(rec.get("sic") or ""),
            "industry": str(cls_d.get("industry") or rec.get("industry") or ""),
            "rank": int(sel_d.get("rank") or idx),
            "passed_filter": 1,
            "failure_type": "",
            "failure_reasons": "",
            "gate": gate,
            "selected": 1 if gate == "auto" else 0,
            "covered": 1 if covered else 0,
            "quality": float(qual) if qual is not None else None,
            "quality_before_penalties": (float(q_d["quality_before_penalties"])
                                         if q_d.get("quality_before_penalties") is not None else None),
            "penalty_factor": float(q_d["penalty_factor"]) if q_d.get("penalty_factor") is not None else None,
            "valuation": float(v_d["score"]) if v_d.get("score") is not None else None,
            "vprof": float(vprof) if vprof is not None else None,
            "combined": float(comb) if comb is not None else None,
            "ten_k_check": ten_k_st,
            "business_model": str(cls_d.get("business_model") or ""),
            "life_cycle": str(cls_d.get("life_cycle_adjusted") or cls_d.get("life_cycle") or ""),
            "penalties": pen_txt,
            "reason": str(sel_d.get("reason") or ""),
            "pillars_json": json.dumps(pillars, ensure_ascii=False),
        })

    # Also keep failed filter rows ONLY for companies already tracked in Portfolio/Watchlist (for exit checks)
    tracked_ciks = {
        r["cik"]
        for r in conn.execute(
            "SELECT cik FROM portfolio_position WHERE status='open' UNION SELECT cik FROM watchlist_item WHERE status='active'"
        ).fetchall()
    }
    vetoed_ciks = {ck for ck, row in filter_by_cik.items() if row.get("failure_type") == "ENTRY_VETO"}
    for ck in sorted(tracked_ciks | vetoed_ciks):
        if ck in seen_ciks or ck not in filter_by_cik:
            continue
        frec = filter_by_cik[ck]
        if frec.get("passed"):
            continue
        seen_ciks.add(ck)
        prepared.append({
            "cik": ck,
            "ticker": str(frec.get("ticker") or ck).upper(),
            "name": str(frec.get("name") or frec.get("ticker") or ck),
            "sic": str(frec.get("sic") or ""),
            "industry": str(frec.get("industry") or ""),
            "rank": None,
            "passed_filter": 0,
            "failure_type": str(frec.get("failure_type") or "mandate"),
            "failure_reasons": "; ".join(str(x) for x in (frec.get("reasons") or [])[:4]),
            "gate": "blocked",
            "selected": 0,
            "covered": 0,
            "quality": None,
            "quality_before_penalties": None,
            "penalty_factor": None,
            "valuation": None,
            "vprof": None,
            "combined": None,
            "ten_k_check": "",
            "business_model": "",
            "life_cycle": "",
            "penalties": "",
            "reason": "; ".join(str(x) for x in (frec.get("reasons") or [])[:2]),
            "pillars_json": "{}",
        })

    summary = {
        "vprof_verified": True,
        "scored": sum(1 for r in prepared if r["passed_filter"] == 1),
        "selected": sum(1 for r in prepared if r["gate"] == "auto"),
        "manual_eligible": sum(1 for r in prepared if r["gate"] == "manual"),
        "blocked": sum(1 for r in prepared if r["passed_filter"] == 1 and r["gate"] == "blocked"),
        "auto_threshold": auto_t,
        "manual_threshold": manual_t,
        "min_quality": qmin,
        "max_auto_companies": max_auto,
        # Funnel: issuers of the universe snapshot -> with SEC facts -> past the hygiene (the strategy's universe,
        # the comparison group of the score) -> past the mandate (and entry veto) -> past distress (scored)
        "issuers": filter_meta.get("issuers"),
        "with_facts": filter_meta.get("with_facts"),
        "universe": scores.get("universe_size"),
        "hygiene_passed": scores.get("universe_size"),
        "mandate_passed": filter_counts.get("PASS", scores.get("survivors")),
        "survivors": scores.get("survivors"),
        "filter_counts": filter_counts,
        "distress_blocked": scores.get("distress_blocked"),
    }

    if existing is None:
        cur = conn.execute(
            "INSERT INTO fast_run (run_dir, run_name, strategy_id, strategy_key, strategy_version, "
            "data_cutoff, code_commit, companyfacts_modified, imported_at, summary_json, bias_html, is_control) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stored_path(rpath), rpath.name, sid, strategy_cli_key(sid), strat_ver,
                cutoff, commit_sha, cf_mod, _now(),
                json.dumps(summary, ensure_ascii=False), bias_html, is_control,
            ),
        )
        run_id = int(cur.lastrowid)
    else:
        run_id = int(existing["id"])
        conn.execute(
            "UPDATE fast_run SET run_name=?, strategy_id=?, strategy_key=?, strategy_version=?, "
            "data_cutoff=?, code_commit=?, imported_at=?, summary_json=?, bias_html=?, is_control=? WHERE id=?",
            (
                rpath.name, sid, strategy_cli_key(sid), strat_ver, cutoff, commit_sha, _now(),
                json.dumps(summary, ensure_ascii=False), bias_html, is_control, run_id,
            ),
        )

    # Excluded issuers are searchable but must not create pairs or enter the scored cohorts.
    exclusions = [
        [r["ticker"], cik, r.get("failure_type"), next(iter(r.get("reasons") or []), ""), bool(r.get("inflection"))]
        for cik, r in filter_by_cik.items() if not r.get("passed") and r.get("ticker")
    ]
    distressed = set(scores.get("distress_blocked") or [])
    exclusions.extend([r["ticker"], cik, "DISTRESS", "", False]
                      for cik, r in filter_by_cik.items() if r.get("ticker") in distressed)
    conn.execute("UPDATE fast_run SET exclusions_json=? WHERE id=?",
                 (json.dumps(exclusions, ensure_ascii=False), run_id))

    # A rerun of the same cut replaces its results, including resolved vetoes.
    conn.execute("DELETE FROM fast_company_result WHERE fast_run_id=?", (run_id,))
    historical = is_control or conn.execute(
        "SELECT 1 FROM fast_run WHERE is_control=0 AND data_cutoff>? LIMIT 1", (cutoff,)
    ).fetchone()
    for rec in prepared:
        if not historical or not conn.execute("SELECT 1 FROM company WHERE cik=?", (rec["cik"],)).fetchone():
            ensure_company(conn, rec["cik"], rec["ticker"], rec["name"], rec["sic"], rec["industry"])
        upsert(
            conn,
            "fast_company_result",
            {
                "fast_run_id": run_id,
                "cik": rec["cik"],
                "ticker": rec["ticker"],
                "name": rec["name"],
                "rank": rec["rank"],
                "passed_filter": rec["passed_filter"],
                "failure_type": rec["failure_type"],
                "failure_reasons": rec["failure_reasons"],
                "gate": rec["gate"],
                "selected": rec["selected"],
                "covered": rec["covered"],
                "quality": rec["quality"],
                "quality_before_penalties": rec["quality_before_penalties"],
                "penalty_factor": rec["penalty_factor"],
                "valuation": rec["valuation"],
                "vprof": rec["vprof"],
                "combined": rec["combined"],
                "ten_k_check": rec["ten_k_check"],
                "industry": rec["industry"],
                "business_model": rec["business_model"],
                "life_cycle": rec["life_cycle"],
                "penalties": rec["penalties"],
                "reason": rec["reason"],
                "pillars_json": rec["pillars_json"],
                "publication_json": json.dumps(filter_by_cik.get(rec["cik"], {}).get("publication") or {}),
            },
            ["fast_run_id", "cik"],
        )

    # Mark latest non-control run per strategy
    _refresh_latest_fast_flags(conn)
    conn.commit()
    return run_id


def _refresh_latest_fast_flags(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE fast_run SET is_latest = 0")
    for sid in known_strategy_ids(conn):
        row = conn.execute(
            "SELECT id FROM fast_run WHERE strategy_id = ? AND is_control = 0 "
            "ORDER BY data_cutoff DESC, id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        if row is not None:
            conn.execute("UPDATE fast_run SET is_latest = 1 WHERE id = ?", (row["id"],))


def _build_macro_charts_from_cache(cutoff: str, max_years: int = 10) -> Dict[str, Any]:
    """Reads cached FRED/Yahoo macro CSVs once at generation/import time to store chart series in DB."""
    import csv

    cache_dir = settings.CACHE_DIR / "macro"
    if not cache_dir.is_dir():
        return {}
    start_iso = (date.fromisoformat(cutoff) - timedelta(days=365 * max_years)).isoformat()

    def _read(fname: str) -> List[List[Any]]:
        p = cache_dir / fname
        if not p.is_file():
            return []
        pts: List[List[Any]] = []
        with p.open("r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                dt = (row.get("date") or row.get("datetime") or "").strip()[:10]
                if not dt or dt < start_iso or dt > cutoff:
                    continue
                raw_v = row.get("value") if "value" in row else row.get("close")
                try:
                    v = float(raw_v)
                    if v == v:
                        pts.append([dt, round(v, 4)])
                except (TypeError, ValueError):
                    continue
        return pts

    spy_all = _read("yahoo_SPY.csv")
    spy_sma200: List[List[Any]] = []
    closes: List[float] = []
    for dt, val in spy_all:
        closes.append(val)
        sma = round(sum(closes[-200:]) / 200.0, 2) if len(closes) >= 200 else None
        spy_sma200.append([dt, sma])

    return {
        "us10y": _read("fred_DGS10.csv"),
        "real10y": _read("fred_DFII10.csv"),
        "hy": _read("fred_BAMLH0A0HYM2.csv"),
        "bbb": _read("fred_BAMLC0A4CBBB.csv"),
        "curve": _read("fred_T10Y2Y.csv"),
        "vix": _read("yahoo_VIX.csv"),
        "vix3m": _read("yahoo_VIX3M.csv"),
        "spy": spy_all,
        "spy_sma200": spy_sma200,
    }


def save_macro_snapshot(
    conn: sqlite3.Connection,
    snap: Dict[str, Any],
    charts: Optional[Dict[str, Any]] = None,
) -> None:
    """Persists a macro snapshot and its chart series into `macro_snapshot`."""
    cutoff = str(snap.get("cutoff") or date.today().isoformat())[:10]
    tac = snap.get("tactical") or {}
    ch = charts if charts is not None else _build_macro_charts_from_cache(cutoff)
    upsert(
        conn,
        "macro_snapshot",
        {
            "cutoff": cutoff,
            "macro_config_version": str(snap.get("macro_config_version") or ""),
            "alert_level": int(tac.get("alert_level") or 0),
            "alert_label": str(tac.get("alert_label") or ""),
            "payload_json": snap,
            "technical_contract_json": snap.get("technical_contract") or {},
            "charts_json": ch,
            "explain_json": snap.get("llm_commentary"),
            "complete": 0 if snap.get("complete") is False else 1,
            "created_at": _now(),
        },
        ["cutoff"],
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Retention policy cleanup (Decision D3 / point 45)
# ---------------------------------------------------------------------------

def delete_analysis(conn: sqlite3.Connection, aid: int) -> None:
    """Deletes one DEEP analysis and every row that hangs from it (never `llm_call` or `reading`)."""
    conn.execute("UPDATE company_strategy_state SET current_analysis_id = NULL WHERE current_analysis_id = ?", (aid,))
    conn.execute("UPDATE company_strategy_state SET in_progress_analysis_id = NULL WHERE in_progress_analysis_id = ?", (aid,))
    conn.execute(
        "UPDATE company_strategy_state SET current_technical_plan_id = NULL "
        "WHERE current_technical_plan_id IN (SELECT id FROM technical_plan WHERE analysis_id = ?)",
        (aid,),
    )
    conn.execute("DELETE FROM technical_plan WHERE analysis_id = ?", (aid,))
    conn.execute("DELETE FROM analysis_reconciliation WHERE prev_analysis_id = ? OR new_analysis_id = ?", (aid, aid))
    conn.execute("DELETE FROM review WHERE analysis_id = ?", (aid,))
    conn.execute("UPDATE monitoring_event SET resolved_by_analysis_id = NULL WHERE resolved_by_analysis_id = ?", (aid,))
    conn.execute("DELETE FROM rule_check WHERE rule_id IN (SELECT id FROM rule WHERE analysis_id = ?)", (aid,))
    conn.execute("DELETE FROM rule WHERE analysis_id = ?", (aid,))
    for tbl in ("signal", "argument", "scenario", "assumption", "projection", "result", "narrative"):
        conn.execute(f"DELETE FROM {tbl} WHERE analysis_id = ?", (aid,))
    conn.execute("DELETE FROM analysis WHERE id = ?", (aid,))


def cleanup_retention(
    conn: sqlite3.Connection,
    as_of: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Prune derived data using the windows in the monitoring configuration.
    - Keeps Portfolio (open & closed), active Watchlist, all DEEP analyses of Portfolio/Watchlist
      companies, `llm_call` / `reading`, latest FAST cohort per strategy, and the recent Macro history.
    - After `retention_days`, prunes:
      * non-tracked companies from older FAST cohorts (keeping rows of tracked companies for Seguimiento);
      * unfinished or untracked DEEP analyses + technical plans past the cutoff;
      * control runs not linked to tracked companies;
      * Macro snapshots older than `macro_retention_days`, always keeping the latest one.
    """
    today = date.fromisoformat(_today_iso(as_of))
    fcfg = freshness_config()
    retention_cutoff = (today - timedelta(days=fcfg["retention_days"])).isoformat()
    cutoff_macro = (today - timedelta(days=fcfg["macro_retention_days"])).isoformat()
    changes_before = conn.total_changes

    # Protected CIKs: any company ever in Portfolio or active in Watchlist
    protected_ciks = {
        r["cik"]
        for r in conn.execute(
            "SELECT cik FROM portfolio_position UNION SELECT cik FROM watchlist_item WHERE status = 'active'"
        ).fetchall()
    }

    # Protected analysis IDs: FINISHED non-control analyses of Portfolio/Watchlist companies,
    # every analysis that was ever the current one of its (CIK, strategy) (its projections are the original
    # predictions scored by the engine's track record), or analyses referenced by journal_trade_snapshot or
    # monitoring_event.
    from src.deep.current import ever_current_analyses

    protected_aids = {int(a["id"]) for a in ever_current_analyses(conn, exclude_controls=True)}
    protected_aids |= {
        int(r["id"])
        for r in conn.execute(
            "SELECT a.id FROM analysis a LEFT JOIN fast_run f ON f.id = a.fast_run_id "
            "WHERE a.stage = 'done' AND COALESCE(f.is_control, 0) = 0 AND a.cik IN ("
            "  SELECT cik FROM portfolio_position UNION SELECT cik FROM watchlist_item WHERE status = 'active'"
            ") "
            "UNION SELECT analysis_id AS id FROM journal_trade_snapshot WHERE analysis_id IS NOT NULL "
            "UNION SELECT resolved_by_analysis_id AS id FROM monitoring_event WHERE resolved_by_analysis_id IS NOT NULL"
        ).fetchall()
    }

    # 1. Untracked or abandoned DEEP analyses past the cutoff
    stale_analyses = [
        dict(r)
        for r in conn.execute(
            "SELECT a.id, a.cik, a.strategy_id, a.stage, a.cutoff, a.updated_at, COALESCE(f.is_control, 0) AS is_control "
            "FROM analysis a LEFT JOIN fast_run f ON f.id = a.fast_run_id"
        ).fetchall()
        if int(r["id"]) not in protected_aids
        and (
            int(r["is_control"]) == 1
            or (r["stage"] != "done" and str(r["updated_at"] or r["cutoff"] or "")[:10] < retention_cutoff)
            or (r["cik"] not in protected_ciks and str(r["cutoff"] or "")[:10] < retention_cutoff)
        )
    ]

    # 2. Old FAST company results (not latest cohort, not protected CIK, past the cutoff)
    stale_fast_rows = int(conn.execute(
        "SELECT COUNT(*) FROM fast_company_result fr "
        "JOIN fast_run f ON f.id = fr.fast_run_id "
        "WHERE f.is_latest = 0 AND f.data_cutoff < ? "
        "AND fr.cik NOT IN (SELECT cik FROM portfolio_position UNION SELECT cik FROM watchlist_item WHERE status = 'active')",
        (retention_cutoff,),
    ).fetchone()[0])

    # 3. Old Macro snapshots (always keep the latest)
    latest_macro = conn.execute("SELECT cutoff FROM macro_snapshot ORDER BY cutoff DESC LIMIT 1").fetchone()
    latest_macro_cut = latest_macro["cutoff"] if latest_macro else ""
    stale_macros = [
        r["cutoff"]
        for r in conn.execute(
            "SELECT cutoff FROM macro_snapshot WHERE cutoff < ? AND cutoff != ?",
            (cutoff_macro, latest_macro_cut),
        ).fetchall()
    ]

    summary = {
        "dry_run": dry_run,
        "retention_cutoff": retention_cutoff,
        "cutoff_macro": cutoff_macro,
        "pruned_analyses": [a["id"] for a in stale_analyses],
        "pruned_fast_company_results": stale_fast_rows,
        "pruned_macro_snapshots": stale_macros,
        "pruned_fast_runs": [],
    }

    if dry_run:
        return summary

    # Delete stale analyses and their child rows (never touches `llm_call` or `reading`)
    for a in stale_analyses:
        delete_analysis(conn, int(a["id"]))

    # Prune old untracked FAST results
    conn.execute(
        "DELETE FROM fast_company_result WHERE fast_run_id IN ("
        "  SELECT id FROM fast_run WHERE is_latest = 0 AND data_cutoff < ?"
        ") AND cik NOT IN (SELECT cik FROM portfolio_position UNION SELECT cik FROM watchlist_item WHERE status = 'active')",
        (retention_cutoff,),
    )

    # Remove empty non-latest / control fast_run rows no longer referenced by analysis or fast_company_result
    empty_runs = [
        int(r["id"])
        for r in conn.execute(
            "SELECT f.id FROM fast_run f "
            "WHERE (f.is_control = 1 OR (f.is_latest = 0 AND f.data_cutoff < ?)) "
            "AND NOT EXISTS (SELECT 1 FROM analysis a WHERE a.fast_run_id = f.id) "
            "AND NOT EXISTS (SELECT 1 FROM fast_company_result fr WHERE fr.fast_run_id = f.id) "
            "AND (f.is_control = 1 OR NOT EXISTS (SELECT 1 FROM deep_selection ds WHERE ds.fast_run_id = f.id))",
            (retention_cutoff,),
        ).fetchall()
    ]
    for rid in empty_runs:
        conn.execute("UPDATE company_strategy_state SET latest_fast_run_id = NULL WHERE latest_fast_run_id = ?", (rid,))
        conn.execute("DELETE FROM deep_selection WHERE fast_run_id = ?", (rid,))
        conn.execute("DELETE FROM fast_run WHERE id = ?", (rid,))
    summary["pruned_fast_runs"] = empty_runs

    # Prune old macro snapshots
    for mcut in stale_macros:
        conn.execute("DELETE FROM macro_snapshot WHERE cutoff = ?", (mcut,))

    # Prune finished background_task logs past the cutoff
    conn.execute(
        "DELETE FROM background_task WHERE status != 'running' AND substr(started_at, 1, 10) < ?",
        (retention_cutoff,),
    )

    conn.commit()
    if conn.total_changes != changes_before:      # the states only change when something was pruned
        sync_all_states(conn, as_of=_today_iso(as_of))
    return summary
