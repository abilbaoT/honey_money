"""Differential reconciliation between two finished DEEP analyses of the same (CIK, strategy).

Design:
- The new analysis is ALWAYS produced blind (never seeing the previous analysis).
- Once the new analysis reaches `stage='done'`, `compute_diff()` deterministically compares
  every quantitative & structural dimension in Python (valuation, expected return, assumptions,
  danger checklist, strengths, milestones, alert level, 10 questions and new SEC documents).
- `reconcile()` stores the Python diff immediately in `analysis_reconciliation` and optionally
  enqueues a lightweight `reconcile:` LLM request (compatible with both `deep-llm` skill and API)
  to explain each material shift grounded strictly in new evidence (or flag unexplained shifts).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.contracts import (
    RECONCILE_AREAS,
    RECONCILE_VERDICTS,
    normalize_reconcile_area,
    normalize_reconcile_verdict,
)
from src.db import upsert
from src.deep import fmt as F
from src.deep import report as R
from src.deep.argue import ask_valid
from src.deep.config import default_profile, load as load_deep_cfg, prompt, strategy_profile
from src.monitoring.config import load as load_mon_cfg

SCENARIOS = ("bear", "base", "bull")
VALID_VERDICTS = RECONCILE_VERDICTS
VALID_AREAS = RECONCILE_AREAS


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def previous_analysis_id(
    conn: sqlite3.Connection,
    cik: str,
    strategy_id: str,
    before_id: int,
) -> Optional[int]:
    """Returns the most recent finished LLM `analysis.id < before_id` for `(cik, strategy_id)`
    (differential reconciliation only compares LLM analyses against each other)."""
    from src.deep.current import previous_analysis_id as _prev_id
    return _prev_id(conn, cik, strategy_id, before_id, mode="llm")


def _safe_delta(old: Optional[float], new: Optional[float]) -> Optional[float]:
    if old is None or new is None:
        return None
    return new - old


def _safe_pct_change(old: Optional[float], new: Optional[float]) -> Optional[float]:
    if old is None or new is None or old == 0:
        return None
    return new / old - 1.0


def _checklist_map(d: Dict[str, Any], prof: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    tests = (prof.get("checklist") or {}).get("tests") or {}
    out: Dict[str, Dict[str, Any]] = {}
    for name, spec in tests.items():
        sig = d["sig"].get(spec["signal"])
        out[name] = {
            "name": name,
            "label": spec.get("label", name),
            "severity": spec.get("severity", "critical"),
            "color": sig["color"] if sig else None,
            "value": sig["value"] if sig else None,
        }
    return out


def _questions_snapshot(conn: sqlite3.Connection, d: Dict[str, Any], prof: Dict[str, Any]) -> List[Dict[str, Any]]:
    from src.ui import data as ui_data

    fast = ui_data._fast_for_analysis(conn, d["a"]["fast_run_id"], d["a"]["cutoff"])
    ans = R.answers(d, fast, prof)
    text = {k: (nr["text"] or "") for k, nr in d["narrative"].items()}
    intro = R._intro_of(d, text) or (ans[0][1] if ans else "")
    out: List[Dict[str, Any]] = []
    for idx, (q, (col, short, _)) in enumerate(zip(prof["questions"], ans), start=1):
        out.append({
            "num": idx,
            "title": q["title"],
            "color": col if q.get("colored", True) else None,
            "text": intro if idx == 1 else text.get(f"q{idx}", short),
        })
    return out


def compute_diff(conn: sqlite3.Connection, prev_id: int, new_id: int) -> Dict[str, Any]:
    """Pure Python deterministic diff between two finished analyses of the same `(cik, strategy_id)`."""
    rcfg = load_mon_cfg()["reconcile"]
    row_new = conn.execute(
        "SELECT a.id, a.cik, a.fast_run_id, a.cutoff, a.stage, a.mode, a.price, a.deep_config_version, "
        "c.ticker, c.name, a.strategy_id FROM analysis a "
        "JOIN company c ON c.cik=a.cik WHERE a.id=?",
        (new_id,),
    ).fetchone()
    row_prev = conn.execute(
        "SELECT a.id, a.cik, a.fast_run_id, a.cutoff, a.stage, a.mode, a.price, a.deep_config_version, "
        "c.ticker, c.name, a.strategy_id FROM analysis a "
        "JOIN company c ON c.cik=a.cik WHERE a.id=?",
        (prev_id,),
    ).fetchone()
    if not row_new or not row_prev:
        raise ValueError(f"No se encontraron ambos análisis ({prev_id}, {new_id}) para comparar.")

    sid = row_new["strategy_id"] or row_prev["strategy_id"] or ""
    prof = strategy_profile(sid) if sid else default_profile()
    d_prev = R._load(conn, prev_id, profile=prof)
    d_new = R._load(conn, new_id, profile=prof)

    num_p = d_prev["res"].get("numbers") or {}
    num_n = d_new["res"].get("numbers") or {}
    comp_p = num_p.get("comparison") or {}
    comp_n = num_n.get("comparison") or {}
    mos_p = num_p.get("margin_of_safety") or {}
    mos_n = num_n.get("margin_of_safety") or {}

    val_diff = {
        "price_prev": row_prev["price"],
        "price_new": row_new["price"],
        "price_change_pct": _safe_pct_change(row_prev["price"], row_new["price"]),
        "weighted_value_prev": comp_p.get("weighted_value"),
        "weighted_value_new": comp_n.get("weighted_value"),
        "weighted_value_change_pct": _safe_pct_change(comp_p.get("weighted_value"), comp_n.get("weighted_value")),
        "weighted_return_prev": num_p.get("weighted_return"),
        "weighted_return_new": num_n.get("weighted_return"),
        "weighted_return_delta_pts": _safe_delta(num_p.get("weighted_return"), num_n.get("weighted_return")),
        "mos_weighted_prev": mos_p.get("weighted"),
        "mos_weighted_new": mos_n.get("weighted"),
        "mos_no_growth_prev": mos_p.get("no_growth"),
        "mos_no_growth_new": mos_n.get("no_growth"),
    }

    # Per-scenario valuation & assumptions comparison
    sc_p = num_p.get("scenarios") or {}
    sc_n = num_n.get("scenarios") or {}
    scenarios_diff: Dict[str, Dict[str, Any]] = {}
    for k in SCENARIOS:
        sp = sc_p.get(k) or {}
        sn = sc_n.get(k) or {}
        rp = sp.get("range") or {}
        rn = sn.get("range") or {}
        srow_p = d_prev["scen"].get(k)
        srow_n = d_new["scen"].get(k)
        v_prev = rp.get("mid", srow_p["value_mid"] if srow_p else None)
        v_new = rn.get("mid", srow_n["value_mid"] if srow_n else None)
        scenarios_diff[k] = {
            "label": R.SCEN[k],
            "value_mid_prev": v_prev,
            "value_mid_new": v_new,
            "value_change_pct": _safe_pct_change(v_prev, v_new),
            "implied_return_prev": sp.get("implied_return", srow_p["implied_return"] if srow_p else None),
            "implied_return_new": sn.get("implied_return", srow_n["implied_return"] if srow_n else None),
            "implied_return_delta": _safe_delta(
                sp.get("implied_return", srow_p["implied_return"] if srow_p else None),
                sn.get("implied_return", srow_n["implied_return"] if srow_n else None),
            ),
            "revenue_growth_prev": sp.get("revenue_growth"),
            "revenue_growth_new": sn.get("revenue_growth"),
            "revenue_growth_delta": _safe_delta(sp.get("revenue_growth"), sn.get("revenue_growth")),
            "year1_growth_prev": sp.get("year1_growth"),
            "year1_growth_new": sn.get("year1_growth"),
            "recovery_growth_prev": sp.get("recovery_growth"),
            "recovery_growth_new": sn.get("recovery_growth"),
            "half_life_prev": sp.get("half_life_years"),
            "half_life_new": sn.get("half_life_years"),
            "fcf_margin_prev": sp.get("fcf_margin"),
            "fcf_margin_new": sn.get("fcf_margin"),
            "fcf_margin_delta": _safe_delta(sp.get("fcf_margin"), sn.get("fcf_margin")),
            "terminal_growth_prev": sp.get("terminal_growth"),
            "terminal_growth_new": sn.get("terminal_growth"),
        }

    # Danger checklist diff
    chk_p = _checklist_map(d_prev, prof)
    chk_n = _checklist_map(d_new, prof)
    crit_added_reds, crit_resolved_reds, crit_changed = [], [], []
    for name in sorted(set(chk_p) | set(chk_n)):
        cp = chk_p.get(name) or {}
        cn = chk_n.get(name) or {}
        col_p, col_n = cp.get("color"), cn.get("color")
        if col_p != col_n:
            entry = {
                "name": name,
                "label": cn.get("label") or cp.get("label") or name,
                "severity": cn.get("severity") or cp.get("severity") or "critical",
                "from": col_p,
                "to": col_n,
            }
            crit_changed.append(entry)
            if entry["severity"] == "critical":
                if col_n == "red" and col_p != "red":
                    crit_added_reds.append(entry["label"])
                elif col_p == "red" and col_n != "red":
                    crit_resolved_reds.append(entry["label"])

    checklist_diff = {
        "risk_level_prev": d_prev["risk_level"],
        "risk_level_new": d_new["risk_level"],
        "critical_reds_prev": d_prev["critical_reds"],
        "critical_reds_new": d_new["critical_reds"],
        "added_critical_reds": crit_added_reds,
        "resolved_critical_reds": crit_resolved_reds,
        "changed_signals": crit_changed,
    }

    # Strengths diff
    st_p = {x["label"]: bool(x["met"]) for x in (d_prev.get("strengths") or [])}
    st_n = {x["label"]: bool(x["met"]) for x in (d_new.get("strengths") or [])}
    strengths_diff = {
        "prev_met": sum(st_p.values()),
        "prev_total": len(st_p),
        "new_met": sum(st_n.values()),
        "new_total": len(st_n),
        "gained": sorted([k for k, v in st_n.items() if v and not st_p.get(k, False)]),
        "lost": sorted([k for k, v in st_p.items() if v and not st_n.get(k, False)]),
    }

    # Milestones, invalidation rules & review alerts diff
    ms_p = [dict(r) for r in d_prev["rules"] if r["kind"] == "confirm"]
    ms_n = [dict(r) for r in d_new["rules"] if r["kind"] == "confirm"]
    inv_p = [dict(r) for r in d_prev["rules"] if r["kind"] == "invalidation"]
    inv_n = [dict(r) for r in d_new["rules"] if r["kind"] == "invalidation"]
    rev_p = dict(d_prev["review"]) if d_prev.get("review") else None
    rev_n = dict(d_new["review"]) if d_new.get("review") else None

    tracking_diff = {
        "milestones_prev_count": len(ms_p),
        "milestones_new_count": len(ms_n),
        "milestones_prev": [{"metric": r["metric"], "deadline": r["deadline"], "status": r["status"], "description": r["description"]} for r in ms_p],
        "milestones_new": [{"metric": r["metric"], "deadline": r["deadline"], "status": r["status"], "description": r["description"]} for r in ms_n],
        "invalidation_prev_count": len(inv_p),
        "invalidation_new_count": len(inv_n),
        "alert_prev": {"level": rev_p["alert_level"], "label": rev_p["alert_label"], "state": rev_p["thesis_state"]} if rev_p else None,
        "alert_new": {"level": rev_n["alert_level"], "label": rev_n["alert_label"], "state": rev_n["thesis_state"]} if rev_n else None,
    }

    # 10 questions color & headline diff
    qs_p = _questions_snapshot(conn, d_prev, prof)
    qs_n = _questions_snapshot(conn, d_new, prof)
    questions_diff: List[Dict[str, Any]] = []
    for qp, qn in zip(qs_p, qs_n):
        questions_diff.append({
            "num": qn["num"],
            "title": qn["title"],
            "color_prev": qp["color"],
            "color_new": qn["color"],
            "color_changed": qp["color"] != qn["color"],
            "text_prev": qp["text"],
            "text_new": qn["text"],
        })

    txt_p = {k: (nr["text"] or "") for k, nr in d_prev["narrative"].items()}
    txt_n = {k: (nr["text"] or "") for k, nr in d_new["narrative"].items()}

    # New documents filed between prev_cutoff and new_cutoff
    new_docs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, form, section, items, filed_at, period_end, url FROM document "
            "WHERE cik=? AND filed_at > ? AND filed_at <= ? ORDER BY filed_at DESC, form",
            (row_new["cik"], row_prev["cutoff"], row_new["cutoff"]),
        ).fetchall()
    ]

    # Monitoring events between prev_cutoff and new_cutoff
    from src.monitoring.triggers import pair_event_params, pair_event_sql

    mon_events = [
        dict(r)
        for r in conn.execute(
            "SELECT id, event_type, severity, event_date, title, detail FROM monitoring_event "
            f"WHERE cik=? AND {pair_event_sql(include_resolved=True)} AND event_date > ? AND event_date <= ? "
            "ORDER BY recommends_deep DESC, event_date DESC",
            (row_new["cik"], *pair_event_params(sid, include_resolved=True), row_prev["cutoff"], row_new["cutoff"]),
        ).fetchall()
    ]

    # Material changes summary (deterministic flags from config/monitoring.json)
    material: List[str] = []
    wv_chg = val_diff["weighted_value_change_pct"]
    if wv_chg is not None and abs(wv_chg) >= float(rcfg["material_value_change_pct"]):
        material.append(
            f"Valor ponderado {F.price(val_diff['weighted_value_prev'], 0)} → "
            f"{F.price(val_diff['weighted_value_new'], 0)} ({F.pct(wv_chg, 1, True)})"
        )
    wr_chg = val_diff["weighted_return_delta_pts"]
    if wr_chg is not None and abs(wr_chg) >= float(rcfg["material_return_change_pts"]):
        material.append(
            f"Rentabilidad esperada {F.pct(val_diff['weighted_return_prev'])} → "
            f"{F.pct(val_diff['weighted_return_new'])} ({F.pts(wr_chg, 1, True)})"
        )
    base_d = scenarios_diff["base"]
    if base_d["revenue_growth_delta"] is not None and abs(base_d["revenue_growth_delta"]) >= float(rcfg["material_growth_change_pts"]):
        material.append(
            f"Crecimiento escenario normal {F.pct(base_d['revenue_growth_prev'])} → {F.pct(base_d['revenue_growth_new'])}"
        )
    if base_d["fcf_margin_delta"] is not None and abs(base_d["fcf_margin_delta"]) >= float(rcfg["material_margin_change_pts"]):
        material.append(
            f"Margen FCF−SBC normal {F.pct(base_d['fcf_margin_prev'])} → {F.pct(base_d['fcf_margin_new'])}"
        )
    if checklist_diff["risk_level_prev"] != checklist_diff["risk_level_new"] or crit_added_reds or crit_resolved_reds:
        material.append(
            f"Nivel de peligro: {checklist_diff['risk_level_prev']} → {checklist_diff['risk_level_new']} "
            f"(críticas rojas {checklist_diff['critical_reds_prev']} → {checklist_diff['critical_reds_new']})"
        )
    if strengths_diff["gained"] or strengths_diff["lost"]:
        material.append(
            f"Fortalezas: {strengths_diff['prev_met']}/{strengths_diff['prev_total']} → "
            f"{strengths_diff['new_met']}/{strengths_diff['new_total']}"
        )
    changed_qs = [q for q in questions_diff if q["color_changed"]]
    if changed_qs:
        q_str = ", ".join(f"P{q['num']} ({q['color_prev'] or '—'}→{q['color_new'] or '—'})" for q in changed_qs)
        material.append(f"Preguntas con cambio de color: {q_str}")

    return {
        "cik": row_new["cik"],
        "ticker": row_new["ticker"],
        "name": row_new["name"],
        "strategy_id": sid,
        "prev_analysis_id": prev_id,
        "new_analysis_id": new_id,
        "prev_cutoff": row_prev["cutoff"],
        "new_cutoff": row_new["cutoff"],
        "headline_prev": R._headline_of(d_prev, txt_p),
        "headline_new": R._headline_of(d_new, txt_n),
        "valuation": val_diff,
        "scenarios": scenarios_diff,
        "checklist": checklist_diff,
        "strengths": strengths_diff,
        "tracking": tracking_diff,
        "questions": questions_diff,
        "new_documents": new_docs,
        "monitoring_events": mon_events,
        "material_changes": material,
    }


def _diff_to_prompt_text(diff: Dict[str, Any]) -> str:
    v = diff["valuation"]
    lines = [
        f"- Precio: {F.price(v['price_prev'])} ({diff['prev_cutoff']}) → {F.price(v['price_new'])} ({diff['new_cutoff']})",
        f"- Valor ponderado: {F.price(v['weighted_value_prev'], 0)} → {F.price(v['weighted_value_new'], 0)} ({F.pct(v['weighted_value_change_pct'], 1, True) if v['weighted_value_change_pct'] is not None else 'n/d'})",
        f"- Rentabilidad anual implícita ponderada: {F.pct(v['weighted_return_prev'])} → {F.pct(v['weighted_return_new'])}",
        f"- Tesis anterior: {diff['headline_prev']}",
        f"- Tesis nueva (ciega): {diff['headline_new']}",
    ]
    for k in SCENARIOS:
        s = diff["scenarios"][k]
        lines.append(
            f"- Escenario {s['label']}: valor {F.price(s['value_mid_prev'], 0)} → {F.price(s['value_mid_new'], 0)}, "
            f"crec. {F.pct(s['revenue_growth_prev'])} → {F.pct(s['revenue_growth_new'])}, "
            f"margen {F.pct(s['fcf_margin_prev'])} → {F.pct(s['fcf_margin_new'])}"
        )
    chk = diff["checklist"]
    lines.append(
        f"- Peligros: {chk['risk_level_prev']} → {chk['risk_level_new']} "
        f"(críticas rojas {chk['critical_reds_prev']} → {chk['critical_reds_new']}; "
        f"nuevas rojas: {', '.join(chk['added_critical_reds']) or 'ninguna'}; "
        f"resueltas: {', '.join(chk['resolved_critical_reds']) or 'ninguna'})"
    )
    st = diff["strengths"]
    lines.append(
        f"- Fortalezas: {st['prev_met']}/{st['prev_total']} → {st['new_met']}/{st['new_total']} "
        f"(ganadas: {', '.join(st['gained']) or 'ninguna'}; perdidas: {', '.join(st['lost']) or 'ninguna'})"
    )
    changed_qs = [q for q in diff["questions"] if q["color_changed"]]
    if changed_qs:
        lines.append("- Cambio de color en preguntas: " + "; ".join(
            f"P{q['num']} {q['title']} ({q['color_prev']} → {q['color_new']})" for q in changed_qs
        ))
    if diff["material_changes"]:
        lines.append("- Cambios materiales detectados por Python: " + " | ".join(diff["material_changes"]))
    return "\n".join(lines)


def _check_reconcile_answer(ans: Dict[str, Any], valid_ids: set) -> List[str]:
    errors: List[str] = []
    if not isinstance(ans, dict):
        return ["respuesta: debe ser un objeto JSON"]
    hs = ans.get("headline_shift")
    if not isinstance(hs, str) or not hs.strip():
        errors.append("headline_shift: falta el resumen de cambio")
    verdict = normalize_reconcile_verdict(ans.get("verdict"))
    if verdict not in VALID_VERDICTS:
        errors.append(f"verdict: debe ser uno de {', '.join(VALID_VERDICTS)}")
    else:
        ans["verdict"] = verdict
    changes = ans.get("changes")
    if not isinstance(changes, list):
        errors.append("changes: debe ser una lista")
    else:
        for i, ch in enumerate(changes):
            if not isinstance(ch, dict):
                errors.append(f"changes[{i}]: debe ser un objeto")
                continue
            area = normalize_reconcile_area(ch.get("area"))
            if area not in VALID_AREAS:
                errors.append(f"changes[{i}].area: valor no válido ({ch.get('area')})")
            else:
                ch["area"] = area
            if not ch.get("change") or not ch.get("cause"):
                errors.append(f"changes[{i}]: faltan 'change' o 'cause'")
            evs = ch.get("evidence") or []
            bad = [e for e in evs if e not in valid_ids]
            if bad:
                errors.append(f"changes[{i}].evidence: identificadores inexistentes {bad}")
            if ch.get("grounded_in_new_evidence") and valid_ids and not evs:
                errors.append(f"changes[{i}]: si está respaldado por evidencia nueva debe citar al menos un identificador")
    from src import i18n
    forbidden = i18n.pick_list(load_deep_cfg()["writing"], "forbidden_words")
    blob = json.dumps(ans, ensure_ascii=False).lower()
    for w in forbidden:
        if re.search(rf"\b{re.escape(w)}\b", blob):
            errors.append(f"lenguaje prohibido: no se usa la palabra «{w}»")
    return errors


def needs_llm_reconciliation(diff: Optional[Dict[str, Any]]) -> bool:
    """True only when deterministic comparison found material changes worth an LLM explanation (point 54)."""
    if not diff:
        return False
    return bool(diff.get("material_changes"))


def reconcile(
    conn: sqlite3.Connection,
    new_analysis_id: int,
    prev_analysis_id: Optional[int] = None,
    run_llm: bool = True,
    force_llm: bool = False,
) -> Optional[Dict[str, Any]]:
    """Computes & persists deterministic diff and optionally runs/enqueues the `reconcile:` LLM stage."""
    row = conn.execute(
        "SELECT a.id, a.cik, a.cutoff, a.mode, c.ticker, c.name, "
        "a.strategy_id FROM analysis a "
        "JOIN company c ON c.cik=a.cik WHERE a.id=?",
        (new_analysis_id,),
    ).fetchone()
    if not row or row["mode"] != "llm":
        return None
    sid = row["strategy_id"] or ""
    pid = prev_analysis_id or previous_analysis_id(conn, row["cik"], sid, new_analysis_id)
    if not pid:
        return None

    diff = compute_diff(conn, pid, new_analysis_id)
    now_ts = _now()
    existing = conn.execute(
        "SELECT * FROM analysis_reconciliation WHERE prev_analysis_id=? AND new_analysis_id=?",
        (pid, new_analysis_id),
    ).fetchone()

    if existing and existing["status"] == "done" and existing["summary_json"]:
        # Refresh Python diff while keeping validated LLM explanation
        conn.execute(
            "UPDATE analysis_reconciliation SET diff_json=?, updated_at=? WHERE id=?",
            (json.dumps(diff, ensure_ascii=False, default=str), now_ts, existing["id"]),
        )
        conn.commit()
        return {
            "prev_analysis_id": pid,
            "new_analysis_id": new_analysis_id,
            "status": "done",
            "diff": diff,
            "summary": json.loads(existing["summary_json"]),
        }

    status = "python_only"
    llm_key: Optional[str] = None
    summary_obj: Optional[Dict[str, Any]] = None

    from src.deep.llm import is_llm_enabled
    if run_llm and is_llm_enabled(conn) and (force_llm or needs_llm_reconciliation(diff)):
        # Gather ONLY facts/data from documents filed strictly after prev_cutoff
        from src.deep.config import strategy_profile
        from src.deep.read import reading_version
        prof = strategy_profile(sid) if sid else None
        qv = reading_version(prof)
        new_facts = conn.execute(
            "SELECT f.id, f.topic, f.statement, d.form, d.filed_at FROM fact f "
            "JOIN document d ON d.id=f.document_id "
            "WHERE d.cik=? AND f.verified=1 AND f.questionnaire_version=? AND d.filed_at > ? AND d.filed_at <= ? "
            "ORDER BY d.filed_at DESC, f.id LIMIT 60",
            (row["cik"], qv, diff["prev_cutoff"], diff["new_cutoff"]),
        ).fetchall()
        new_data = conn.execute(
            "SELECT x.id, x.kind, x.fields, d.form, d.filed_at FROM datum x "
            "JOIN document d ON d.id=x.document_id "
            "WHERE d.cik=? AND x.verified=1 AND x.questionnaire_version=? AND d.filed_at > ? AND d.filed_at <= ? "
            "ORDER BY d.filed_at DESC, x.id LIMIT 30",
            (row["cik"], qv, diff["prev_cutoff"], diff["new_cutoff"]),
        ).fetchall()

        valid_ids = set()
        ev_lines = []
        for idx, frow in enumerate(new_facts, start=1):
            fid = f"F{idx}"
            valid_ids.add(fid)
            ev_lines.append(f"- {fid} [{frow['form']} {frow['filed_at']} · {frow['topic']}]: {frow['statement']}")
        for idx, drow in enumerate(new_data, start=1):
            did = f"D{idx}"
            valid_ids.add(did)
            ev_lines.append(f"- {did} [{drow['form']} {drow['filed_at']} · {drow['kind']}]: {drow['fields']}")

        event_lines = []
        for idx, mev in enumerate(diff["monitoring_events"], start=1):
            eid = f"E{idx}"
            valid_ids.add(eid)
            event_lines.append(f"- {eid} [{mev['event_date']}]: {mev['title']} — {mev['detail']}")
        for doc in diff["new_documents"]:
            event_lines.append(f"- Documento SEC {doc['form']} ({doc['section']}, {doc['filed_at']}, ítems {doc['items'] or '—'})")

        user_prompt = prompt("reconcile.md").format(
            company=row["name"],
            ticker=row["ticker"],
            strategy_id=sid or "—",
            prev_id=pid,
            prev_cutoff=diff["prev_cutoff"],
            new_id=new_analysis_id,
            new_cutoff=diff["new_cutoff"],
            diff_summary=_diff_to_prompt_text(diff),
            new_events="\n".join(event_lines) or "(sin documentos ni eventos nuevos registrados en este intervalo)",
            new_evidence="\n".join(ev_lines) or "(sin hechos nuevos leídos en este intervalo)",
        )
        stage_name = f"reconcile:{row['ticker']}:{pid}->{new_analysis_id}"
        llm_key, ans, errs = ask_valid(
            conn, stage_name, user_prompt,
            lambda a: _check_reconcile_answer(a, valid_ids),
            "reconcile_system.md",
        )
        if ans is None:
            status = "waiting"
        elif errs:
            status = "invalid"
            summary_obj = {"errors": errs, "raw": ans}
        else:
            status = "done"
            summary_obj = ans

    upsert(
        conn,
        "analysis_reconciliation",
        {
            "cik": row["cik"],
            "strategy_id": sid,
            "prev_analysis_id": pid,
            "new_analysis_id": new_analysis_id,
            "cutoff": row["cutoff"],
            "diff_json": json.dumps(diff, ensure_ascii=False, default=str),
            "llm_key": llm_key,
            "summary_json": json.dumps(summary_obj, ensure_ascii=False) if summary_obj is not None else None,
            "status": status,
            "created_at": existing["created_at"] if existing else now_ts,
            "updated_at": now_ts,
        },
        ["prev_analysis_id", "new_analysis_id"],
    )
    conn.commit()
    return {
        "prev_analysis_id": pid,
        "new_analysis_id": new_analysis_id,
        "status": status,
        "llm_key": llm_key,
        "diff": diff,
        "summary": summary_obj,
    }


def load_reconciliation(conn: sqlite3.Connection, new_analysis_id: int) -> Optional[Dict[str, Any]]:
    """Loads stored reconciliation (or computes Python diff on the fly if two versions exist)."""
    row = conn.execute(
        "SELECT * FROM analysis_reconciliation WHERE new_analysis_id=? ORDER BY id DESC LIMIT 1",
        (new_analysis_id,),
    ).fetchone()
    if row:
        summary = json.loads(row["summary_json"]) if row["summary_json"] else None
        if isinstance(summary, dict):
            vd = normalize_reconcile_verdict(summary.get("verdict"))
            if vd:
                summary["verdict"] = vd
            for ch in summary.get("changes") or []:
                if isinstance(ch, dict):
                    ar = normalize_reconcile_area(ch.get("area"))
                    if ar:
                        ch["area"] = ar
        return {
            "id": row["id"],
            "prev_analysis_id": row["prev_analysis_id"],
            "new_analysis_id": row["new_analysis_id"],
            "cutoff": row["cutoff"],
            "status": row["status"],
            "llm_key": row["llm_key"],
            "diff": json.loads(row["diff_json"]) if row["diff_json"] else {},
            "summary": summary,
            "updated_at": row["updated_at"],
        }
    a = conn.execute(
        "SELECT a.cik, a.mode, a.strategy_id FROM analysis a "
        "WHERE a.id=? AND a.stage='done' AND a.mode='llm'",
        (new_analysis_id,),
    ).fetchone()
    if not a:
        return None
    pid = previous_analysis_id(conn, a["cik"], a["strategy_id"] or "", new_analysis_id)
    if not pid:
        return None
    diff = compute_diff(conn, pid, new_analysis_id)
    return {
        "id": None,
        "prev_analysis_id": pid,
        "new_analysis_id": new_analysis_id,
        "cutoff": diff["new_cutoff"],
        "status": "python_only",
        "llm_key": None,
        "diff": diff,
        "summary": None,
        "updated_at": None,
    }
