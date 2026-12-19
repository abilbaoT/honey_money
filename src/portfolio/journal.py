"""Automatic Investment Journal: frozen purchase snapshots, structured exit reasons,
dated personal notes, unified company timeline, milestone traffic lights and deterministic
post-sale evaluation (6m / 12m / today vs S&P 500).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src import i18n
from src.contracts import normalize_thesis_state
from src.deep import report as deep_report
from src.deep import tracking as deep_tracking
from src.deep import valuation as deep_val
from src.deep.config import default_profile, load as load_deep_cfg, strategy_profile
from src.labels import strategy_label
from src.portfolio.config import load as load_portfolio_cfg
from src.portfolio.market import resolve_us_company, split_factor_between
from src.portfolio.store import splits_for_cik
from src.screening.config.settings import settings
from src.technical import bridge as tech_bridge


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Config helpers (single source of truth in config/portfolio.json)
# ---------------------------------------------------------------------------

_EXIT_REASON_EN: Dict[str, str] = {
    "tesis_debilitada_rota": "Weakened / broken thesis",
    "precio_sobre_valor": "Price above estimated value",
    "mejor_alternativa": "Better alternative",
    "rebalanceo_peso": "Position weight rebalancing",
    "error_analisis": "Analysis error",
    "liquidez": "Liquidity need",
    "thesis_broken": "Thesis broken",
    "valuation_exceeded": "Valuation ceiling exceeded",
    "better_opportunity": "Better opportunity",
    "risk_rebalance": "Risk rebalancing",
    "liquidity_need": "Cash / liquidity need",
    "analysis_error": "Analysis error",
    "other": "Other",
}

_NOTE_TAG_EN: Dict[str, str] = {
    "reflexion": "Reflection",
    "resultados": "Earnings",
    "riesgo": "Risk",
    "entrada_salida": "Entry / exit",
    "decision": "Decision",
    "tesis": "Thesis",
    "valoracion": "Valuation",
    "seguimiento": "Follow-up",
}


def exit_reasons(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    c = cfg or load_portfolio_cfg()
    raw = list((c.get("journal") or {}).get("exit_reasons") or [])
    if i18n.active_lang() == "en":
        return [
            {**r, "label": r.get("label_en") or _EXIT_REASON_EN.get(r["id"], r["label"])}
            for r in raw
        ]
    return raw


def exit_reason_map(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    return {r["id"]: r["label"] for r in exit_reasons(cfg)}


def exit_reason_label(reason_id: Optional[str], cfg: Optional[Dict[str, Any]] = None) -> str:
    if not reason_id or not str(reason_id).strip():
        return i18n.choose("Sin especificar", "Unspecified")
    key = str(reason_id).strip()
    return exit_reason_map(cfg).get(key, key)


def validate_exit_reason(reason_id: Optional[str], cfg: Optional[Dict[str, Any]] = None) -> str:
    key = str(reason_id or "").strip()
    valid = exit_reason_map(cfg)
    if not key or key not in valid:
        opts = ", ".join(valid.values())
        raise ValueError(i18n.choose(
            f"Debes indicar un motivo de salida válido ({opts}).",
            f"You must select a valid exit reason ({opts}).",
        ))
    return key


def note_tags(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    c = cfg or load_portfolio_cfg()
    raw = list((c.get("journal") or {}).get("note_tags") or [])
    if i18n.active_lang() == "en":
        return [
            {**t, "label": t.get("label_en") or _NOTE_TAG_EN.get(t["id"], t["label"])}
            for t in raw
        ]
    return raw


def note_tag_label(tag_id: Optional[str], cfg: Optional[Dict[str, Any]] = None) -> str:
    if not tag_id:
        return i18n.choose("Reflexión", "Reflection")
    m = {t["id"]: t["label"] for t in note_tags(cfg)}
    return m.get(tag_id, tag_id)


def _latest_macro_context_line(conn: Optional[sqlite3.Connection] = None) -> str:
    own_conn = False
    if conn is None:
        from src.db import connect, db_path
        if not db_path().is_file():
            return ""
        conn = connect()
        own_conn = True
    try:
        row = conn.execute("SELECT payload_json FROM macro_snapshot WHERE complete = 1 ORDER BY cutoff DESC LIMIT 1").fetchone()
        if not row or not row["payload_json"]:
            return ""
        snap = json.loads(row["payload_json"])
        return str(snap.get("deep_context_line") or "")
    except Exception:
        return ""
    finally:
        if own_conn:
            conn.close()


# ---------------------------------------------------------------------------
# 1. Freeze active DEEP thesis snapshot automatically on BUY
# ---------------------------------------------------------------------------

def freeze_buy_snapshot(
    conn: sqlite3.Connection,
    trade: Dict[str, Any],
    position: Dict[str, Any],
) -> Dict[str, Any]:
    """Freezes an immutable snapshot of the active DEEP analysis for `(cik, strategy_id)` at the
    moment a BUY trade is recorded. Works cleanly even for positions without DEEP (`has_deep=0`)."""
    cik = str(position["cik"])
    ticker = str(position["ticker"]).upper()
    strategy_id = str(position.get("strategy_id") or "EXTERNAL")
    tdate = str(trade["trade_date"])[:10]
    entry_px = float(trade["price_usd"])
    fx = float(trade["fx_eurusd"])
    now = _now()
    macro_line = _latest_macro_context_line(conn)

    snap_row: Dict[str, Any] = {
        "trade_id": int(trade["id"]),
        "position_id": int(position["id"]),
        "cik": cik,
        "ticker": ticker,
        "strategy_id": strategy_id,
        "trade_date": tdate,
        "entry_price_usd": round(entry_px, 4),
        "fx_eurusd": round(fx, 6),
        "has_deep": 0,
        "analysis_id": None,
        "deep_cutoff": None,
        "deep_config_version": None,
        "strategy_version": None,
        "thesis_headline": "",
        "weighted_value_usd": None,
        "bear_mid_usd": None,
        "base_low_usd": None,
        "base_mid_usd": None,
        "base_high_usd": None,
        "bull_mid_usd": None,
        "max_acceptable_price_usd": None,
        "expected_return_at_entry": None,
        "margin_of_safety_at_entry": None,
        "discount_rate": None,
        "risk_level": "",
        "strengths_summary": "",
        "thesis_state_at_entry": "",
        "alert_level_at_entry": None,
        "alert_label_at_entry": "",
        "milestones_json": "[]",
        "macro_context_line": macro_line,
        "created_at": now,
    }

    if strategy_id and strategy_id not in ("UNASSIGNED", "EXTERNAL"):
        from src.deep.current import current_analysis
        arow = current_analysis(conn, cik, strategy_id, cutoff=tdate) or current_analysis(conn, cik, strategy_id)
        if arow is not None:
            aid = int(arow["id"])
            eval_cutoff = max(tdate, str(arow["cutoff"]))
            ctx = tech_bridge.load_deep_context(conn, aid, eval_cutoff)
            val = ctx["valuation"]
            rev = ctx["review"]

            prof = strategy_profile(strategy_id) if strategy_id else default_profile()
            d_loaded = deep_report._load(conn, aid, profile=prof)
            text_map = {k: (nr["text"] or "") for k, nr in (d_loaded.get("narrative") or {}).items()}
            headline = deep_report._headline_of(d_loaded, text_map)
            strengths = d_loaded.get("strengths") or []
            s_met = sum(1 for x in strengths if x.get("met"))
            strengths_summary = f"{s_met}/{len(strengths)}" if strengths else ""

            num_row = conn.execute(
                "SELECT content FROM result WHERE analysis_id=? AND name='numbers'",
                (aid,),
            ).fetchone()
            num = json.loads(num_row["content"]) if num_row and num_row["content"] else {}
            nd_row = conn.execute(
                "SELECT value FROM signal WHERE analysis_id=? AND name='net_debt'",
                (aid,),
            ).fetchone()
            net_debt = nd_row["value"] if nd_row else None

            vcfg = load_deep_cfg()["valuation"]
            pol_d = num.get("policy") or {}
            disc = float(pol_d.get("discount_rate") or prof["scenarios"]["discount_rate"])   # rate of the strategy
            pol = deep_val.Policy(
                disc,
                float(pol_d.get("terminal_growth", vcfg["terminal_growth"])),
                int(vcfg["explicit_years"]),
                int(vcfg["fade_years"]),
            )

            # Split factor between DEEP cutoff and trade date (if any split happened in between)
            post_split = split_factor_between(splits_for_cik(conn, cik), str(arow["cutoff"]), tdate)

            px_for_recalc = entry_px * post_split
            exp_ret = deep_tracking.recalculate_return(
                num.get("base") or {},
                net_debt,
                num.get("scenarios") or {},
                pol,
                px_for_recalc,
            )
            if exp_ret is None:
                exp_ret = num.get("weighted_return")

            w_val = val.get("weighted_value")
            mos = round((w_val - entry_px) / w_val, 4) if (w_val is not None and w_val > 0) else None

            # Freeze every active confirmation milestone and invalidation rule + status at entry
            r_rows = conn.execute(
                "SELECT r.id, r.kind, r.source, r.metric, r.operator, r.threshold, r.periods, "
                "r.deadline, r.description, "
                "(SELECT rc.status FROM rule_check rc WHERE rc.rule_id=r.id AND rc.cutoff <= ? "
                " ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS status "
                "FROM rule r WHERE r.analysis_id=? AND r.kind IN ('confirm', 'invalidation') "
                "ORDER BY r.kind, r.deadline, r.id",
                (eval_cutoff, aid),
            ).fetchall()
            frozen_rules = [
                {
                    "id": int(rr["id"]),
                    "kind": rr["kind"],
                    "source": rr["source"] or "",
                    "metric": rr["metric"] or "",
                    "operator": rr["operator"] or "",
                    "threshold": rr["threshold"],
                    "periods": rr["periods"],
                    "deadline": rr["deadline"],
                    "description": rr["description"] or "",
                    "status_at_entry": rr["status"] or ("PENDING" if rr["kind"] == "confirm" else "OK"),
                }
                for rr in r_rows
            ]

            snap_row.update({
                "has_deep": 1,
                "analysis_id": aid,
                "deep_cutoff": str(arow["cutoff"]),
                "deep_config_version": str(arow["deep_config_version"] or ""),
                "strategy_version": str(arow["strategy_version"] or ""),
                "thesis_headline": headline,
                "weighted_value_usd": w_val,
                "bear_mid_usd": val.get("bear_mid"),
                "base_low_usd": val.get("base_low"),
                "base_mid_usd": val.get("base_mid"),
                "base_high_usd": val.get("base_high"),
                "bull_mid_usd": val.get("bull_mid"),
                "max_acceptable_price_usd": val.get("maximum_acceptable_price"),
                "expected_return_at_entry": round(float(exp_ret), 6) if exp_ret is not None else None,
                "margin_of_safety_at_entry": mos,
                "discount_rate": disc,
                "risk_level": str(d_loaded.get("risk_level") or ""),
                "strengths_summary": strengths_summary,
                "thesis_state_at_entry": normalize_thesis_state(rev.get("thesis_state"), default="intact") or "intact",
                "alert_level_at_entry": int(rev.get("alert_level") or 0),
                "alert_label_at_entry": str(rev.get("alert_label") or ""),
                "milestones_json": json.dumps(frozen_rules, ensure_ascii=False),
            })

    cols = ", ".join(snap_row.keys())
    marks = ", ".join("?" for _ in snap_row)
    conn.execute(f"INSERT OR REPLACE INTO journal_trade_snapshot ({cols}) VALUES ({marks})", tuple(snap_row.values()))
    row = conn.execute("SELECT * FROM journal_trade_snapshot WHERE trade_id=?", (int(trade["id"]),)).fetchone()
    return _hydrate_snapshot(dict(row))


def _hydrate_snapshot(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    try:
        out["milestones"] = json.loads(out.get("milestones_json") or "[]")
    except Exception:
        out["milestones"] = []
    return out


# ---------------------------------------------------------------------------
# 2. Dated personal notes (never physically deleted)
# ---------------------------------------------------------------------------

def add_note(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    content: str,
    note_date: Optional[str] = None,
    tag: str = "reflexion",
    strategy_id: str = "",
    position_id: Optional[int] = None,
) -> Dict[str, Any]:
    body = str(content or "").strip()
    if not body:
        raise ValueError("La nota no puede estar vacía.")
    ndate = str(note_date or date.today().isoformat()).strip()[:10]
    date.fromisoformat(ndate)
    comp = resolve_us_company(conn, ticker_or_cik)
    valid_tags = {t["id"] for t in note_tags()}
    clean_tag = tag if tag in valid_tags else "reflexion"
    cur = conn.execute(
        "INSERT INTO journal_note (cik, ticker, strategy_id, position_id, note_date, tag, content, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (comp["cik"], comp["ticker"], str(strategy_id or ""), position_id, ndate, clean_tag, body, _now()),
    )
    conn.commit()
    row = dict(conn.execute("SELECT * FROM journal_note WHERE id=?", (cur.lastrowid,)).fetchone())
    row["tag_label"] = note_tag_label(row["tag"])
    return row


def archive_note(conn: sqlite3.Connection, note_id: int) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM journal_note WHERE id=?", (note_id,)).fetchone()
    if not row:
        raise ValueError(f"Nota {note_id} no encontrada.")
    conn.execute("UPDATE journal_note SET archived_at=? WHERE id=?", (_now(), note_id))
    conn.commit()
    return dict(conn.execute("SELECT * FROM journal_note WHERE id=?", (note_id,)).fetchone())


def list_notes(
    conn: sqlite3.Connection,
    cik: Optional[str] = None,
    strategy_id: Optional[str] = None,
    include_archived: bool = False,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if cik:
        clauses.append("cik=?")
        params.append(cik)
    if strategy_id:
        clauses.append("(strategy_id=? OR strategy_id='')")
        params.append(strategy_id)
    if not include_archived:
        clauses.append("archived_at IS NULL")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM journal_note {where} ORDER BY note_date DESC, id DESC",
        params,
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tag_label"] = note_tag_label(d["tag"])
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 3. Milestones traffic light & unified company timeline (Day 1 -> today)
# ---------------------------------------------------------------------------

def load_company_milestones(conn: sqlite3.Connection, analysis_id: Optional[int]) -> Dict[str, Any]:
    """Returns confirmation milestones & invalidation rules with their latest traffic-light status."""
    empty = {
        "confirm": [],
        "invalidation": [],
        "counts": {"met": 0, "pending": 0, "missed": 0, "inv_ok": 0, "inv_triggered": 0},
    }
    if not analysis_id:
        return empty

    rows = conn.execute(
        "SELECT r.id, r.kind, r.source, r.metric, r.operator, r.threshold, r.periods, "
        "r.deadline, r.description, r.rationale, "
        "(SELECT rc.status FROM rule_check rc WHERE rc.rule_id=r.id ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS status, "
        "(SELECT rc.cutoff FROM rule_check rc WHERE rc.rule_id=r.id ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS checked_cutoff, "
        "(SELECT rc.last_values FROM rule_check rc WHERE rc.rule_id=r.id ORDER BY rc.cutoff DESC, rc.checked_at DESC LIMIT 1) AS last_values "
        "FROM rule r WHERE r.analysis_id=? AND r.kind IN ('confirm', 'invalidation') "
        "ORDER BY r.kind, r.deadline, r.id",
        (analysis_id,),
    ).fetchall()

    confirm: List[Dict[str, Any]] = []
    invalidation: List[Dict[str, Any]] = []
    counts = {"met": 0, "pending": 0, "missed": 0, "inv_ok": 0, "inv_triggered": 0}

    for r in rows:
        d = dict(r)
        st = (d.get("status") or "").upper()
        if d["kind"] == "confirm":
            if st == "MET":
                d["color"], d["status_es"] = "green", i18n.choose("Cumplido", "Met")
                counts["met"] += 1
            elif st in ("MISSED", "FAILED"):
                d["color"], d["status_es"] = "red", i18n.choose("Vencido", "Missed")
                counts["missed"] += 1
            else:
                d["color"], d["status_es"] = "amber", i18n.choose("Pendiente", "Pending")
                counts["pending"] += 1
            confirm.append(d)
        else:
            if st == "TRIGGERED":
                d["color"], d["status_es"] = "red", i18n.choose("Activada", "Triggered")
                counts["inv_triggered"] += 1
            else:
                d["color"], d["status_es"] = "green", i18n.choose("Sin activar", "Not triggered")
                counts["inv_ok"] += 1
            invalidation.append(d)

    return {"confirm": confirm, "invalidation": invalidation, "counts": counts}


def build_company_timeline(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Unified chronological timeline from day 1: DEEP analyses & reconciliations, trades with
    frozen buy snapshots and structured exit reasons, `deep check` reviews, material monitoring
    events and personal dated notes."""
    c = cfg or load_portfolio_cfg()
    events: List[Dict[str, Any]] = []

    # 1. DEEP finished analyses (+ differential reconciliation if available)
    a_rows = conn.execute(
        "SELECT a.id, a.cutoff, a.price, a.mode, a.created_at, "
        "a.strategy_id, "
        "ar.prev_analysis_id, ar.diff_json, r.content AS numbers_json "
        "FROM analysis a "
        "LEFT JOIN analysis_reconciliation ar ON ar.new_analysis_id=a.id "
        "LEFT JOIN result r ON r.analysis_id=a.id AND r.name='numbers' "
        "WHERE a.cik=? AND a.stage='done' ORDER BY a.cutoff DESC, a.id DESC",
        (cik,),
    ).fetchall()
    for ar in a_rows:
        sid = ar["strategy_id"] or ""
        if strategy_id and sid and sid != strategy_id:
            continue
        num = json.loads(ar["numbers_json"]) if ar["numbers_json"] else {}
        w_ret = num.get("weighted_return")
        w_val = (num.get("comparison") or {}).get("weighted_value")
        is_review = ar["prev_analysis_id"] is not None
        mat_changes = []
        if ar["diff_json"]:
            try:
                mat_changes = (json.loads(ar["diff_json"]) or {}).get("material_changes") or []
            except Exception:
                pass
        detail_bits = []
        if ar["price"] is not None:
            detail_bits.append(i18n.choose(f"Precio corte {ar['price']:.2f} $", f"Cutoff price ${ar['price']:.2f}"))
        if w_val is not None:
            detail_bits.append(i18n.choose(f"Valor pond. {w_val:.2f} $", f"Weighted value ${w_val:.2f}"))
        if w_ret is not None:
            detail_bits.append(i18n.choose(f"Rent. esperada {w_ret*100:.1f} %", f"Expected return {w_ret*100:.1f}%"))
        if mat_changes:
            detail_bits.append(i18n.choose("Cambios: ", "Changes: ") + " · ".join(mat_changes[:3]))
        events.append({
            "date": str(ar["cutoff"])[:10],
            "sort_ts": str(ar["created_at"] or ar["cutoff"]),
            "kind": "deep_review" if is_review else "deep_analysis",
            "badge": i18n.choose("Revisión DEEP", "DEEP Review") if is_review else i18n.choose("Análisis DEEP", "DEEP Analysis"),
            "color": "blue" if not is_review else "amber",
            "strategy_id": sid,
            "strategy_label": strategy_label(sid, conn=conn) if sid else "",
            "title": (
                i18n.choose(
                    f"Revisión diferencial DEEP #{ar['id']} (vs #{ar['prev_analysis_id']})",
                    f"Differential DEEP review #{ar['id']} (vs #{ar['prev_analysis_id']})",
                )
                if is_review else i18n.choose(f"Análisis DEEP #{ar['id']}", f"DEEP analysis #{ar['id']}")
            ),
            "detail": " · ".join(detail_bits),
            "url": f"/deep/{ar['id']}/diff" if is_review else f"/deep/{ar['id']}",
            "snapshot": None,
        })

    # 2. Portfolio trades (BUY with frozen snapshot, SELL with exit_reason)
    tr_rows = conn.execute(
        "SELECT t.*, p.strategy_id AS pos_strategy_id "
        "FROM portfolio_trade t JOIN portfolio_position p ON p.id=t.position_id "
        "WHERE t.cik=? AND t.voided_at IS NULL ORDER BY t.trade_date DESC, t.id DESC",
        (cik,),
    ).fetchall()
    snaps_by_trade: Dict[int, Dict[str, Any]] = {}
    for sr in conn.execute("SELECT * FROM journal_trade_snapshot WHERE cik=?", (cik,)).fetchall():
        snaps_by_trade[int(sr["trade_id"])] = _hydrate_snapshot(dict(sr))

    for tr in tr_rows:
        sid = tr["pos_strategy_id"] or ""
        if strategy_id and sid and sid != strategy_id:
            continue
        is_buy = tr["trade_type"] == "BUY"
        snap = snaps_by_trade.get(int(tr["id"])) if is_buy else None
        amt_usd = float(tr["shares"]) * float(tr["price_usd"])
        reason_lbl = exit_reason_label(tr["exit_reason"], c) if (not is_buy and tr["exit_reason"]) else ""
        detail_bits = [i18n.choose(
            f"{float(tr['shares']):g} acc. a {float(tr['price_usd']):.2f} $ ({amt_usd:,.2f} $, EUR/USD {float(tr['fx_eurusd']):.4f})",
            f"{float(tr['shares']):g} sh. @ ${float(tr['price_usd']):.2f} (${amt_usd:,.2f}, EUR/USD {float(tr['fx_eurusd']):.4f})",
        )]
        if reason_lbl:
            detail_bits.append(i18n.choose(f"Motivo: {reason_lbl}", f"Reason: {reason_lbl}"))
        if tr["notes"]:
            detail_bits.append(i18n.choose(f"Nota: {tr['notes']}", f"Note: {tr['notes']}"))
        events.append({
            "date": str(tr["trade_date"])[:10],
            "sort_ts": str(tr["created_at"] or tr["trade_date"]),
            "kind": "trade_buy" if is_buy else "trade_sell",
            "badge": i18n.choose("Compra", "Buy") if is_buy else i18n.choose("Venta", "Sell"),
            "color": "green" if is_buy else "amber",
            "strategy_id": sid,
            "strategy_label": strategy_label(sid, conn=conn) if sid else "",
            "title": (
                i18n.choose(
                    f"Entrada / ampliación ({float(tr['shares']):g} acc. @ {float(tr['price_usd']):.2f} $)",
                    f"Entry / add-on ({float(tr['shares']):g} sh. @ ${float(tr['price_usd']):.2f})",
                )
                if is_buy
                else i18n.choose(
                    f"Salida ({float(tr['shares']):g} acc. @ {float(tr['price_usd']):.2f} $)",
                    f"Exit ({float(tr['shares']):g} sh. @ ${float(tr['price_usd']):.2f})",
                ) + (f" · {reason_lbl}" if reason_lbl else "")
            ),
            "detail": " · ".join(detail_bits),
            "exit_reason": tr["exit_reason"] or "",
            "exit_reason_label": reason_lbl,
            "snapshot": snap,
            "trade_id": int(tr["id"]),
        })

    # 3. `deep check` reviews (thesis state & alert 0-4)
    rv_rows = conn.execute(
        "SELECT rv.*, COALESCE(f.strategy_id, '') AS strategy_id "
        "FROM review rv JOIN analysis a ON a.id=rv.analysis_id LEFT JOIN fast_run f ON f.id=a.fast_run_id "
        "WHERE rv.cik=? ORDER BY rv.cutoff DESC, rv.id DESC",
        (cik,),
    ).fetchall()
    for rv in rv_rows:
        sid = rv["strategy_id"] or ""
        if strategy_id and sid and sid != strategy_id:
            continue
        lvl = int(rv["alert_level"] or 0)
        col = "red" if lvl >= 3 else "amber" if lvl >= 1 else "green"
        ret_txt = (
            i18n.choose(f" · Rent. implícita {rv['implied_return']*100:.1f} %", f" · Implied return {rv['implied_return']*100:.1f}%")
            if rv["implied_return"] is not None else ""
        )
        from src.labels import thesis_state_word
        events.append({
            "date": str(rv["cutoff"])[:10],
            "sort_ts": str(rv["reviewed_at"] or rv["cutoff"]),
            "kind": "deep_check",
            "badge": i18n.choose(f"Seguimiento N{lvl}", f"Check L{lvl}"),
            "color": col,
            "strategy_id": sid,
            "strategy_label": strategy_label(sid, conn=conn) if sid else "",
            "title": i18n.choose(
                f"Tesis {thesis_state_word(rv['thesis_state'])} — Nivel {lvl} ({rv['alert_label']})",
                f"Thesis {thesis_state_word(rv['thesis_state'])} — Level {lvl} ({rv['alert_label']})",
            ),
            "detail": (rv["reason"] or "") + ret_txt,
            "extra_text": rv["text"] or "",
            "snapshot": None,
        })

    # 4. Material monitoring events (triggers or positive insider buys)
    try:
        m_rows = conn.execute(
            "SELECT * FROM monitoring_event WHERE cik=? AND (recommends_deep=1 OR severity='positive') "
            "ORDER BY event_date DESC, id DESC LIMIT 40",
            (cik,),
        ).fetchall()
        for mr in m_rows:
            sid = mr["strategy_id"] or ""
            if strategy_id and sid and sid != strategy_id:
                continue
            events.append({
                "date": str(mr["event_date"])[:10],
                "sort_ts": str(mr["detected_at"] or mr["event_date"]),
                "kind": "monitoring_event",
                "badge": i18n.choose("Disparador", "Trigger") if mr["recommends_deep"] else "Insider +",
                "color": "red" if mr["recommends_deep"] else "green",
                "strategy_id": sid,
                "strategy_label": strategy_label(sid, conn=conn) if sid else "",
                "title": mr["title"],
                "detail": mr["detail"] or "",
                "url": mr["url"] or "",
                "status": mr["status"],
                "snapshot": None,
            })
    except sqlite3.OperationalError:
        pass

    # 5. Dated personal notes
    for n in list_notes(conn, cik=cik, strategy_id=strategy_id):
        events.append({
            "date": str(n["note_date"])[:10],
            "sort_ts": str(n["created_at"] or n["note_date"]),
            "kind": "note",
            "badge": i18n.choose("Nota", "Note") + f" · {n['tag_label']}",
            "color": "none",
            "strategy_id": n["strategy_id"] or "",
            "strategy_label": strategy_label(n["strategy_id"], conn=conn) if n["strategy_id"] else "",
            "title": i18n.choose("Nota personal", "Personal note") + f" ({n['tag_label']})",
            "detail": n["content"],
            "note_id": int(n["id"]),
            "snapshot": None,
        })

    events.sort(key=lambda e: (e["date"], e.get("sort_ts") or ""), reverse=True)
    return events


# ---------------------------------------------------------------------------
# 4. Post-sale evaluation (6m / 12m / today vs S&P 500) & deterministic lessons
# ---------------------------------------------------------------------------

def _series_price_on_or_after(df: Optional[pd.DataFrame], target_date: str, col: str = "close") -> Tuple[Optional[float], Optional[str]]:
    """First available market price on or after `target_date` (or None if market hasn't reached it)."""
    if df is None or df.empty or col not in df.columns:
        return None, None
    sub = df[df["date"] >= target_date]
    if sub.empty:
        return None, None
    val = sub[col].iloc[0]
    if pd.isna(val) or float(val) <= 0:
        return None, None
    return float(val), str(sub["date"].iloc[0])


def _series_price_on_or_before(df: Optional[pd.DataFrame], target_date: str, col: str = "close") -> Tuple[Optional[float], Optional[str]]:
    if df is None or df.empty or col not in df.columns:
        return None, None
    sub = df[df["date"] <= target_date]
    if sub.empty:
        return None, None
    val = sub[col].iloc[-1]
    if pd.isna(val) or float(val) <= 0:
        return None, None
    return float(val), str(sub["date"].iloc[-1])


def _post_sale_window(
    stock_df: Optional[pd.DataFrame],
    spy_df: Optional[pd.DataFrame],
    close_date: str,
    exit_price_adj: Optional[float],
    as_of: str,
    horizon_days: Optional[int],
) -> Dict[str, Any]:
    """Computes stock return, SPY total return and excess vs SPY over `[close_date, target]`."""
    c_dt = date.fromisoformat(close_date)
    as_dt = date.fromisoformat(as_of)
    elapsed = (as_dt - c_dt).days

    if horizon_days is not None:
        if elapsed < horizon_days:
            return {
                "ready": False,
                "days_remaining": horizon_days - elapsed,
                "target_date": (c_dt + timedelta(days=horizon_days)).isoformat(),
                "stock_return": None,
                "spy_return": None,
                "excess_vs_spy": None,
            }
        target_iso = (c_dt + timedelta(days=horizon_days)).isoformat()
        px_end, dt_end = _total_return_price(stock_df, target_iso, after=True)
        if px_end is None:
            px_end, dt_end = _total_return_price(stock_df, as_of, after=False)
        spy_end, _ = _series_price_on_or_after(spy_df, target_iso, "adj_close")
        if spy_end is None:
            spy_end, _ = _series_price_on_or_before(spy_df, as_of, "adj_close")
    else:
        target_iso = as_of
        px_end, dt_end = _total_return_price(stock_df, as_of, after=False)
        spy_end, _ = _series_price_on_or_before(spy_df, as_of, "adj_close")

    # Stock and S&P 500 both in total-return terms (dividends after the sale count on both sides)
    close_d, _ = _series_price_on_or_before(stock_df, close_date, "close")
    adj_d, _ = _total_return_price(stock_df, close_date, after=False)
    px_start = exit_price_adj if exit_price_adj is not None else close_d
    if px_start is not None and close_d and adj_d:
        px_start = px_start * adj_d / close_d
    spy_start, _ = _series_price_on_or_before(spy_df, close_date, "adj_close")

    s_ret = round(px_end / px_start - 1.0, 4) if (px_end and px_start and px_start > 0) else None
    m_ret = round(spy_end / spy_start - 1.0, 4) if (spy_end and spy_start and spy_start > 0) else None
    exc = round(s_ret - m_ret, 4) if (s_ret is not None and m_ret is not None) else None

    return {
        "ready": True,
        "target_date": dt_end or target_iso,
        "end_price_usd": round(px_end, 2) if px_end is not None else None,
        "stock_return": s_ret,
        "spy_return": m_ret,
        "excess_vs_spy": exc,
    }


def _classify_exit_outcome(w6: Dict[str, Any], w12: Dict[str, Any], wnow: Dict[str, Any],
                           lessons: Dict[str, float]) -> Dict[str, str]:
    """Pure deterministic label evaluating post-sale evolution (stock + excess vs S&P 500)."""
    ref = w12 if (w12.get("ready") and w12.get("stock_return") is not None) else (
        w6 if (w6.get("ready") and w6.get("stock_return") is not None) else wnow
    )
    is_partial = not (w6.get("ready") or w12.get("ready"))
    s_ret = ref.get("stock_return")
    exc = ref.get("excess_vs_spy")
    if s_ret is None:
        return {"code": "no_data", "label": i18n.choose("Sin datos post-venta todavía", "No post-sale data yet"), "color": "none"}

    suffix = (i18n.choose(" (parcial < 6 m)", " (partial < 6 mo)") if is_partial
              else (i18n.choose(" (12 m)", " (12 mo)") if ref is w12 else i18n.choose(" (6 m)", " (6 mo)")))
    if (exc is not None and exc <= lessons["timely_excess_max"]) or s_ret <= lessons["timely_return_max"]:
        return {"code": "timely", "label": i18n.choose("Salida acertada", "Timely exit") + suffix, "color": "green"}
    if ((exc is not None and exc >= lessons["early_excess_min"] and s_ret >= lessons["early_return_min"])
            or (exc is None and s_ret >= lessons["early_return_no_benchmark_min"])):
        return {"code": "early", "label": i18n.choose("Salida prematura", "Early exit") + suffix, "color": "amber"}
    return {"code": "neutral", "label": i18n.choose("En línea con el mercado", "In line with the market") + suffix, "color": "none"}


def _total_return_price(df: Optional[pd.DataFrame], target: str, after: bool) -> Tuple[Optional[float], Optional[str]]:
    """Dividend- and split-adjusted close (`adj_close`, else `close`) on/after or on/before `target`."""
    col = "adj_close" if (df is not None and "adj_close" in df.columns) else "close"
    return (_series_price_on_or_after if after else _series_price_on_or_before)(df, target, col)


def _sale_window(stock_df: Optional[pd.DataFrame], spy_df: Optional[pd.DataFrame], sale_date: str,
                 start_adj: Optional[float], spy_start: Optional[float], as_of: str, days: int) -> Dict[str, Any]:
    target = (date.fromisoformat(sale_date) + timedelta(days=days)).isoformat()
    if as_of < target:
        return {"matured": False, "target_date": target,
                "days_remaining": (date.fromisoformat(target) - date.fromisoformat(as_of)).days}
    end, end_dt = _total_return_price(stock_df, target, after=True)
    spy_end, _ = _total_return_price(spy_df, target, after=True)
    if end_dt is None or end_dt > as_of:
        end, spy_end = None, None
    s_ret = round(end / start_adj - 1.0, 4) if (end and start_adj) else None
    m_ret = round(spy_end / spy_start - 1.0, 4) if (spy_end and spy_start) else None
    return {"matured": True, "target_date": end_dt or target, "stock_return": s_ret, "spy_return": m_ret,
            "excess_vs_spy": round(s_ret - m_ret, 4) if (s_ret is not None and m_ret is not None) else None}


def evaluate_sales(
    conn: sqlite3.Connection,
    market_data: Dict[str, pd.DataFrame],
    spy_df: Optional[pd.DataFrame],
    as_of: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Every active sale, partial or final, followed 6 and 12 months from its own date with total-return
    prices (dividends and splits comparable) for the stock and the S&P 500 over the same window.

    Summaries weight the matured sales by the amount realized, in EUR at the trade's own rate; voided sales
    and horizons not reached yet stay out, and partial sales are kept apart from the closing ones."""
    c = cfg or load_portfolio_cfg()
    horizons = list((c.get("journal") or {}).get("post_sale_horizons_days") or [182, 365])
    h6, h12 = int(horizons[0]), int(horizons[1])
    rows = [dict(r) for r in conn.execute(
        "SELECT t.*, p.strategy_id FROM portfolio_trade t JOIN portfolio_position p ON p.id = t.position_id "
        "WHERE t.trade_type='SELL' AND t.voided_at IS NULL AND t.trade_date <= ? ORDER BY t.trade_date, t.id",
        (as_of,),
    ).fetchall()]
    splits_by_cik: Dict[str, List[Tuple[str, float]]] = {}
    sales: List[Dict[str, Any]] = []
    for t in rows:
        cik, tk, sdate = t["cik"], str(t["ticker"]).upper(), str(t["trade_date"])[:10]
        if cik not in splits_by_cik:
            splits_by_cik[cik] = splits_for_cik(conn, cik)
        left = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN trade_type='BUY' THEN shares ELSE -shares END), 0) FROM portfolio_trade "
            "WHERE position_id=? AND voided_at IS NULL AND (trade_date < ? OR (trade_date = ? AND id <= ?))",
            (t["position_id"], sdate, sdate, t["id"]),
        ).fetchone()[0]
        stock_df = market_data.get(tk)
        # Start: the sale price on the as-of share basis, carried to total-return terms with that day's ratio
        px_adj = float(t["price_usd"]) / split_factor_between(splits_by_cik[cik], sdate, as_of)
        close_d, _ = _series_price_on_or_before(stock_df, sdate, "close")
        adj_d, _ = _total_return_price(stock_df, sdate, after=False)
        start = px_adj * (adj_d / close_d) if (close_d and adj_d) else px_adj
        spy_start, _ = _total_return_price(spy_df, sdate, after=False)
        sales.append({
            "trade_id": int(t["id"]), "ticker": tk, "cik": cik, "strategy_id": t["strategy_id"],
            "sale_date": sdate, "shares": float(t["shares"]), "price_usd": float(t["price_usd"]),
            "realized_eur": round(float(t["shares"]) * float(t["price_usd"]) / float(t["fx_eurusd"]), 2),
            "kind": "final" if abs(float(left)) <= 1e-6 else "partial",
            "post_6m": _sale_window(stock_df, spy_df, sdate, start, spy_start, as_of, h6),
            "post_12m": _sale_window(stock_df, spy_df, sdate, start, spy_start, as_of, h12),
        })

    def _summary(items: List[Dict[str, Any]], key: str) -> Dict[str, Any]:
        done = [s for s in items if s[key]["matured"] and s[key].get("excess_vs_spy") is not None]
        weight = sum(s["realized_eur"] for s in done)

        def _w(field: str) -> Optional[float]:
            return round(sum(s["realized_eur"] * s[key][field] for s in done) / weight, 4) if weight > 0 else None

        return {"matured": len(done), "pending": sum(1 for s in items if not s[key]["matured"]),
                "without_price": sum(1 for s in items if s[key]["matured"] and s[key].get("excess_vs_spy") is None),
                "realized_eur": round(weight, 2), "stock_return": _w("stock_return"),
                "spy_return": _w("spy_return"), "excess_vs_spy": _w("excess_vs_spy")}

    groups = {"partial": [s for s in sales if s["kind"] == "partial"], "final": [s for s in sales if s["kind"] == "final"]}
    return {
        "sales": list(reversed(sales)),
        "summary": {kind: {"6m": _summary(items, "post_6m"), "12m": _summary(items, "post_12m")}
                    for kind, items in groups.items()},
    }


def evaluate_closed_positions(
    conn: sqlite3.Connection,
    portfolio_view: Dict[str, Any],
    market_data: Dict[str, pd.DataFrame],
    spy_df: Optional[pd.DataFrame],
    as_of: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluates closed positions with realized EUR/USD returns, post-sale performance vs S&P 500
    (6m, 12m, today) and deterministic summary tables by exit reason and strategy."""
    c = cfg or load_portfolio_cfg()
    horizons = list((c.get("journal") or {}).get("post_sale_horizons_days") or [182, 365])
    h6 = int(horizons[0]) if len(horizons) >= 1 else 182
    h12 = int(horizons[1]) if len(horizons) >= 2 else 365

    closed_raw = list(portfolio_view.get("closed_positions") or [])
    if not closed_raw:
        return {"positions": [], "by_reason": [], "by_strategy": [], "totals": {"count": 0}}

    splits_by_cik: Dict[str, List[Tuple[str, float]]] = {}

    evaluated: List[Dict[str, Any]] = []
    for cp in closed_raw:
        pid = int(cp["id"])
        cik = cp["cik"]
        tk = cp["ticker"].upper()
        if cik not in splits_by_cik:
            splits_by_cik[cik] = splits_for_cik(conn, cik)
        splits = splits_by_cik[cik]

        trades = [
            dict(r) for r in conn.execute(
                "SELECT * FROM portfolio_trade WHERE position_id=? AND voided_at IS NULL ORDER BY trade_date ASC, id ASC",
                (pid,),
            ).fetchall()
        ]
        sells = [t for t in trades if t["trade_type"] == "SELL"]
        buys = [t for t in trades if t["trade_type"] == "BUY"]
        if not sells:
            continue

        close_dt = str(cp.get("closed_at") or sells[-1]["trade_date"])[:10]
        open_dt = str(cp.get("opened_at") or (buys[0]["trade_date"] if buys else close_dt))[:10]
        holding_days = max(0, (date.fromisoformat(close_dt) - date.fromisoformat(open_dt)).days)
        days_since_close = max(0, (date.fromisoformat(as_of) - date.fromisoformat(close_dt)).days)

        # Split-adjusted weighted exit price (on `as_of` share basis to match Yahoo Close)
        sell_sh_adj = 0.0
        sell_proc_usd = 0.0
        for s in sells:
            fac = split_factor_between(splits, str(s["trade_date"]), as_of)
            sell_sh_adj += float(s["shares"]) * fac
            sell_proc_usd += float(s["shares"]) * float(s["price_usd"])
        exit_px_adj = (sell_proc_usd / sell_sh_adj) if sell_sh_adj > 1e-9 else None

        # Exit reason: latest sell trade's exit_reason -> fallback position.close_reason
        reason_id = ""
        for s in reversed(sells):
            if s.get("exit_reason"):
                reason_id = str(s["exit_reason"])
                break
        if not reason_id:
            reason_id = str(cp.get("close_reason") or "")
        reason_lbl = exit_reason_label(reason_id, c)

        # Entry frozen snapshot (first BUY)
        first_snap = None
        if buys:
            srow = conn.execute(
                "SELECT * FROM journal_trade_snapshot WHERE trade_id=?",
                (int(buys[0]["id"]),),
            ).fetchone()
            if srow:
                first_snap = _hydrate_snapshot(dict(srow))

        stock_df = market_data.get(tk)
        w6 = _post_sale_window(stock_df, spy_df, close_dt, exit_px_adj, as_of, h6)
        w12 = _post_sale_window(stock_df, spy_df, close_dt, exit_px_adj, as_of, h12)
        wnow = _post_sale_window(stock_df, spy_df, close_dt, exit_px_adj, as_of, None)
        outcome = _classify_exit_outcome(w6, w12, wnow, c["journal"]["lessons"])

        evaluated.append({
            **cp,
            "opened_at": open_dt,
            "closed_at": close_dt,
            "holding_days": holding_days,
            "days_since_close": days_since_close,
            "exit_price_adj_usd": round(exit_px_adj, 2) if exit_px_adj is not None else None,
            "exit_reason_id": reason_id or "sin_especificar",
            "exit_reason_label": reason_lbl,
            "entry_snapshot": first_snap,
            "post_6m": w6,
            "post_12m": w12,
            "post_now": wnow,
            "outcome": outcome,
        })

    evaluated.sort(key=lambda x: (x["closed_at"], x["ticker"]), reverse=True)

    def _aggregate(group_key: str, label_key: str) -> List[Dict[str, Any]]:
        buckets: Dict[str, List[Dict[str, Any]]] = {}
        labels: Dict[str, str] = {}
        for item in evaluated:
            k = str(item[group_key])
            buckets.setdefault(k, []).append(item)
            labels[k] = str(item[label_key])

        rows: List[Dict[str, Any]] = []
        for k, items in buckets.items():
            rets_eur = [x["return_eur"] for x in items if x.get("return_eur") is not None]
            rets_usd = [x["return_usd"] for x in items if x.get("return_usd") is not None]
            wins = sum(1 for r in rets_eur if r >= 0)
            p6 = [x["post_6m"]["stock_return"] for x in items if x["post_6m"].get("ready") and x["post_6m"].get("stock_return") is not None]
            e6 = [x["post_6m"]["excess_vs_spy"] for x in items if x["post_6m"].get("ready") and x["post_6m"].get("excess_vs_spy") is not None]
            p12 = [x["post_12m"]["stock_return"] for x in items if x["post_12m"].get("ready") and x["post_12m"].get("stock_return") is not None]
            e12 = [x["post_12m"]["excess_vs_spy"] for x in items if x["post_12m"].get("ready") and x["post_12m"].get("excess_vs_spy") is not None]
            pnow = [x["post_now"]["stock_return"] for x in items if x["post_now"].get("stock_return") is not None]
            enow = [x["post_now"]["excess_vs_spy"] for x in items if x["post_now"].get("excess_vs_spy") is not None]

            def _avg(vals: List[float]) -> Optional[float]:
                return round(sum(vals) / len(vals), 4) if vals else None

            rows.append({
                "key": k,
                "label": labels[k],
                "count": len(items),
                "win_rate": round(wins / len(rets_eur), 4) if rets_eur else None,
                "avg_return_eur": _avg(rets_eur),
                "avg_return_usd": _avg(rets_usd),
                "total_pl_eur": round(sum(float(x.get("total_pl_eur") or 0.0) for x in items), 2),
                "avg_post_6m": _avg(p6),
                "avg_excess_6m": _avg(e6),
                "avg_post_12m": _avg(p12),
                "avg_excess_12m": _avg(e12),
                "avg_post_now": _avg(pnow),
                "avg_excess_now": _avg(enow),
                "timely_count": sum(1 for x in items if x["outcome"]["code"] == "timely"),
                "early_count": sum(1 for x in items if x["outcome"]["code"] == "early"),
            })
        rows.sort(key=lambda r: (-r["count"], r["label"]))
        return rows

    all_eur = [x["return_eur"] for x in evaluated if x.get("return_eur") is not None]
    totals = {
        "count": len(evaluated),
        "win_rate": round(sum(1 for r in all_eur if r >= 0) / len(all_eur), 4) if all_eur else None,
        "avg_return_eur": round(sum(all_eur) / len(all_eur), 4) if all_eur else None,
        "total_pl_eur": round(sum(float(x.get("total_pl_eur") or 0.0) for x in evaluated), 2),
        "timely_count": sum(1 for x in evaluated if x["outcome"]["code"] == "timely"),
        "early_count": sum(1 for x in evaluated if x["outcome"]["code"] == "early"),
    }

    return {
        "positions": evaluated,
        "by_reason": _aggregate("exit_reason_id", "exit_reason_label"),
        "by_strategy": _aggregate("strategy_id", "strategy_label"),
        "totals": totals,
    }
