"""Bridges DEEP (`data/federales.db`) and `src/macro/` into the input contract for `src/technical/`.

Zero manual copy-paste: companies are resolved by CIK, scenarios and `deep check` reviews come
directly from SQLite, and market climate comes from `macro_snapshot` (or live/cached evaluation).
"""
from datetime import date, timedelta
import json
import sqlite3
from typing import Any, Dict, List, Optional

from src.macro import engine as macro_engine
from src.macro.fetch import load_all_series
from src.technical.config import load


def list_deep_targets(conn: sqlite3.Connection, cutoff: str,
                      only: Optional[List[str]] = None,
                      strategy: Optional[str] = None) -> List[Dict[str, Any]]:
    """Returns current finished DEEP analyses up to `cutoff` (one per `(cik, strategy_id)`),
    under the single prevalence rule, optionally filtered by ticker/CIK and/or strategy."""
    from src.deep.current import current_analyses
    return [dict(r) for r in current_analyses(conn, cutoff=cutoff, only=only, strategy=strategy, exclude_controls=True)]


def preload_deep_bundles(
    conn: sqlite3.Connection,
    analysis_ids: List[int],
    cutoff: str,
) -> Dict[int, Dict[str, Any]]:
    """Batch-load all SQLite rows needed by `load_deep_context` and `deep_snapshot_for_pair`
    for many `analysis_id`s in 7 `IN (...)` queries instead of ~10*N individual queries."""
    uniq = sorted({int(aid) for aid in analysis_ids if aid is not None})
    if not uniq:
        return {}
    marks = ",".join("?" for _ in uniq)
    t_ids = tuple(uniq)

    a_rows = {
        int(r["id"]): dict(r)
        for r in conn.execute(
            f"SELECT a.id, a.cik, a.fast_run_id, c.ticker, c.name, a.cutoff, a.price, a.deep_config_version, "
            f"a.mode, COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) AS facts_as_of, "
            f"a.strategy_id, f.strategy_version "
            f"FROM analysis a "
            f"JOIN company c ON c.cik = a.cik "
            f"LEFT JOIN fast_run f ON f.id = a.fast_run_id "
            f"WHERE a.id IN ({marks})",
            t_ids,
        ).fetchall()
    }

    scens_by: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for r in conn.execute(f"SELECT * FROM scenario WHERE analysis_id IN ({marks})", t_ids).fetchall():
        scens_by.setdefault(int(r["analysis_id"]), {})[r["name"]] = dict(r)

    res_by: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for r in conn.execute(
        f"SELECT analysis_id, name, content FROM result WHERE analysis_id IN ({marks}) AND name IN ('numbers', 'basic')",
        t_ids,
    ).fetchall():
        res_by.setdefault(int(r["analysis_id"]), {})[r["name"]] = json.loads(r["content"]) if r["content"] else {}

    rev_by: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(
        f"SELECT * FROM review WHERE analysis_id IN ({marks}) AND cutoff <= ? ORDER BY cutoff DESC, id DESC",
        (*t_ids, cutoff),
    ).fetchall():
        rev_by.setdefault(int(r["analysis_id"]), dict(r))

    rules_by: Dict[int, List[Dict[str, Any]]] = {}
    for r in conn.execute(
        f"SELECT r.analysis_id, r.id, r.kind, r.metric, r.operator, r.threshold, r.description, r.deadline, "
        f"(SELECT rc.status FROM rule_check rc WHERE rc.rule_id = r.id AND rc.cutoff <= ? "
        f" ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS status "
        f"FROM rule r WHERE r.analysis_id IN ({marks}) ORDER BY r.analysis_id, r.kind, r.id",
        (cutoff, *t_ids),
    ).fetchall():
        rules_by.setdefault(int(r["analysis_id"]), []).append(dict(r))

    sigs_by: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for r in conn.execute(
        f"SELECT analysis_id, name, value, color FROM signal WHERE analysis_id IN ({marks})",
        t_ids,
    ).fetchall():
        sigs_by.setdefault(int(r["analysis_id"]), {})[r["name"]] = dict(r)

    fr_ids = sorted({int(a["fast_run_id"]) for a in a_rows.values() if a.get("fast_run_id") is not None})
    sel_by_pair: Dict[tuple, Optional[float]] = {}
    if fr_ids:
        fmarks = ",".join("?" for _ in fr_ids)
        for r in conn.execute(
            f"SELECT fast_run_id, cik, quality FROM deep_selection WHERE fast_run_id IN ({fmarks})",
            tuple(fr_ids),
        ).fetchall():
            sel_by_pair[(int(r["fast_run_id"]), str(r["cik"]))] = (
                float(r["quality"]) if r["quality"] is not None else None
            )

    out: Dict[int, Dict[str, Any]] = {}
    for aid, a in a_rows.items():
        frid = a.get("fast_run_id")
        out[aid] = {
            "analysis": a,
            "scenarios": scens_by.get(aid) or {},
            "numbers": (res_by.get(aid) or {}).get("numbers") or {},
            "basic": (res_by.get(aid) or {}).get("basic"),
            "review": rev_by.get(aid),
            "rules": rules_by.get(aid) or [],
            "signals": sigs_by.get(aid) or {},
            "selection_quality": sel_by_pair.get((int(frid), str(a["cik"]))) if frid is not None else None,
        }
    return out


def load_events(conn: sqlite3.Connection, cik: str, cutoff: str, c: dict) -> list:
    # Upcoming dates extracted by DEEP from SEC filings (`datum` kind='date') + Phase 4 `calendar_event`
    upcoming_events: List[Dict[str, Any]] = []
    seen_ev_keys = set()
    cut_d = date.fromisoformat(cutoff)
    horizon_d = cut_d + timedelta(days=int(c["planning"]["event_pause_sessions"]) * 3 + 7)
    dat_rows = conn.execute(
        "SELECT x.fields, x.quote, d.form, d.filed_at FROM datum x JOIN document d ON d.id = x.document_id "
        "WHERE d.cik = ? AND x.kind = 'date' AND x.verified = 1 AND d.filed_at <= ?",
        (cik, cutoff),
    ).fetchall()
    for dr in dat_rows:
        try:
            fields = json.loads(dr["fields"]) if isinstance(dr["fields"], str) else (dr["fields"] or {})
            ev_dt_s = str(fields.get("date") or "")[:10]
            if len(ev_dt_s) == 10:
                ev_d = date.fromisoformat(ev_dt_s)
                if cut_d <= ev_d <= horizon_d:
                    desc = str(fields.get("event") or fields.get("description") or dr["quote"][:120])
                    key = (ev_dt_s, desc[:40].lower())
                    if key not in seen_ev_keys:
                        seen_ev_keys.add(key)
                        upcoming_events.append({
                            "date": ev_dt_s,
                            "days_away": (ev_d - cut_d).days,
                            "description": desc,
                            "source": f"{dr['form']} {dr['filed_at']}",
                        })
        except (ValueError, TypeError, AttributeError):
            continue
    try:
        cal_rows = conn.execute(
            "SELECT event_date, event_type, title, source FROM calendar_event "
            "WHERE cik = ? AND event_type = 'earnings' AND event_date >= ? AND event_date <= ? "
            "ORDER BY event_date ASC",
            (cik, cutoff, horizon_d.isoformat()),
        ).fetchall()
        for cr in cal_rows:
            ev_dt_s = str(cr["event_date"])[:10]
            desc = str(cr["title"] or cr["event_type"])
            key = (ev_dt_s, desc[:40].lower())
            if key not in seen_ev_keys:
                seen_ev_keys.add(key)
                ev_d = date.fromisoformat(ev_dt_s)
                upcoming_events.append({
                    "date": ev_dt_s,
                    "days_away": (ev_d - cut_d).days,
                    "description": desc,
                    "source": f"calendario ({cr['source']})",
                })
    except sqlite3.OperationalError:
        pass
    upcoming_events.sort(key=lambda x: x["date"])
    return upcoming_events


def load_deep_context(conn: sqlite3.Connection, analysis_id: int, cutoff: str,
                      cfg: Optional[Dict[str, Any]] = None,
                      *,
                      splits: Optional[List[Any]] = None,
                      include_events: bool = True,
                      include_triggers: bool = True,
                      needs_llm_override: Optional[bool] = None,
                      _bundle: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Extracts valuation ranges, invalidation rules, upcoming dates and latest `deep check` review from SQLite."""
    c = cfg or load()
    vb = c["valuation_bridge"]

    if _bundle is not None:
        a = _bundle["analysis"]
        scens = _bundle["scenarios"]
        numbers = _bundle["numbers"]
    else:
        a = conn.execute(
            "SELECT a.id, a.cik, c.ticker, c.name, a.cutoff, a.price, a.deep_config_version, "
            "a.mode, COALESCE(NULLIF(a.facts_as_of, ''), a.cutoff) AS facts_as_of, "
            "a.strategy_id, f.strategy_version "
            "FROM analysis a "
            "JOIN company c ON c.cik = a.cik "
            "LEFT JOIN fast_run f ON f.id = a.fast_run_id "
            "WHERE a.id = ?",
            (analysis_id,),
        ).fetchone()
        if a is None:
            raise ValueError(f"Análisis DEEP {analysis_id} no encontrado")

        scens = {
            r["name"]: dict(r)
            for r in conn.execute("SELECT * FROM scenario WHERE analysis_id = ?", (analysis_id,)).fetchall()
        }
        res_row = conn.execute(
            "SELECT content FROM result WHERE analysis_id = ? AND name = 'numbers'",
            (analysis_id,),
        ).fetchone()
        numbers = json.loads(res_row["content"]) if res_row and res_row["content"] else {}
    if a["cutoff"] > cutoff:
        raise ValueError(f"DEEP {analysis_id} posterior al corte {cutoff}")
    if numbers.get("valuation_status") == "diagnostic":
        from src import i18n
        raise ValueError(i18n.choose(f"DEEP {analysis_id}: no valorable por este método (rangos solo diagnósticos)",
                                     f"DEEP {analysis_id}: not valuable by this method (diagnostic ranges only)"))
    comp = numbers.get("comparison") or {}
    weighted_val = comp.get("weighted_value")
    weighted_ret = numbers.get("weighted_return")

    bear = scens.get("bear") or {}
    base = scens.get("base") or {}
    bull = scens.get("bull") or {}

    base_low = base.get("value_low")
    base_mid = base.get("value_mid")
    base_high = base.get("value_high")
    bear_mid = bear.get("value_mid")

    # Option A (approved 2026-11-28):
    # maximum_acceptable_price = min(base.value_low, weighted_value)
    # attractive_price_range   = [bear.value_mid, min(max_price, weighted_value * 0.80)]
    from src.deep.valuation import maximum_acceptable_price

    max_price = maximum_acceptable_price(base_low, weighted_val)
    if max_price is None:
        raise ValueError(f"El análisis DEEP de {a['ticker']} no tiene escenarios de valoración válidos")

    mult = float(vb["attractive_high_weighted_multiplier"])
    att_hi_raw = (weighted_val * mult) if (weighted_val is not None and weighted_val > 0) else max_price
    att_hi = round(min(max_price, att_hi_raw), 2)
    att_lo = round(bear_mid, 2) if (bear_mid is not None and bear_mid > 0) else round(att_hi * vb["attractive_low_fallback_multiplier"], 2)
    if att_lo > att_hi:
        att_lo = att_hi

    fair_lo = round(base_low, 2) if base_low is not None else max_price
    fair_hi = round(base_high, 2) if base_high is not None else round(base_mid or max_price, 2)

    # Adjust DEEP per-share figures for any corporate splits occurring after DEEP cutoff
    from src.portfolio.market import split_factor_between
    from src.portfolio.store import splits_for_cik

    sp_list = splits if splits is not None else splits_for_cik(conn, a["cik"])
    post_split = split_factor_between(sp_list, str(a["cutoff"]), cutoff)

    def _adj(v: Optional[float]) -> Optional[float]:
        return round(float(v) / post_split, 2) if v is not None else None

    if post_split != 1.0:
        bear_mid = _adj(bear_mid)
        base_low = _adj(base_low)
        base_mid = _adj(base_mid)
        base_high = _adj(base_high)
        weighted_val = _adj(weighted_val)
        max_price = _adj(max_price)
        att_lo = _adj(att_lo)
        att_hi = _adj(att_hi)
        fair_lo = _adj(fair_lo)
        fair_hi = _adj(fair_hi)

    # Latest `deep check` review up to cutoff
    if _bundle is not None:
        rev_row = _bundle["review"]
    else:
        rev_row = conn.execute(
            "SELECT * FROM review WHERE analysis_id = ? AND cutoff <= ? ORDER BY cutoff DESC, id DESC LIMIT 1",
            (analysis_id, cutoff),
        ).fetchone()

    # Active unresolved triggers recommending "Revisar DEEP" (Phase 4 monitoring_event)
    pending_triggers: List[str] = []
    position_sid = personal_limit = None
    if include_triggers:
        from src.monitoring.triggers import pair_event_params, pair_event_sql

        tr_rows = conn.execute(
            f"SELECT title FROM monitoring_event WHERE cik = ? AND {pair_event_sql()} "
            "AND event_date <= ? AND recommends_deep = 1 AND status IN ('unread', 'read') "
            "ORDER BY event_date DESC, id DESC",
            (a["cik"], *pair_event_params(a["strategy_id"]), cutoff),
        ).fetchall()
        pending_triggers = [str(r["title"] or "DEEP") for r in tr_rows]
        from src.state import freshness_config
        from src import i18n

        position = conn.execute(
            "SELECT strategy_id FROM portfolio_position WHERE cik=? AND opened_at<=? "
            "AND (closed_at IS NULL OR closed_at>?) LIMIT 1", (a["cik"], cutoff, cutoff)
        ).fetchone()
        position_sid = position["strategy_id"] if position else None
        watch = conn.execute(
            "SELECT target_price FROM watchlist_item WHERE cik=? AND strategy_id=? AND status='active'",
            (a["cik"], a["strategy_id"]),
        ).fetchone()
        if watch and not position:
            personal_limit = watch["target_price"]
        scope = "portfolio" if position_sid == a["strategy_id"] else ("watchlist" if watch else "candidate")
        if (date.fromisoformat(cutoff) - date.fromisoformat(a["cutoff"])).days > freshness_config()[scope + "_max_days"]:
            pending_triggers.append(i18n.choose("DEEP caducado", "DEEP expired"))

    # Invalidation rules and confirmation milestones + latest status
    if _bundle is not None:
        rule_rows = _bundle["rules"]
    else:
        rule_rows = conn.execute(
            "SELECT r.id, r.kind, r.metric, r.operator, r.threshold, r.description, r.deadline, "
            "(SELECT rc.status FROM rule_check rc WHERE rc.rule_id = r.id AND rc.cutoff <= ? "
            " ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS status "
            "FROM rule r WHERE r.analysis_id = ? ORDER BY r.kind, r.id",
            (cutoff, analysis_id),
        ).fetchall()
    invalidation_rules = [dict(r) for r in rule_rows if r["kind"] == "invalidation"]
    milestones = [dict(r) for r in rule_rows if r["kind"] == "confirm"]

    triggered_inv = sum(1 for r in invalidation_rules if r.get("status") == "TRIGGERED")
    met_milestones = sum(1 for r in milestones if r.get("status") == "MET")

    from src.contracts import normalize_alert_cause, normalize_thesis_state

    if rev_row is not None:
        thesis_state = normalize_thesis_state(rev_row["thesis_state"], default="intact")
        alert_level = int(rev_row["alert_level"] or 0)
        alert_label = rev_row["alert_label"] or "Tesis intacta"
        alert_cause = normalize_alert_cause(rev_row["alert_cause"], default=str(rev_row["alert_cause"] or "")) or ""
        review_cutoff = rev_row["cutoff"]
        path_closest = rev_row["path_closest"]
    else:
        thesis_state = "weakened" if triggered_inv > 0 else "intact"
        alert_level = 2 if triggered_inv > 0 else 0
        alert_label = "Regla de invalidación activada" if triggered_inv > 0 else "Tesis intacta (sin revisión posterior)"
        alert_cause = "invalidation_rule" if triggered_inv > 0 else "initial_deep"
        review_cutoff = a["cutoff"]
        path_closest = None

    upcoming_events = load_events(conn, a["cik"], cutoff, c) if include_events else []

    # One permission rule for every path: a sheet with a damaged state, missing material evidence in LLM
    # mode, unresolved citations or cash that cannot be reconciled never backs a new entry or an add-on.
    from src.deep import permission as deep_permission

    perm = deep_permission.evaluate(conn, int(a["id"]))
    if perm["blocks_entry"]:
        pending_triggers.append(deep_permission.label(perm["status"]))

    if needs_llm_override is not None:
        needs_llm_rev = bool(needs_llm_override)
    else:
        from src.deep.current import pending_llm_triggers
        needs_llm_rev = bool(pending_llm_triggers(conn, a["cik"], a["strategy_id"] or ""))

    return {
        "as_of": cutoff,
        "position_strategy": position_sid,
        "personal_limit": personal_limit,
        "analysis_id": int(a["id"]),
        "analysis_mode": a["mode"] or "llm",
        "facts_as_of": a["facts_as_of"],
        "cik": a["cik"],
        "ticker": a["ticker"],
        "company_name": a["name"],
        "strategy_id": a["strategy_id"],
        "strategy_version": a["strategy_version"],
        "deep_cutoff": a["cutoff"],
        "deep_price_at_analysis": _adj(a["price"]) if a["price"] is not None else None,
        "numbers": numbers,
        "valuation": {
            "bear_mid": round(bear_mid, 2) if bear_mid is not None else None,
            "base_low": round(base_low, 2) if base_low is not None else None,
            "base_mid": round(base_mid, 2) if base_mid is not None else None,
            "base_high": round(base_high, 2) if base_high is not None else None,
            "bull_mid": _adj(bull["value_mid"]) if bull.get("value_mid") is not None else None,
            "weighted_value": round(weighted_val, 2) if weighted_val is not None else None,
            "weighted_return": round(weighted_ret, 4) if weighted_ret is not None else None,
            "current_fair_value_range": {"low": fair_lo, "high": fair_hi},
            "attractive_price_range": {"low": att_lo, "high": att_hi},
            "maximum_acceptable_price": max_price,
        },
        "review": {
            "thesis_state": thesis_state,
            "alert_level": alert_level,
            "alert_label": alert_label,
            "alert_cause": alert_cause,
            "review_cutoff": review_cutoff,
            "path_closest": path_closest,
            "triggered_invalidations": triggered_inv,
            "milestones_total": len(milestones),
            "milestones_met": met_milestones,
            "pending_deep_review": bool(pending_triggers),
            "pending_review_triggers": pending_triggers,
            "needs_llm_review": needs_llm_rev,
            "permission": perm,
        },
        "invalidation_conditions": invalidation_rules,
        "upcoming_events": upcoming_events,
    }


def load_macro_contract(cutoff: str, online: bool = False, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Loads `technical_contract` from SQLite `macro_snapshot` (or evaluates from cached/online macro series)."""
    own_conn = False
    if conn is None:
        from src.db import connect, db_path
        if db_path().is_file():
            conn = connect()
            own_conn = True
    try:
        if conn is not None:
            row = conn.execute(
                "SELECT cutoff, payload_json, technical_contract_json FROM macro_snapshot "
                "WHERE cutoff <= ? AND complete = 1 ORDER BY cutoff DESC LIMIT 1",
                (cutoff,),
            ).fetchone()
            if row is not None:
                tc = json.loads(row["technical_contract_json"] or "{}")
                snap = json.loads(row["payload_json"] or "{}")
                from src.state import freshness_config
                age = (date.fromisoformat(cutoff) - date.fromisoformat(row["cutoff"])).days
                if tc and age <= freshness_config()["macro_max_days"]:
                    return {
                        **tc,
                        "source": f"sqlite:macro_snapshot:{row['cutoff']}",
                        "deep_context_line": snap.get("deep_context_line", ""),
                    }
    except Exception:
        pass
    finally:
        if own_conn and conn is not None:
            conn.close()

    # Fallback: evaluate deterministically from cached/online macro series. Without proof that the decisive
    # series are current the reading cannot switch tranches automatically.
    series = load_all_series(cutoff, online=online)
    snap = macro_engine.evaluate(series, cutoff, internal={})
    contract = {
        **snap["technical_contract"],
        "source": "evaluated_on_the_fly",
        "deep_context_line": snap.get("deep_context_line", ""),
    }
    if not snap.get("complete", True):
        return {"source": contract["source"], "stressed_tranches": False, "incomplete": True,
                "alert_level": None, "incomplete_series": snap.get("incomplete_series") or []}
    return contract
