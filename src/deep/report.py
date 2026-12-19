"""The DEEP report of one company, built only from what is stored in the database and the active
strategy's DEEP profile in config/deep_strategies/<strategy>.json (used for both Markdown and HTML
without touching the analysis):

- data/deep/<FAST run>/<TICKER>.md: one page with the thesis, danger risk, strategy questions in
  their configured order and colors, and the scenario table.
- data/deep/<FAST run>/detalle/<TICKER>.md: every configured question with all its evidence.
- data/deep/<FAST run>/<TICKER>.html and index.html: self-contained HTML built from the same data.
"""
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src import i18n
from src.deep import fmt as F
from src.deep import write as W
from src.deep.argue import fmt
from src.deep.config import default_profile, load, strategy_profile
from src.deep.read import reading_version
from src.deep.signals import evaluate_strengths, risk_level
from src.labels import thesis_state_word
from src.screening.config.settings import settings

ICON = {"red": "🔴", "amber": "🟠", "green": "🟢", None: "⚪"}
SCEN = {"price": "Lo que descuenta el precio", "bear": "Bajista", "base": "Normal", "bull": "Alcista"}
RESOLUTION = {
    "bear": "al escenario bajista",
    "risk": "riesgo que vigilar",
    "rebutted": "respondida",
    "bajista": "al escenario bajista",
    "riesgo": "riesgo que vigilar",
    "respondida": "respondida",
}
MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
VAR = {"revenue_growth": "crecimiento años 1-5", "year1_growth": "crecimiento año 1",
       "half_life_years": "vida media de la frenada", "fcf_margin": "margen del año 5",
       "margin_terminal": "margen terminal (año 10)",
       "discount_rate": "tasa de descuento", "terminal_growth": "crecimiento terminal"}
_MS_STATUS = {"PENDING": "pendiente", "MET": "cumplido", "MISSED": "vencido"}
_DATA_LABELS = {
    "price_volume": "Precio y volumen",
    "supplier": "Proveedores",
    "acquired_revenue": "Aportación de las compradas",
    "litigation": "Litigio o contingencia",
    "adjusted_eps": "BPA ajustado y oficial",
    "buyback": "Recompras",
    "date": "Fecha clave",
    "one_off": "Partida extraordinaria",
}
DISCLAIMER = ("*No es asesoramiento financiero. La empresa cumple los criterios de la estrategia; los valores son rangos "
              "estimados y las rentabilidades, rentabilidades implícitas estimadas, con supuestos explícitos que pueden no cumplirse. "
              "Toda inversión conlleva riesgo.*")


def _ev(ev: List[str]) -> str:
    return f" `[{', '.join(map(str, ev))}]`" if ev else ""


def _month(d: Optional[str]) -> str:
    return f"{MONTHS[int(d[5:7]) - 1]}-{d[:4]}" if d else "?"


def _fields(x) -> str:
    """A read datum in words: its values, amounts in Spanish millions."""
    f = json.loads(x["fields"]) if isinstance(x["fields"], str) else x["fields"]
    out = []
    for k, v in f.items():
        if v in (None, "", False):
            continue
        out.append(F.usd(v) if k == "amount_usd" and isinstance(v, (int, float)) else str(v))
    return " · ".join(out)


def _pct(v: Optional[float], sign: bool = False) -> str:
    return "sin dato" if v is None else F.pct(v, 1, sign)


def _pts(v: Optional[float], sign: bool = False) -> str:
    return "sin dato" if v is None else F.pts(v, 1, sign)


def load_risk_and_selection(
    conn: sqlite3.Connection,
    aid: int,
    strategy_id: Optional[str],
    fast_run_id: Optional[int],
    cik: str,
) -> tuple[str, Optional[float]]:
    """Lightweight equivalent of `_load`'s `risk_level` and `sel.quality` (2 queries instead of 13)."""
    prof = strategy_profile(strategy_id) if strategy_id else default_profile()
    sig = {
        s["name"]: s
        for s in conn.execute("SELECT name, color FROM signal WHERE analysis_id=?", (aid,)).fetchall()
    }
    chk_rows = _checklist({"sig": sig, "profile": prof}, prof)
    reds = sum(1 for _, s in chk_rows if s and s["color"] == "red")
    rlvl = risk_level(reds, prof, chk_rows) or "bajo"
    sel_row = (
        conn.execute(
            "SELECT quality FROM deep_selection WHERE fast_run_id=? AND cik=?",
            (fast_run_id, cik),
        ).fetchone()
        if fast_run_id is not None
        else None
    )
    fast_q = float(sel_row["quality"]) if (sel_row is not None and sel_row["quality"] is not None) else None
    return rlvl, fast_q


def _load_batch(
    conn: sqlite3.Connection,
    aids: List[int],
) -> Dict[int, Dict[str, Any]]:
    """Batch version of `_load` for the `/deep` index: 11 `IN (...)` queries total instead of 13*N."""
    uniq = sorted({int(aid) for aid in aids})
    if not uniq:
        return {}
    marks = ",".join("?" for _ in uniq)
    t_ids = tuple(uniq)

    a_map = {
        int(r["id"]): r
        for r in conn.execute(
            f"SELECT a.id, a.cik, a.fast_run_id, a.cutoff, a.stage, a.mode, a.facts_as_of, "
            f"a.deep_config_version, a.inputs_key, a.code_commit, a.price, a.created_at, a.updated_at, "
            f"c.ticker, c.name, c.industry, c.sic, a.strategy_id "
            f"FROM analysis a JOIN company c ON c.cik=a.cik WHERE a.id IN ({marks})",
            t_ids,
        ).fetchall()
    }
    args_by: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(f"SELECT * FROM argument WHERE analysis_id IN ({marks})", t_ids).fetchall():
        args_by.setdefault(int(r["analysis_id"]), {})[r["kind"]] = r
    res_by: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(f"SELECT * FROM result WHERE analysis_id IN ({marks})", t_ids).fetchall():
        res_by.setdefault(int(r["analysis_id"]), {})[r["name"]] = json.loads(r["content"])
    rules_by: Dict[int, List[Any]] = {}
    for r in conn.execute(
        f"SELECT r.*, (SELECT status FROM rule_check k WHERE k.rule_id=r.id ORDER BY k.cutoff DESC, k.checked_at DESC LIMIT 1) status "
        f"FROM rule r WHERE r.analysis_id IN ({marks}) ORDER BY r.analysis_id, r.id",
        t_ids,
    ).fetchall():
        rules_by.setdefault(int(r["analysis_id"]), []).append(r)
    proj_by: Dict[int, Dict[str, List[Any]]] = {}
    for r in conn.execute(
        f"SELECT * FROM projection WHERE analysis_id IN ({marks}) ORDER BY analysis_id, scenario, year",
        t_ids,
    ).fetchall():
        proj_by.setdefault(int(r["analysis_id"]), {}).setdefault(r["scenario"], []).append(r)
    sig_by: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(f"SELECT * FROM signal WHERE analysis_id IN ({marks})", t_ids).fetchall():
        sig_by.setdefault(int(r["analysis_id"]), {})[r["name"]] = r
    scen_by: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(f"SELECT * FROM scenario WHERE analysis_id IN ({marks})", t_ids).fetchall():
        scen_by.setdefault(int(r["analysis_id"]), {})[r["name"]] = r
    assum_by: Dict[int, Dict[tuple, Any]] = {}
    for r in conn.execute(f"SELECT * FROM assumption WHERE analysis_id IN ({marks})", t_ids).fetchall():
        assum_by.setdefault(int(r["analysis_id"]), {})[(r["scenario"], r["variable"])] = r
    narr_by: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(f"SELECT * FROM narrative WHERE analysis_id IN ({marks})", t_ids).fetchall():
        narr_by.setdefault(int(r["analysis_id"]), {})[r["part"]] = r
    rev_by: Dict[int, Any] = {}
    for r in conn.execute(
        f"SELECT * FROM review WHERE analysis_id IN ({marks}) ORDER BY id DESC",
        t_ids,
    ).fetchall():
        rev_by.setdefault(int(r["analysis_id"]), r)

    fr_ids = sorted({int(a["fast_run_id"]) for a in a_map.values() if a["fast_run_id"] is not None})
    sel_by: Dict[tuple, Any] = {}
    if fr_ids:
        fmarks = ",".join("?" for _ in fr_ids)
        for r in conn.execute(f"SELECT * FROM deep_selection WHERE fast_run_id IN ({fmarks})", tuple(fr_ids)).fetchall():
            sel_by[(int(r["fast_run_id"]), str(r["cik"]))] = r

    # Precompute rank per fast_run_id in one query instead of per analysis
    rank_by_fr: Dict[int, List[tuple]] = {}
    if fr_ids:
        fmarks = ",".join("?" for _ in fr_ids)
        for r in conn.execute(
            f"SELECT a.fast_run_id, a.id, a.cik, r.content FROM analysis a "
            f"JOIN result r ON r.analysis_id=a.id AND r.name='numbers' "
            f"WHERE a.fast_run_id IN ({fmarks}) AND a.stage='done'",
            tuple(fr_ids),
        ).fetchall():
            rank_by_fr.setdefault(int(r["fast_run_id"]), []).append(r)

    out: Dict[int, Dict[str, Any]] = {}
    for aid, a in a_map.items():
        prof = strategy_profile(a["strategy_id"]) if a["strategy_id"] else default_profile()
        args = args_by.get(aid) or {}
        frid = int(a["fast_run_id"]) if a["fast_run_id"] is not None else None
        # Compute rank within cohort matching W.rank(conn, a) -> (Optional[int], int)
        rk_rows = rank_by_fr.get(frid) or [] if frid is not None else []
        best: Dict[str, float] = {}
        for rr in rk_rows:
            wr = json.loads(rr["content"]).get("weighted_return")
            if wr is not None and (rr["cik"] != a["cik"] or rr["id"] == a["id"]):
                best[rr["cik"]] = wr
        own_wr = best.get(a["cik"])
        rk = (None, len(best)) if own_wr is None else (1 + sum(v > own_wr for v in best.values()), len(best))

        d = {
            "a": a,
            "profile": prof,
            "args": args,
            "res": res_by.get(aid) or {},
            "rules": rules_by.get(aid) or [],
            "proj": proj_by.get(aid) or {},
            "sel": sel_by.get((frid, str(a["cik"]))) if frid is not None else None,
            "sig": sig_by.get(aid) or {},
            "the": json.loads(args["thesis"]["content"]) if "thesis" in args else {},
            "anti": json.loads(args["antithesis"]["content"]) if "antithesis" in args else {},
            "news": json.loads(args["news"]["content"]) if "news" in args and args["news"]["valid"] else {},
            "scen": scen_by.get(aid) or {},
            "assum": assum_by.get(aid) or {},
            "data": [],
            "narrative": narr_by.get(aid) or {},
            "review": rev_by.get(aid),
            "rank": rk,
        }
        chk_rows = _checklist(d, prof)
        tests_cfg = (prof.get("checklist") or {}).get("tests") or {}
        d["reds"] = sum(1 for _, s in chk_rows if s and s["color"] == "red")
        d["critical_reds"] = sum(1 for n, s in chk_rows if s and s["color"] == "red" and (tests_cfg.get(n) or {}).get("severity", "critical") == "critical")
        d["critical_ambers"] = sum(1 for n, s in chk_rows if s and s["color"] == "amber" and (tests_cfg.get(n) or {}).get("severity", "critical") == "critical")
        d["warning_reds"] = sum(1 for n, s in chk_rows if s and s["color"] == "red" and (tests_cfg.get(n) or {}).get("severity") == "warning")
        d["warning_ambers"] = sum(1 for n, s in chk_rows if s and s["color"] == "amber" and (tests_cfg.get(n) or {}).get("severity") == "warning")
        d["risk_level"] = risk_level(d["reds"], prof, chk_rows)
        d["strengths"] = evaluate_strengths(d["sig"], prof)
        out[aid] = d
    return out


def _load(conn: sqlite3.Connection, aid: int, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    a = conn.execute(
        "SELECT a.id, a.cik, a.fast_run_id, a.cutoff, a.stage, a.mode, a.facts_as_of, "
        "a.deep_config_version, a.inputs_key, a.code_commit, a.price, a.created_at, a.updated_at, "
        "c.ticker, c.name, c.industry, c.sic, "
        "a.strategy_id "
        "FROM analysis a "
        "JOIN company c ON c.cik=a.cik WHERE a.id=?",
        (aid,),
    ).fetchone()
    prof = profile or (strategy_profile(a["strategy_id"]) if a["strategy_id"] else default_profile())
    args = {r["kind"]: r for r in conn.execute("SELECT * FROM argument WHERE analysis_id=?", (aid,))}
    res = {r["name"]: json.loads(r["content"]) for r in conn.execute("SELECT * FROM result WHERE analysis_id=?", (aid,))}
    rules = conn.execute("SELECT r.*, (SELECT status FROM rule_check k WHERE k.rule_id=r.id ORDER BY k.cutoff DESC, k.checked_at DESC LIMIT 1) status "
                         "FROM rule r WHERE analysis_id=? ORDER BY id", (aid,)).fetchall()
    proj: Dict[str, List[sqlite3.Row]] = {}
    for r in conn.execute("SELECT * FROM projection WHERE analysis_id=? ORDER BY scenario, year", (aid,)):
        proj.setdefault(r["scenario"], []).append(r)
    d = {
        "a": a, "profile": prof, "args": args, "res": res, "rules": rules, "proj": proj,
        "sel": conn.execute("SELECT * FROM deep_selection WHERE fast_run_id=? AND cik=?", (a["fast_run_id"], a["cik"])).fetchone(),
        "sig": {s["name"]: s for s in conn.execute("SELECT * FROM signal WHERE analysis_id=?", (aid,))},
        "the": json.loads(args["thesis"]["content"]) if "thesis" in args else {},
        "anti": json.loads(args["antithesis"]["content"]) if "antithesis" in args else {},
        "news": json.loads(args["news"]["content"]) if "news" in args and args["news"]["valid"] else {},
        "scen": {s["name"]: s for s in conn.execute("SELECT * FROM scenario WHERE analysis_id=?", (aid,))},
        "assum": {(r["scenario"], r["variable"]): r for r in conn.execute("SELECT * FROM assumption WHERE analysis_id=?", (aid,))},
        "data": _analysis_data(conn, a, prof, res.get("evidence")),
        "narrative": {r["part"]: r for r in conn.execute("SELECT * FROM narrative WHERE analysis_id=?", (aid,))},
        "review": conn.execute("SELECT * FROM review WHERE analysis_id=? ORDER BY id DESC LIMIT 1", (aid,)).fetchone(),
        "rank": W.rank(conn, a),
    }
    d["unconfirmed"] = _unconfirmed(conn, d)
    from src.deep import permission as P
    d["permission"] = P.evaluate(conn, aid)
    chk_rows = _checklist(d, prof)
    tests_cfg = (prof.get("checklist") or {}).get("tests") or {}
    d["reds"] = sum(1 for _, s in chk_rows if s and s["color"] == "red")
    d["critical_reds"] = sum(1 for n, s in chk_rows if s and s["color"] == "red" and (tests_cfg.get(n) or {}).get("severity", "critical") == "critical")
    d["critical_ambers"] = sum(1 for n, s in chk_rows if s and s["color"] == "amber" and (tests_cfg.get(n) or {}).get("severity", "critical") == "critical")
    d["warning_reds"] = sum(1 for n, s in chk_rows if s and s["color"] == "red" and (tests_cfg.get(n) or {}).get("severity") == "warning")
    d["warning_ambers"] = sum(1 for n, s in chk_rows if s and s["color"] == "amber" and (tests_cfg.get(n) or {}).get("severity") == "warning")
    d["risk_level"] = risk_level(d["reds"], prof, chk_rows)
    d["strengths"] = evaluate_strengths(d["sig"], prof)
    return d


def _has_severity_tiers(profile: Optional[Dict[str, Any]]) -> bool:
    levels = ((profile or {}).get("checklist") or {}).get("risk_levels") or []
    return any("max_critical_score" in lv for lv in levels)


def _risk_detail(d: Dict[str, Any], profile: Optional[Dict[str, Any]] = None) -> str:
    from src import i18n

    prof = profile or d.get("profile") or default_profile()
    tests_cfg = (prof.get("checklist") or {}).get("tests") or {}
    is_en = i18n.active_lang() == "en"
    if _has_severity_tiers(prof):
        n_crit = sum(1 for t in tests_cfg.values() if t.get("severity", "critical") == "critical")
        cr, ca = d.get("critical_reds", 0), d.get("critical_ambers", 0)
        wr = d.get("warning_reds", 0)
        if is_en:
            parts = [f"{cr} critical red of {n_crit}"]
            if ca:
                parts.append(f"{ca} critical amber")
            if wr:
                parts.append(f"{wr} warning red")
        else:
            parts = [f"{cr} críticas rojas de {n_crit}"]
            if ca:
                parts.append(f"{ca} críticas ámbar")
            if wr:
                parts.append(f"{wr} avisos rojos")
        return ", ".join(parts)
    if is_en:
        return f"{d['reds']} red signals of {len(tests_cfg)}"
    return f"{d['reds']} señales rojas de {len(tests_cfg)}"


def _strengths_line(d: Dict[str, Any]) -> Optional[str]:
    st = d.get("strengths") or []
    if not st:
        return None
    met = [x["label"] for x in st if x["met"]]
    return f"**Fortalezas:** {len(met)}/{len(st)}" + (f" ({', '.join(met)})" if met else " (ninguna)") + "."


# ---------------------------------------------------------------------------
# Checklist & generic color rules (profile-driven)
# ---------------------------------------------------------------------------

def _checklist(d, profile: Optional[Dict[str, Any]] = None) -> List[tuple]:
    prof = profile or d.get("profile") or default_profile()
    order = ["red", "amber", "green", None]
    tests = (prof.get("checklist") or {}).get("tests") or {}
    rows = [(name, d["sig"].get(t["signal"])) for name, t in tests.items()]
    return sorted(rows, key=lambda r: order.index(r[1]["color"] if r[1] else None))


def _worst(colors: List[Optional[str]]) -> Optional[str]:
    for c in ("red", "amber", "green"):
        if c in colors:
            return c
    return None


def return_color(r: Optional[float], rate: float) -> Optional[str]:
    """Colour of an implied return against the strategy's required return (config/deep.json question_colors)."""
    if r is None:
        return None
    qc = load()["question_colors"]
    return ("green" if r > rate + qc["implied_return_green_above_rate_plus"]
            else "amber" if r > rate + qc["implied_return_amber_above_rate_plus"] else "red")


def _segments(d) -> List[sqlite3.Row]:
    return sorted((s for n, s in d["sig"].items() if n.startswith("segment:")), key=lambda s: s["name"])


def _eval_color(q_spec: Dict[str, Any], d: Dict[str, Any], fast_rec, profile: Dict[str, Any], rate: float) -> Optional[str]:
    if not q_spec.get("colored", True):
        return None
    rule = q_spec.get("color_rule", "none")
    if rule == "none":
        return None
    if rule == "static_green":
        return "green"
    if rule == "fast_penalties":
        pen = [p.get("name") or p.get("id") for p in (fast_rec.penalties if fast_rec else [])]
        return "amber" if pen else "green"
    if rule == "verdict_or_market_test":
        from src.contracts import normalize_slowdown_verdict
        the = d["the"]
        verdict = normalize_slowdown_verdict((the.get("verdict") or {}).get("answer"))
        color = load()["thesis"]["verdicts"].get(verdict)
        if color is not None:
            return color
        mt = the.get("market_test") or []
        n_c, n_f = sum(m.get("verdict") == "contradice" for m in mt), sum(m.get("verdict") == "confirma" for m in mt)
        return "green" if n_c > n_f else "red" if n_f > n_c else "amber"
    if rule == "risk_level":
        if _has_severity_tiers(profile):
            if d["risk_level"] == "alto":
                return "red"
            if d["risk_level"] == "moderado" or d.get("critical_ambers", 0) > 0:
                return "amber"
            return "green"
        tests = [(n, s) for n, s in _checklist(d, profile) if s]
        reds = [n for n, s in tests if s["color"] == "red"]
        ambers = [n for n, s in tests if s["color"] == "amber"]
        return {"alto": "red", "moderado": "amber"}.get(d["risk_level"], "amber" if reds or ambers else "green")
    if rule == "worst_checklist":
        q_sigs = set(q_spec.get("signals") or [])
        tests = (profile.get("checklist") or {}).get("tests") or {}
        critical_only = q_spec.get("critical_only", False)     # warnings are context: they do not color the question
        return _worst([s["color"] for n, s in _checklist(d, profile) if s and s["name"] in q_sigs
                       and not (critical_only and (tests.get(n) or {}).get("severity") == "warning")])
    if rule == "bear_balance":
        sig, num = d["sig"], d["res"].get("numbers") or {}
        bb = num.get("bear_balance") or {}
        bear, price = d["scen"].get("bear"), d["a"]["price"]
        fall = bear["value_mid"] / price - 1 if bear and price else None
        cust = [c for c in (sig.get("customer_max_revenue_share"), sig.get("customer_max_receivables_share"))
                if c and c["value"] is not None and c["value"] >= 0.10]
        return "red" if bb and not bb.get("holds") else "amber" if (fall is not None and fall < 0) or cust else "green"
    if rule == "return_base":
        sc = (d["res"].get("numbers") or {}).get("scenarios") or {}
        return return_color((sc.get("base") or {}).get("implied_return"), rate)
    if rule == "return_weighted":
        w = (d["res"].get("numbers") or {}).get("weighted_return")
        return return_color(w, rate)
    if rule == "invalidation_rules":
        inv = [r for r in d["rules"] if r["kind"] == "invalidation"]
        ms = [r for r in d["rules"] if r["kind"] == "confirm"]
        sp = {k: [r for r in d["rules"] if r["kind"] == k] for k in ("bear", "base", "bull")}
        trig = [r for r in inv if r["status"] == "TRIGGERED"]
        missed = [r for r in ms if r["status"] == "MISSED"]
        share = {k: sum(r["status"] == "TRIGGERED" for r in v) / len(v) for k, v in sp.items() if v}
        best = max(share.values(), default=0)
        top = [k for k, v in share.items() if v == best]
        heading = top[0] if best > 0 and len(top) == 1 else None
        return "red" if trig else "amber" if (heading == "bear" or missed) else "green"
    return None


# ---------------------------------------------------------------------------
# Reusable scenario table and question blocks (zero strategy names in Python)
# ---------------------------------------------------------------------------

def _scenario_table(d) -> List[str]:
    num = d["res"].get("numbers") or {}
    sc, proj, price = num.get("scenarios") or {}, d["proj"], d["a"]["price"]
    if not sc:
        return []
    rows0 = proj.get("base") or []
    span = f"{_month(rows0[0]['period_end'])} a {_month(rows0[4]['period_end'])}" if len(rows0) >= 5 else "años 1-5"
    L = ([i18n.choose("*Rangos diagnósticos: no valorable por este método. Sin techo, sin precio sin crecimiento y sin permiso.*",
                      "*Diagnostic ranges: not valuable by this method. No ceiling, no no-growth price and no permission.*"), ""]
         if num.get("valuation_status") == "diagnostic" else [])
    L += [f"| Escenario | Prob. | Crecimiento anual compuesto ({span}) | Ingresos del año 5 | Margen FCF−SBC año 5 | "
         f"Valor por acción (tasa ±1) | Frente al precio | BPA año 1 | PER hoy / que justifica el valor | Rentabilidad anual implícita |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    by = num.get("reverse_by_rate") or {}
    if "price" in sc:
        gs = " / ".join(_pct(g) for g in by.values())
        rates = "/".join(F.num(float(r) * 100, 0) for r in by)
        L.append(f"| *{SCEN['price']}* | — | {gs} (tasa {rates} %) | — | {F.pct(sc['price']['fcf_margin'])} | "
                 f"**{F.price(price, 0)}** (el precio) | — | — | — | {_pct(num['policy']['discount_rate'])} |")
    for k in ("bear", "base", "bull"):
        if k not in sc:
            continue
        x = sc[k]
        # A sheet not valuable by this method keeps its ranges only as a diagnostic (no scenario rows, no ceiling).
        s = d["scen"].get(k) or {"value_low": x["range"]["low"], "value_mid": x["range"]["mid"], "value_high": x["range"]["high"]}
        r = proj.get(k) or []
        rev5 = F.usd(r[4]["revenue"]) if len(r) >= 5 else "?"
        eps1 = F.price(r[0]["eps"], 2) if r and r[0]["eps"] is not None else "sin dato"
        pe = (f"{F.num(x['pe_today'], 1)} / {F.num(x['pe_justified'], 1)}" if x.get("pe_today") else "—")
        rec_txt = f", vuelve a {F.pct(x['recovery_growth'])}" if x.get("recovery_growth") is not None else ""
        g_cell = (f"{F.pct(x['revenue_growth'])} (A1 {F.pct(x['year1_growth'])}{rec_txt}, VM {F.num(x['half_life_years'], 1)}a)"
                  if x.get("half_life_years") is not None else F.pct(x["revenue_growth"]))
        pol_tg = (num.get("policy") or {}).get("terminal_growth")
        if x.get("terminal_growth") is not None and pol_tg is not None and abs(x["terminal_growth"] - pol_tg) > 1e-6:
            g_cell += f", term. {F.pct(x['terminal_growth'])}"
        L.append(f"| {SCEN[k]} | {F.pct(x['probability'], 0)} | {g_cell} | {rev5} | {F.pct(x['fcf_margin'])} | "
                 f"{F.num(s['value_low'], 0)} – **{F.num(s['value_mid'], 0)}** – {F.num(s['value_high'], 0)} $ | "
                 f"{F.pct(s['value_mid'] / price - 1, 0, True)} | {eps1} | {pe} | {_pct(x.get('implied_return'))} |")
    return L


def _eval_question(q_spec: Dict[str, Any], d: Dict[str, Any], fast_rec, profile: Dict[str, Any],
                   rate: float) -> Tuple[Optional[str], str, List[str]]:
    """Evaluates one question declared in profile['questions'] → (color, short_summary, detail_lines)."""
    color = _eval_color(q_spec, d, fast_rec, profile, rate)
    sig, num, the = d["sig"], d["res"].get("numbers") or {}, d["the"]
    framing = profile.get("framing") or {}
    tests_cfg = (profile.get("checklist") or {}).get("tests") or {}
    short_parts: List[str] = []
    lines: List[str] = []
    blocks = q_spec.get("blocks") or []

    for blk in blocks:
        if blk == "business_overview":
            segs = _segments(d)
            main = [s for s in segs if ":StatementBusinessSegments:" in s["name"] or ":ProductOrService:" in s["name"]][:3] or segs[:3]
            parts = [f"{W.readable(s['name'].split(':')[-1])} {fmt(s['name'], s['value'])}" for s in main]
            org = sig.get("organic_revenue_growth")
            short_parts.append(
                f"Ingresos de 12 meses {fmt('revenue_ttm', sig['revenue_ttm']['value']) if 'revenue_ttm' in sig else '?'}"
                + (f"; segmentos: {', '.join(parts)}" if parts else "")
                + (f"; crecimiento propio {fmt('organic_revenue_growth', org['value'])}" if org else "")
            )
            lines += [f"- {s['name'].split(':', 1)[1]}: {fmt(s['name'], s['value'])} — {s['detail']}" for s in segs]

        elif blk == "fast_quality":
            q = fast_rec.quality if fast_rec else (d["sel"]["quality"] if d["sel"] else None)
            pillars = ", ".join(f"{k} {F.num(v, 0)}" for k, v in (fast_rec.pillars.items() if fast_rec else []) if v is not None)
            pen = [p.get("name") or p.get("id") for p in (fast_rec.penalties if fast_rec else [])]
            short_parts.append(
                f"Calidad FAST {F.num(q, 0) if q is not None else '?'}"
                + (f" (pilares: {pillars})" if pillars else "")
                + (f"; penalizaciones: {', '.join(map(str, pen))}" if pen else "; sin penalizaciones")
            )

        elif blk == "pricing_power":
            gm, gms = sig.get("gross_margin_ttm"), sig.get("gross_margin_stability_5y")
            pp = (the or {}).get("pricing_power") or {}
            if pp.get("strength"):
                short_parts.append(f"poder de fijación de precios: {pp['strength']}")
                lines.append(f"**Poder de fijación de precios ({pp['strength']}):** {pp.get('evidence_of_hikes', '')}{_ev(pp.get('evidence', []))}")
            elif gm:
                short_parts.append(
                    f"margen bruto {fmt('gross_margin_ttm', gm['value'])}"
                    + (f" (desviación 5a {fmt('gross_margin_stability_5y', gms['value'])})" if gms else "")
                )

        elif blk == "strengths":
            st = d.get("strengths") or []
            if st:
                met = [x["label"] for x in st if x["met"]]
                short_parts.append(f"fortalezas {len(met)}/{len(st)}" + (f" ({', '.join(met)})" if met else ""))
                lines += ["", f"**Fortalezas de la estrategia ({len(met)}/{len(st)})**", ""]
                for x in st:
                    icon = "🟢" if x["met"] else "⚪"
                    lines.append(f"- {icon} **{x['label']}**: {'cumple' if x['met'] else 'no cumple'}"
                                 + (f" — {x['detail']}" if x.get("detail") else ""))

        elif blk == "value_focus":
            vf = (the or {}).get("value_focus") or {}
            if isinstance(vf, dict) and vf.get("summary"):
                short_parts.append(
                    f"concentración {vf.get('product_concentration', '?')}, volumen/precio {vf.get('volume_vs_price', '?')}, "
                    f"catalizador {vf.get('internal_catalyst', '?')}"
                )
                lines += [
                    "",
                    f"**Focos cualitativos:** concentración de producto/ciclo **{vf.get('product_concentration', '?')}** · "
                    f"volumen frente a precio **{vf.get('volume_vs_price', '?')}** · "
                    f"catalizador interno **{vf.get('internal_catalyst', '?')}**. "
                    f"{vf.get('summary', '')}{_ev(vf.get('evidence', []))}",
                ]

        elif blk.startswith("thesis_field:"):
            key = blk.split(":", 1)[1]
            spec = next((f for f in framing.get("required_thesis_fields") or [] if f["key"] == key), None)
            val = (the or {}).get(key) or {}
            if spec and isinstance(val, dict) and (val.get(spec.get("text_field", "summary")) or val.get(spec.get("enum_field", ""))):
                tags = []
                if spec.get("enum_field") and val.get(spec["enum_field"]):
                    tags.append(f"**{val[spec['enum_field']]}**")
                tags += [f"{W.readable(sf)} **{val.get(sf, '?')}**" for sf in (spec.get("subfields") or {})]
                short_parts.append(f"{spec['label'].lower()}: " + ", ".join(t.replace("**", "") for t in tags))
                lines += ["", f"**{spec['label']}** ({' · '.join(tags)}): {val.get(spec.get('text_field', 'summary'), '')}"
                              f"{_ev(val.get('evidence', []))}"]

        elif blk == "fast_valuation":
            sel, ev, cap = d["sel"], sig.get("enterprise_value"), sig.get("market_cap")
            nb = num.get("base") or {}
            y = nb.get("margin") * nb.get("revenue") / ev["value"] if ev and ev["value"] and nb.get("margin") is not None else None
            short_parts.append(
                f"Valoración FAST {F.num(sel['valuation'], 0) if sel else '?'}; valor de empresa {fmt('enterprise_value', ev['value']) if ev else '?'} "
                f"(capitalización {fmt('market_cap', cap['value']) if cap else '?'} + deuda neta {fmt('net_debt', sig['net_debt']['value']) if 'net_debt' in sig else '?'})"
                + (f"; rentabilidad de caja (FCF − remuneración en acciones) / valor de empresa {F.pct(y)}" if y is not None else "")
            )

        elif blk == "no_growth_value":
            ngv = sig.get("no_growth_value_per_share")
            if ngv and ngv["value"] is not None and d["a"]["price"]:
                short_parts.append(f"al precio de hoy ({F.price(d['a']['price'])}) pagas por un negocio que, sin crecer, vale {F.price(ngv['value'])}")

        elif blk == "market_gap":
            mt = the.get("market_test") or []
            n_c, n_f = sum(m.get("verdict") == "contradice" for m in mt), sum(m.get("verdict") == "confirma" for m in mt)
            rev = sig.get("reverse_dcf_growth")
            rev_m = sig.get("reverse_dcf_maintenance_growth")
            rev_im = sig.get("reverse_dcf_implied_margin")
            belief = (the.get("market_view") or {}).get("belief", "")
            if rev and rev["value"] is not None:
                rev_txt = fmt("reverse_dcf_growth", rev["value"])
                if rev_m and rev_m["value"] is not None:
                    rev_txt += f" ({fmt('reverse_dcf_maintenance_growth', rev_m['value'])} a caja de mantenimiento)"
                lead_rev = f"El precio descuenta un crecimiento de {rev_txt} anual en 5 años."
            elif rev_im and rev_im["value"] is not None:
                lead_rev = f"Con margen de caja actual negativo o nulo, el precio descuenta alcanzar un margen FCF−SBC de {fmt('reverse_dcf_implied_margin', rev_im['value'])} en el año 5."
            else:
                lead_rev = "El precio descuenta un crecimiento de ? anual en 5 años."
            short_parts.append(
                f"{lead_rev} "
                f"{belief[:220]}{'…' if len(belief) > 220 else ''} Evidencia: {n_c} en contra y {n_f} a favor de lo que cree el mercado"
            )
            lines += [f"**Qué cree el mercado:** {belief}{_ev((the.get('market_view') or {}).get('evidence', []))}", ""]
            lines += [f"- **{m.get('verdict')}** — {m.get('claim')}: {m.get('text')}{_ev(m.get('evidence', []))}" for m in mt]
            by = num.get("reverse_by_rate") or {}
            if by and any(g is not None for g in by.values()):
                lines.append("\nCrecimiento que descuenta el precio según la tasa de descuento: "
                             + ", ".join(f"{F.pct(float(r), 0)}: {_pct(g)}" for r, g in by.items()) + ".")
            if rev_im and rev_im["value"] is not None:
                lines.append(f"\n**Margen año 5 que descuenta el precio (margen inicial negativo o cercano a cero):** "
                             f"{fmt('reverse_dcf_implied_margin', rev_im['value'])} — {rev_im['detail']}.")
            if rev_m and rev_m["value"] is not None:
                lines.append(f"\n**Crecimiento que descuenta el precio a caja de mantenimiento:** "
                             f"{fmt('reverse_dcf_maintenance_growth', rev_m['value'])} — {rev_m['detail']}.")
            r = the.get("reverse_dcf_reading") or {}
            if r:
                lines.append(f"\n{r.get('text', '')}{_ev(r.get('evidence', []))}")

        elif blk == "slowdown_verdict":
            v = the.get("verdict") or {}
            if W.has_slowdown(d, profile) and v.get("answer"):
                short_parts.append(f"Diagnóstico del frenazo: {v.get('answer', '?')}")
                lines += [f"**Diagnóstico del frenazo: {v.get('answer')}.** {v.get('why', '')}{_ev(v.get('evidence', []))}", ""]

        elif blk == "checklist":
            from src import i18n
            from src.labels import risk_level_label
            chk = _checklist(d, profile)
            tiered = _has_severity_tiers(profile)
            is_en = i18n.active_lang() == "en"
            danger_title = i18n.pick(framing, "danger_title", default=i18n.choose("Riesgo principal", "Main risk"))
            r_lvl = risk_level_label(d["risk_level"])
            if tiered:
                c_reds = [i18n.pick(tests_cfg[n], "label", default=n) for n, s in chk if s and s["color"] == "red" and tests_cfg[n].get("severity", "critical") == "critical"]
                c_ambs = [i18n.pick(tests_cfg[n], "label", default=n) for n, s in chk if s and s["color"] == "amber" and tests_cfg[n].get("severity", "critical") == "critical"]
                w_reds = [i18n.pick(tests_cfg[n], "label", default=n) for n, s in chk if s and s["color"] == "red" and tests_cfg[n].get("severity") == "warning"]
                if is_en:
                    short_parts.append(
                        f"{danger_title} {r_lvl} ({_risk_detail(d, profile)})"
                        + (f" — critical red: {', '.join(c_reds)}" if c_reds else "")
                        + (f", critical amber: {', '.join(c_ambs)}" if c_ambs else "")
                        + (f"; warnings: {', '.join(w_reds)}" if w_reds else "")
                    )
                else:
                    short_parts.append(
                        f"{danger_title} {r_lvl} ({_risk_detail(d, profile)})"
                        + (f" — críticas rojas: {', '.join(c_reds)}" if c_reds else "")
                        + (f", críticas ámbar: {', '.join(c_ambs)}" if c_ambs else "")
                        + (f"; avisos: {', '.join(w_reds)}" if w_reds else "")
                    )
            else:
                reds = [i18n.pick(tests_cfg[n], "label", default=n) for n, s in chk if s and s["color"] == "red"]
                ambers = [i18n.pick(tests_cfg[n], "label", default=n) for n, s in chk if s and s["color"] == "amber"]
                if is_en:
                    short_parts.append(
                        f"{danger_title} {r_lvl}: {len(reds)} red of {len(tests_cfg)}"
                        + (f" ({', '.join(reds)})" if reds else "")
                        + (f", amber: {', '.join(ambers)}" if ambers else "")
                    )
                else:
                    short_parts.append(
                        f"{danger_title} {r_lvl}: {len(reds)} rojas de {len(tests_cfg)}"
                        + (f" ({', '.join(reds)})" if reds else "")
                        + (f", ámbar: {', '.join(ambers)}" if ambers else "")
                    )
            danger_name = i18n.pick(framing, "danger_name", default=i18n.choose("peligro", "risk"))
            lines += [f"**{i18n.choose('Lista de comprobación', 'Checklist')} ({danger_name})**", ""]
            for name, s in chk:
                lbl = i18n.pick(tests_cfg[name], "label", default=name)
                sev = tests_cfg[name].get("severity")
                tag = (i18n.choose("[crítica] ", "[critical] ") if (tiered and sev != "warning") else (i18n.choose("[aviso] ", "[warning] ") if tiered else ""))
                as_of_lbl = i18n.choose("dato a", "as of")
                no_data_lbl = i18n.choose("sin dato", "no data")
                rule_lbl = i18n.choose("regla", "rule")
                lines.append(f"- {ICON[s['color'] if s else None]} {tag}{lbl}: "
                             + (f"{fmt(s['name'], s['value'])} — {s['detail']}" + (f" ({as_of_lbl} {s['as_of']})" if s["as_of"] else "") if s else no_data_lbl)
                             + f" · {rule_lbl}: {W.rule_text(tests_cfg[name])}")

        elif blk == "moat_disruption":
            moat = the.get("moat") or {}
            if moat:
                short_parts.append(f"Ventaja: {moat.get('type')} ({moat.get('strength')})")
                lines += ["", f"**Ventaja:** {moat.get('type')}, {moat.get('strength')}. {moat.get('why', '')}{_ev(moat.get('evidence', []))}"]
            for x in the.get("disruption") or []:
                lines.append(f"- **Disrupción — {x.get('vector')}:** {x.get('text')}{_ev(x.get('evidence', []))}")

        elif blk == "base_rates":
            br = d["res"].get("base_rates") or {}
            react = br.get("reacceleration")
            if react and react.get("share_above_10pct") is not None:
                short_parts.append(
                    f"De las empresas con su mismo frenazo ({react['bucket']}), el {F.pct(react['share_above_10pct'], 0)} volvió a crecer más del 10 % anual en 3 años"
                )
            lim = br.get("limits") or {}
            for k, label in (("growth", "crecimiento anual de 5 años"), ("margin", "cambio del margen en 5 años")):
                g = lim.get(k)
                if g:
                    fval = (lambda x: F.pts(x, 1, True)) if k == "margin" else (lambda x: F.pct(x, 1))
                    lines.append(f"- Tasa base de {label} (tramo {g['bucket']}, {g['n']} casos desde {load()['base_rates']['first_year']}): "
                                 f"p25 {fval(g['p25'])} · p50 {fval(g['p50'])} · p75 {fval(g['p75'])} · p90 {fval(g['p90'])} · p97 {fval(g['p97'])}. "
                                 f"El {F.pct(g['stopped'], 0)} de esos casos dejó de presentar informes antes de 5 años y no tiene resultado: "
                                 f"la tasa base solo mira a las que sobrevivieron (sesgo de supervivencia).")

        elif blk == "signal_explanations":
            if the.get("signal_explanations"):
                lines += ["", "**Por qué aparecen las señales (tesis)**"]
                lines += [f"- **{e.get('signal')}** ({e.get('nature')}): {e.get('explanation')}{_ev(e.get('evidence', []))}"
                          for e in the.get("signal_explanations", [])]
            if the.get("reversal_plans"):
                lines += ["", "**Planes de la empresa para revertirlo**"]
                lines += [f"- {p.get('plan')} — creíble: **{p.get('credible')}**. {p.get('why')}{_ev(p.get('evidence', []))}"
                          for p in the.get("reversal_plans", [])]

        elif blk == "management_summary":
            lead, ins, gm, gc = (sig.get(n) for n in ("leadership_auditor_events", "insider_net_open_market", "guidance_miss_share", "guidance_checked"))
            bv = sig.get("buyback_price_to_value")
            bv_lbl = "el valor prudente" if (profile.get("scenarios") or {}).get("buyback_benchmark") == "prudent" else "el valor del escenario normal"
            for item in (
                f"relevos: {lead['detail']}" if lead else None,
                f"directivos en mercado abierto {fmt('insider_net_open_market', ins['value'])}" if ins else None,
                f"recompra a {F.num(bv['value'], 2)} veces {bv_lbl}" if bv else None,
                f"guía: {gm['detail'].split(':')[0]}" if gm else ("guía: " + gc["detail"] if gc else None),
            ):
                if item:
                    short_parts.append(item)

        elif blk == "reinvestment_summary":
            gc, re_ocf, roiic = sig.get("growth_capex_to_revenue"), sig.get("reinvestment_to_ocf"), sig.get("roiic_3y")
            rq = (the or {}).get("reinvestment_quality") or {}
            bits = []
            if gc and gc["value"] is not None and gc["value"] >= 0.03:
                bits.append(f"capex de expansión {F.pct(gc['value'])} de ventas")
            if re_ocf and re_ocf["value"] is not None and re_ocf["value"] >= 0.25:
                bits.append(f"reinversión (capex + I+D) {F.pct(re_ocf['value'])} del flujo operativo")
            if roiic and roiic["value"] is not None:
                bits.append(f"retorno sobre capital nuevo (ROIIC 3a) {F.pct(roiic['value'])}")
            if bits:
                short_parts.append("; ".join(bits))
            if isinstance(rq, dict) and rq.get("summary"):
                short_parts.append(f"inversión {rq.get('verdict', '?')} (reversibilidad {rq.get('reversible', '?')})")
                lines += [
                    "",
                    f"**Inversión y reinversión del capital ({rq.get('verdict', '?')}, reversibilidad {rq.get('reversible', '?')}):** "
                    f"{rq.get('summary', '')}{_ev(rq.get('evidence', []))}",
                ]

        elif blk == "dividends_and_ownership":
            div_y, div_c, div_cuts = sig.get("dividend_yield_ttm"), sig.get("dividend_coverage_ttm"), sig.get("dividend_cuts_5y")
            sh_y, own = sig.get("shareholder_yield_ttm"), sig.get("insider_ownership_share")
            if div_y is not None:
                if div_y["value"] and div_y["value"] > 0:
                    cov_t = f", cobertura {F.num(div_c['value'], 1)}×" if div_c and div_c["value"] is not None else ""
                    cut_t = f", {int(div_cuts['value'])} recortes en 5 años" if div_cuts and div_cuts["value"] is not None else ""
                    short_parts.append(f"dividendo {F.pct(div_y['value'])}{cov_t}{cut_t}")
                else:
                    short_parts.append("no paga dividendo")
            if sh_y and sh_y["value"] is not None:
                short_parts.append(f"rentabilidad total accionista {F.pct(sh_y['value'])}")
            if own and own["value"] is not None:
                short_parts.append(f"participación declarada directivos {F.pct(own['value'])}")

        elif blk == "guidance_table":
            checks = d["res"].get("guidance") or []
            if checks:
                lines += ["", "| Periodo | Métrica | Guía (última antes del cierre) | Real | Resultado |", "|---|---|---|---|---|"]
                for g in checks:
                    unit = (lambda v: F.price(v, 2)) if g["metric"] == "eps_gaap" else (lambda v: F.usd(v))
                    per = f"FY{g['fiscal_year']}" + ("" if g["fiscal_quarter"] == 0 else f" T{g['fiscal_quarter']}")
                    lines.append(f"| {per} (cierra {g['end']}) | {'BPA GAAP' if g['metric'] == 'eps_gaap' else 'ingresos'} | "
                                 f"{unit(g['low'])} – {unit(g['high'])} ([{g['issued']}]({g['url']})) | "
                                 f"{unit(g['actual']) if g['actual'] is not None else 'aún sin dato'} | {g['result'] or '—'} |")

        elif blk == "margin_of_safety":
            mos = num.get("margin_of_safety") or {}
            if any(mos.get(k) is not None for k in ("no_growth", "bear")):
                parts_m = []
                if mos.get("no_growth") is not None:
                    parts_m.append(f"vs valor sin crecimiento {F.pct(mos['no_growth'], 0, True)}")
                if mos.get("bear") is not None:
                    parts_m.append(f"vs bajista {F.pct(mos['bear'], 0, True)}")
                short_parts.append("margen de seguridad " + ", ".join(parts_m))
                lines.append(f"**Margen de seguridad:** frente al valor sin crecimiento {_pct(mos.get('no_growth'), True)}; "
                             f"frente al escenario bajista {_pct(mos.get('bear'), True)}.")

        elif blk == "downside_summary":
            bb = num.get("bear_balance") or {}
            bear, price = d["scen"].get("bear"), d["a"]["price"]
            adj = sig.get("adjusted_to_gaap_eps")
            cust = [c for c in (sig.get("customer_max_revenue_share"), sig.get("customer_max_receivables_share"))
                    if c and c["value"] is not None and c["value"] >= 0.10]
            lits = [x for x in d["data"] if x["kind"] == "litigation"]
            fall = bear["value_mid"] / price - 1 if bear and price else None
            hold = ("aguanta sin pedir prestado ni ampliar capital" if bb.get("holds") else
                    f"le faltaría caja en {_month((bb.get('lowest') or {}).get('period_end'))}") if bb else "sin dato de balance"
            short_parts.append(f"Bajista {F.pct(fall, 0, True)} frente al precio; balance en el bajista: {hold}" if fall is not None else hold)
            short_parts.append(f"{len(lits)} litigio(s) o contingencia(s) material(es)" if lits else "sin litigios materiales en lo leído")
            if adj:
                short_parts.append(f"BPA ajustado {F.num(adj['value'], 2)} veces el oficial")
            for c in cust:
                short_parts.append(c["detail"].replace("One Customer", "un cliente"))
            if bb:
                after5 = bb.get("after_year_five")
                extra_due = f"; después del año 5: {F.usd(after5)}" if after5 else ""
                lines += [f"Caja inicial {F.usd(bb['start_cash'])}; vencimientos de 5 años {F.usd(bb['due_total'])}{extra_due} ({bb['source']}).", "",
                          "| Año | Vence | Flujo del bajista (FCF − SBC) | Caja al final |", "|---|---|---|---|"]
                lines += [f"| {_month(r['period_end'])} | {F.usd(r['due'])} | {F.usd(r['cash_flow'])} | {F.usd(r['cash'])} |"
                          for r in bb["path"]]

        elif blk == "growth_triangulation":
            tri = d["res"].get("growth_triangulation")
            if tri:
                bu = tri.get("bottom_up") or {}
                cal = tri.get("calibrated_model")
                h = tri.get("historical") or {}
                disc = tri.get("discrepancy_pts")
                hi_d = tri.get("high_discrepancy")
                d_lbl = "discrepancia alta" if hi_d else "acuerdo razonable"
                w2_5y = cal.get("cagr_5y_p50") if cal else None
                short_parts.append(
                    f"contraste de crecimiento (3 vías): abajo arriba 2a {_pct(bu.get('cagr_2y'))}, "
                    f"modelo calibrado 5a {_pct(w2_5y)}, análogos 5a {_pct(h.get('cagr_5y_p50'))} "
                    f"(discrepancia {F.pts(disc, 1)} — {d_lbl})"
                )
                lines += [
                    "", "**Contraste del crecimiento por 3 vías independientes**", "",
                    "| Vía | Horizonte | Estimación central | Banda / referencia | Nota |",
                    "|---|---|---|---|---|",
                ]
                bu_llm = bu.get("llm") or {}
                bu_rng = bu_llm.get("range_y1_y2") or {}
                bu_band = f"{_pct(bu_rng.get('low'))} a {_pct(bu_rng.get('high'))}" if bu_rng else "—"
                bu_note = f"A1 {_pct(bu.get('y1'))}, A2 {_pct(bu.get('y2'))}" + (f"; confianza {bu_llm.get('confidence')}" if bu_llm.get("confidence") else "")
                lines.append(f"| 1. Abajo arriba (ritmo, segmentos, cartera, guía) | Años 1–2 | {_pct(bu.get('cagr_2y'))} | {bu_band} | {bu_note} |")
                if cal:
                    c_band = f"P25 {_pct(cal.get('cagr_5y_p25'))} a P75 {_pct(cal.get('cagr_5y_p75'))}"
                    crv_c = " → ".join(F.pct(g, 1) for g in (cal.get("path_a1_a5") or []))
                    hl_s = f", half-life {F.num(cal['half_life_years'], 1)} a" if cal.get("half_life_years") else ""
                    c_note = (
                        f"{cal.get('archetype_label', cal.get('archetype'))} ({cal.get('size_bucket', '?')}): "
                        f"2a {_pct(cal.get('cagr_2y'))}{hl_s}; A1→A5: {crv_c or '—'}"
                    )
                    lines.append(f"| 2. Modelo general calibrado (PIB + pares + reinversión) | 2a / 5a | {_pct(cal.get('cagr_5y_p50'))} | {c_band} | {c_note} |")
                    if cal.get("margin_5y_p50") is not None:
                        m_band = f"P25 {_pct(cal.get('margin_5y_p25'))} a P75 {_pct(cal.get('margin_5y_p75'))}"
                        m_bits = [f"hoy {_pct(cal.get('fcf_sbc_margin_now'))}"]
                        if cal.get("maintenance_fcf_sbc_margin") is not None:
                            m_bits.append(f"mantenimiento {_pct(cal.get('maintenance_fcf_sbc_margin'))}")
                        if cal.get("margin_terminal") is not None:
                            m_bits.append(f"terminal A10 {_pct(cal.get('margin_terminal'))}")
                        lines.append(f"| 2b. Margen FCF−SBC calibrado (arquetipo + mantenimiento) | Año 5 / A10 | {_pct(cal.get('margin_5y_p50'))} | {m_band} | {' · '.join(m_bits)} |")
                if h:
                    h_band = f"P25 {_pct(h.get('cagr_5y_p25'))} a P75 {_pct(h.get('cagr_5y_p75'))}"
                    crv = " → ".join(F.pct(g, 1) for g in (h.get("curve5") or []))
                    lines.append(f"| 3. Histórica (análogos sector + fase, Python) | 5 años | {_pct(h.get('cagr_5y_p50'))} | {h_band} | curva A1→A5: {crv or '—'} |")
                if "discrepancy_2y_pts" in tri or "discrepancy_5y_pts" in tri:
                    lines.append(
                        f"\n**Discrepancia por horizonte:** 2 años {F.pts(tri.get('discrepancy_2y_pts'), 1)} · "
                        f"5 años {F.pts(tri.get('discrepancy_5y_pts'), 1)} "
                        f"(máxima {F.pts(disc, 1)} — {'⚠️ discrepancia alta ≥ 8 pts: mayor incertidumbre' if hi_d else 'acuerdo razonable < 8 pts'})."
                    )
                else:
                    lines.append(f"\n**Discrepancia entre vías:** {F.pts(disc, 1)} ({'⚠️ discrepancia alta ≥ 8 pts: mayor incertidumbre' if hi_d else 'acuerdo razonable < 8 pts'}).")
                for sym in tri.get("symptoms") or []:
                    lines.append(f"- **Síntoma de posible ruptura ({sym['direction']}):** {sym['text']}")
                gs = (the or {}).get("growth_synthesis") or {}
                if isinstance(gs, dict) and gs.get("resolution"):
                    lines.append(f"\n**Síntesis elegida (vía principal: {gs.get('primary_way', '?')}):** {gs.get('resolution')}{_ev(gs.get('evidence', []))}")

        elif blk == "scenarios_summary":
            sc = num.get("scenarios") or {}
            sens = num.get("sensitivity") or []
            drivers = load()["valuation"]["sensitivity_drivers"]
            top = next((s for s in sens if s["variable"] in drivers), None)
            coh = num.get("coherence") or {}
            dates = d["res"].get("dates") or []
            short_parts.append(
                f"Rentabilidad anual implícita: bajista {_pct((sc.get('bear') or {}).get('implied_return'))}, "
                f"normal {_pct((sc.get('base') or {}).get('implied_return'))}, alcista {_pct((sc.get('bull') or {}).get('implied_return'))}"
                + (f"; lo que más mueve el valor: {VAR[top['variable']]} (±{F.pts(top['step'], 0)} → ±{F.pct(top['effect'], 0)})" if top else "")
                + (f"; aviso de coherencia en: {', '.join(SCEN[k] for k in coh['warnings'])}" if coh.get("warnings") else "")
                + (f"; próxima fecha: {dates[0]['date']} {dates[0]['event']}" if dates else "")
            )

        elif blk == "sensitivity":
            sens = num.get("sensitivity") or []
            if sens:
                lines += ["**Sensibilidad del escenario normal** (cada supuesto por separado; «de qué depende» compara solo crecimiento y margen, "
                          "porque las dos tasas son iguales para todas las empresas)", "",
                          "| Supuesto | Paso | Valor si baja | Valor si sube | Efecto máximo |", "|---|---|---|---|---|"]
                lines += [f"| {VAR[s['variable']]} | ±{F.pts(s['step'], 0)} | {F.price(s['down'], 0)} | {F.price(s['up'], 0)} | ±{F.pct(s['effect'], 0)} |"
                          for s in sens]

        elif blk == "coherence":
            sc, coh = num.get("scenarios") or {}, num.get("coherence") or {}
            if coh:
                h = coh.get("historical_sales_to_capital")
                lines += ["", "**Coherencia del DCF** (ingresos ganados por cada dólar reinvertido)", ""]
                if not coh.get("measurable"):
                    lines.append(f"- No medible: la empresa reinvierte en neto el {_pct(coh.get('reinvestment_rate'))} de sus ingresos (media de 3 años), "
                                 f"por debajo del {_pct(coh.get('min_reinvestment_rate'))} que hace falta para que la cifra signifique algo. "
                                 "No se puede comprobar si el crecimiento de los escenarios exige más inversión.")
                else:
                    lines.append(f"- Histórico de 3 años: {F.price(h, 2)} de ingresos por dólar reinvertido (reinversión {_pct(coh.get('reinvestment_rate'))} de los ingresos).")
                    lines += [f"- {SCEN[k]}: {F.price(sc[k]['sales_to_capital'], 2)} por dólar"
                              + (f" ⚠️ crece casi «gratis»: más del {F.num(coh['limit_ratio'], 0)} × lo histórico" if k in coh.get("warnings", []) else "")
                              for k in ("bear", "base", "bull") if sc.get(k, {}).get("sales_to_capital") is not None]
            coh_tbl = d["res"].get("coherence_table") or []
            if coh_tbl:
                lines += ["", "**Cuadro de coherencia entre estimaciones**", "", "| Comprobación | Estado | Detalle |", "|---|---|---|"]
                lines += [f"| {r['check']} | {r['status']} | {r['detail']} |" for r in coh_tbl]
            mfcf = sig.get("maintenance_fcf_margin_ttm")
            if mfcf and mfcf["value"] is not None:
                lines += ["", f"**Margen de caja de mantenimiento (informativo, capex ≤ amortización):** {F.pct(mfcf['value'])} — {mfcf['detail']}"]

        elif blk == "guidance_contrast":
            gc = num.get("guidance_contrast")
            if gc:
                g = gc["guidance"]
                lines += ["", f"**BPA del primer año frente a la guía:** guía de BPA GAAP de FY{g['fiscal_year']} (cierra {g['end']}): "
                          f"{F.num(g['low'], 2)} – {F.price(g['high'], 2)}; BPA del año 1 de la proyección (cierra {gc['year1_end']}): "
                          + ", ".join(f"{SCEN[k]} {F.price(v, 2)}" for k, v in gc["eps"].items() if v is not None) + "."]

        elif blk == "projections":
            for k in ("bear", "base", "bull"):
                r = d["proj"].get(k) or []
                if r:
                    lines += ["", f"**Proyección año a año — {SCEN[k]}**", "",
                              "| Año (cierre) | Crecimiento | Ingresos | Margen FCF−SBC | Flujo | Margen neto | Acciones | BPA |", "|---|---|---|---|---|---|---|---|"]
                    lines += [f"| {_month(x['period_end'])} | {F.pct(x['growth'])} | {F.usd(x['revenue'])} | {F.pct(x['fcf_margin'])} | {F.usd(x['cash_flow'])} | "
                              f"{_pct(x['net_margin'])} | {F.millions(x['shares'], 1)} | {F.price(x['eps'], 2)} |" if x["eps"] is not None else
                              f"| {_month(x['period_end'])} | {F.pct(x['growth'])} | {F.usd(x['revenue'])} | {F.pct(x['fcf_margin'])} | {F.usd(x['cash_flow'])} | — | — | — |"
                              for x in r]
            nb = num.get("base") or {}
            if nb:
                bounds = load()["valuation"]["share_change_bounds"]
                lines.append(f"\nBPA: margen neto = margen de caja del escenario {_pts(nb['net_margin_gap'], True)} (mediana de 3 años de la diferencia); "
                             f"acciones {F.pct(nb['share_change'], 1, True)} al año (ritmo de 3 años con tope {F.pct(bounds[0], 0)} a {F.pct(bounds[1], 0)})."
                             if nb.get("net_margin_gap") is not None else "\nBPA: sin la diferencia histórica entre margen neto y de caja.")

        elif blk == "smell_test":
            st = num.get("smell_test")
            if st:
                st_lbl = "supuestos confirmados sin cambios" if st.get("keep", True) else "supuestos corregidos tras revisar los números calculados"
                lines += ["", f"**Prueba de olfato ({st_lbl}):** {st.get('assessment', '')}{_ev(st.get('evidence', []))}"]
                if not st.get("keep", True):
                    for k in ("bear", "base", "bull"):
                        adj = (st.get("adjustments") or {}).get(k) or {}
                        if any(adj.get(f) is not None for f in ("year1_growth", "recovery_growth", "half_life_years", "revenue_growth", "fcf_margin", "terminal_growth")):
                            lines.append(f"- Ajuste {SCEN[k].lower()}: {adj.get('why', '')}{_ev(adj.get('evidence', []))}")

        elif blk == "future_dates":
            dates = d["res"].get("dates") or []
            if dates:
                lines += ["", "**Fechas que pueden mover el precio** (de lo leído)", ""]
                lines += [f"- {x['date']}: {x['event']} — «{x['quote']}»" for x in dates]

        elif blk == "base_rate_flags":
            pct = num.get("base_rate_percentiles") or {}
            flagged = [(k, v) for k, vs in pct.items() for v in vs]
            if flagged:
                lines += ["", "**Supuestos por encima de las tasas base**"]
                for k, (var, p, level) in flagged:
                    j = ((the.get("base_rate_justification") or {}).get(k) or {})
                    lines.append(f"- {SCEN[k]}, {VAR.get(var, var)}: percentil {F.num(p * 100, 0)} ({'rechazado' if level == 'reject' else 'justificado'}). "
                                 f"{j.get('text', '')}{_ev(j.get('evidence', []))}")

        elif blk == "rules_milestones":
            inv = [r for r in d["rules"] if r["kind"] == "invalidation"]
            ms_auto = [r for r in d["rules"] if r["kind"] == "confirm" and r["source"] == "python"]
            ms_the = [r for r in d["rules"] if r["kind"] == "confirm" and r["source"] != "python"]
            sp = {k: [r for r in d["rules"] if r["kind"] == k] for k in ("bear", "base", "bull")}
            trig = [r for r in inv if r["status"] == "TRIGGERED"]
            missed = [r for r in ms_auto + ms_the if r["status"] == "MISSED"]
            share = {k: sum(r["status"] == "TRIGGERED" for r in v) / len(v) for k, v in sp.items() if v}
            best = max(share.values(), default=0)
            top = [k for k, v in share.items() if v == best]
            heading = top[0] if best > 0 and len(top) == 1 else None
            ms_txt = f"; {len(ms_auto) + len(ms_the)} hitos de confirmación ({len(missed)} vencidos)" if (ms_auto or ms_the) else ""
            short_parts.append(
                f"{len(inv)} criterios de invalidación ({len(trig)} activados){ms_txt}; señales por escenario: "
                + ", ".join(f"{SCEN[k].lower()} {sum(r['status'] == 'TRIGGERED' for r in v)}/{len(v)}" for k, v in sp.items() if v)
                + (f" → va hacia el {SCEN[heading].lower()}" if heading else " → sin dirección clara")
                + ". `honey_money deep check` lo recalcula"
            )
            if ms_auto:
                lines += ["", "**Hitos de confirmación del escenario normal (Python)**"]
                lines += [f"- {r['description']} (límite {r['deadline'] or '—'}; hoy: **{_MS_STATUS.get(r['status'], r['status'] or 'sin comprobar')}**)"
                          + (f" — {r['rationale']}" if r["rationale"] else "") for r in ms_auto]
            if ms_the:
                lines += ["", "**Hitos de confirmación del motor de la tesis**"]
                for r in ms_the:
                    ev = json.loads(r["evidence"]) if r["evidence"] else []
                    lines.append(f"- `{r['metric']} {r['operator']} {r['threshold']:g}` ({r['periods']} trimestres, límite {r['deadline'] or '—'}) — "
                                 f"{r['description']} (hoy: **{_MS_STATUS.get(r['status'], r['status'] or 'sin comprobar')}**)"
                                 + (f". Conexión con el normal: {r['rationale']}" if r["rationale"] else "") + _ev(ev))
            for title, rs in [("Criterios de invalidación", inv)] + [(f"Señales del escenario {SCEN[k].lower()}", v) for k, v in sp.items()]:
                if rs:
                    lines += ["", f"**{title}**"]
                    lines += [f"- `{r['metric']} {r['operator']} {r['threshold']:g}` durante {r['periods']} trimestres — {r['description']} "
                              f"(hoy: {r['status'] or 'sin comprobar'})" for r in rs]
            disc = num.get("discarded_milestones") or []
            if disc:
                lines += ["", "**Hitos descartados por cumplirse ya con el ritmo actual**"]
                lines += [f"- {x}" for x in disc]

        elif blk == "alternatives":
            w = num.get("weighted_return")
            comp = num.get("comparison") or {}
            mos = num.get("margin_of_safety") or {}
            pos, n = d["rank"]
            mos_txt = ""
            if "margin_of_safety" in (profile.get("primary_metrics") or []):
                mos_txt = (f"; margen de seguridad {_pct(mos.get('weighted'), True)} frente al valor ponderado "
                           f"({_pct(mos.get('no_growth'), True)} frente al valor sin crecimiento)")
            short_parts.append(
                (f"Rentabilidad anual implícita ponderada {_pct(w)} frente a una tasa exigida del {_pct((num.get('policy') or {}).get('discount_rate'))}"
                 + mos_txt
                 + (f"; puesto {pos}.º de {n} entre las analizadas en el mismo corte" if pos else "")
                 + f"; asimetría {F.pct(comp.get('asymmetry', 0), 0, True)}; valor ponderado {F.price(comp.get('weighted_value', 0), 0)} "
                 f"({F.pct(comp.get('weighted_change', 0), 0, True)})") if num else "Sin escenarios"
            )

        elif blk == "signals":
            for n in q_spec.get("signals") or []:
                if n.endswith(":*") or n not in sig:
                    continue
                s = sig[n]
                lines.append(f"- {n}: {fmt(n, s['value'])} — {s['detail']}")

        elif blk == "data":
            for kind in q_spec.get("data_kinds") or []:
                label = _DATA_LABELS.get(kind, kind)
                for x in (x for x in d["data"] if x["kind"] == kind):
                    lines.append(f"- **{label}** ([{x['form']} {x['section']} {x['filed_at']}]({x['url']})): {_fields(x)} — «{x['quote']}»")

    short = ("; ".join(p for p in short_parts if p).rstrip(".") + ".") if short_parts else "Sin datos."
    return color, short, lines


def extra_detail_lines(q_spec: Dict[str, Any], d: Dict[str, Any], include_scenario_table: bool = True) -> List[str]:
    """Detail-only evidence blocks (thesis summary, news, antithesis, scenario narratives) declared in q_spec['blocks']."""
    the, anti, price = d["the"], d["anti"], d["a"]["price"]
    framing = (d.get("profile") or default_profile()).get("framing") or {}
    blocks = q_spec.get("blocks") or []
    out: List[str] = []
    for blk in blocks:
        if blk == "thesis_summary" and the:
            out += ["", "**Tesis del analista**", "", the.get("summary", "")]
        elif blk == "news" and d["news"]:
            n = d["news"]
            out += ["", f"**Prensa del último año** (contexto; tono {n.get('overall', '?')} en {len(n.get('headlines', {}))} titulares)",
                    "", n.get("summary", "")]
            for t in n.get("themes", []):
                heads = "; ".join(f"{h['date']} {h['headline']}" for h in (n["headlines"].get(x) for x in t.get("headlines", [])) if h)
                out.append(f"- **{t.get('theme')}** ({t.get('tone')}): {t.get('text', '')} — {heads}")
        elif blk == "antithesis" and anti:
            case_key = framing.get("danger_case_key", "value_trap_case")
            from src import i18n
            case_lbl = i18n.pick(framing, "danger_case_label", default=i18n.choose("El caso del peligro principal", "The main danger case"))
            vt = anti.get(case_key) or anti.get("value_trap_case") or {}
            out += ["", "**Antítesis (pre-mortem)**", "", anti.get("premortem", ""),
                    f"\n**{case_lbl}:** {vt.get('argument', '')}{_ev(vt.get('evidence', []))}\n"]
            for o in anti.get("objections", []):
                obj_txt = o.get("objection") or o.get("claim") or o.get("text") or ""
                out.append(f"- {'**[material]** ' if o.get('material') else ''}{obj_txt} → **{o.get('resolution')}**: "
                           f"{o.get('response')}{_ev(o.get('evidence', []))}")
            adj = anti.get("bear_adjustment") or {}
            if any(adj.get(k) is not None for k in ("year1_growth", "half_life_years", "revenue_growth", "fcf_margin")):
                g_adj = adj.get("year1_growth") if adj.get("year1_growth") is not None else adj.get("revenue_growth")
                hl_adj = f", vida media {F.num(adj['half_life_years'], 1)} años" if adj.get("half_life_years") is not None else ""
                out.append(f"\n**Ajuste del escenario bajista:** crecimiento {F.pct(g_adj) if g_adj is not None else '—'}{hl_adj}, "
                           f"margen {F.pct(adj.get('fcf_margin')) if adj.get('fcf_margin') is not None else '—'}. "
                           f"{adj.get('why', '')}{_ev(adj.get('evidence', []))}")
        elif blk == "scenarios_table":
            if include_scenario_table:
                tbl = _scenario_table(d)
                if tbl:
                    out += ["", "**Escenarios**", ""] + tbl
            for k in ("bear", "base", "bull"):
                s = (the.get("scenarios") or {}).get(k, {})
                if s:
                    out.append(f"- **{SCEN[k]}:** {s.get('narrative', '')}{_ev(s.get('evidence', []))}")
            b, bear = the.get("bear_vs_price") or {}, ((d["res"].get("numbers") or {}).get("scenarios") or {}).get("bear") or {}
            own = (the.get("scenarios") or {}).get("bear") or {}
            same = bear and abs(float(own.get("fcf_margin", 1e9)) - bear["fcf_margin"]) < 1e-9
            if b.get("text") and same and "bear" in d["scen"] and d["scen"]["bear"]["value_mid"] > price:
                out.append(f"\n**Por qué el bajista vale más que el precio:** {b['text']}{_ev(b.get('evidence', []))}")
            base_sc = d["scen"].get("base")
            prob_basis = (d["res"].get("numbers") or {}).get("probability_basis") or (base_sc["probability_basis"] if base_sc is not None else None)
            if prob_basis:
                out.append(f"\n**Probabilidades aplicadas (Python):** {prob_basis}.")
            pp = the.get("probabilities_proposed") or {}
            if pp:
                out.append(f"\nProbabilidades que propone el LLM (solo informativas; se usan las calculadas por Python): bajista {pp.get('bear')}, "
                           f"normal {pp.get('base')}, alcista {pp.get('bull')}. {pp.get('basis', '')}")
    return out


def fast_record(d, fast):
    try:
        return fast.get(d["a"]["cik"])
    except KeyError:
        return None


def answers(d, fast, profile: Optional[Dict[str, Any]] = None):
    """[(color, Python's one-line data, evidence lines)] of every question in the strategy profile."""
    prof = profile or d.get("profile") or default_profile()
    pol = (d["res"].get("numbers") or {}).get("policy") or {}
    rate = float(pol.get("discount_rate") or prof["scenarios"]["discount_rate"])
    frec = fast_record(d, fast)
    return [_eval_question(q, d, frec, prof, rate) for q in prof["questions"]]


def _analysis_data(conn, a, profile, evidence):
    if a["mode"] == "mechanical":
        return []
    sql = ("SELECT x.*, d.form, d.section, d.filed_at, d.url FROM datum x JOIN document d ON d.id=x.document_id "
           "WHERE x.verified=1 AND d.cik=? AND d.filed_at<=? ")
    if evidence is not None:
        clause = "AND x.id IN (SELECT value FROM json_each(?))"
        arg = json.dumps(evidence["data"])
    else:
        clause = "AND x.questionnaire_version=?"
        with i18n.language_context("es"):
            # Historic analyses predate per-analysis evidence IDs and used questionnaire 2.
            arg = "2" + reading_version(profile).lstrip("0123456789")
    return conn.execute(sql + clause + " ORDER BY x.kind, d.filed_at", (a["cik"], a["cutoff"], arg)).fetchall()


def _unconfirmed(conn, d):
    """Recheck citations at display time without rewriting past analyses: every F/D identifier of the
    thesis, antithesis, smell test, assumptions, rules and narrative, also those written only in prose.
    A sheet with an evidence inventory also rejects references outside the evidence of its own run."""
    from src.deep import trace as T

    a = d["a"]
    try:
        aid = int(a["id"])
    except (KeyError, IndexError, TypeError):
        aid = None
    trees = [d.get("the") or {}, d.get("anti") or {}, {k: (r["template"] or "") for k, r in d["narrative"].items()}]
    if aid is not None:
        src = T._sources(conn, aid)
        trees += [src.get(k) for k in ("smell_test", "assumptions", "rules", "result.growth_triangulation") if src.get(k)]
    refs = {r for tree in trees for r in T.refs_in(tree) if r[0] in "FD"}
    evidence = (d.get("res") or {}).get("evidence")
    pending = []
    for ref in sorted(refs):
        if T.check_document_ref(conn, a, ref, evidence):
            pending.append(ref)
    return sorted(pending)


def _invalid(d) -> List[str]:
    out = []
    perm = d.get("permission") or {}
    if perm.get("blocks_entry"):
        from src.deep import permission as P
        causes = " · ".join(perm.get("causes") or [])
        out.append(i18n.choose(f"> ⛔ Sin permiso de nueva entrada ni ampliación ({P.label(perm['status'])}). {causes} {perm.get('retry') or ''}".rstrip(),
                               f"> ⛔ No permission for new entries or add-ons ({P.label(perm['status'])}). {causes} {perm.get('retry') or ''}".rstrip()))
    if d.get("unconfirmed"):
        refs = ", ".join(d["unconfirmed"])
        out.append(i18n.choose(f"Revisar las citas {refs}. La comprobación actual no confirma el dato o su fuente.",
                               f"Review citations {refs}. The current check cannot confirm the data or its source."))
    evidence = d["res"].get("evidence")
    if evidence is not None and not evidence["facts"] and not evidence["data"]:
        out.append(i18n.choose(
            "Sin evidencia documental verificada. Las señales numéricas no permiten confirmar la tesis cualitativa.",
            "No verified document evidence. Numerical signals alone cannot confirm the qualitative thesis."))
    elif evidence is not None and evidence.get("missing"):
        missing = ", ".join(evidence["missing"])
        out.append(i18n.choose(f"Lectura incompleta. Falta evidencia de {missing}.",
                               f"Incomplete reading. Missing evidence from {missing}."))
    elif evidence is None and d["a"]["mode"] == "llm" and d.get("the") and not any(
        re.fullmatch(r"[FD]\d+", e) for obj in (d["the"], d["anti"]) for e in _all_ev(obj)
    ):
        out.append(i18n.choose("La tesis y la antítesis guardadas no citan hechos ni datos documentales.",
                               "The saved thesis and counterargument cite no document facts or data."))
    for k, label in (("thesis", "tesis"), ("antithesis", "antítesis")):
        if k in d["args"] and not d["args"][k]["valid"]:
            out.append(f"> ⚠️ La {label} no pasó el validador: {'; '.join(json.loads(d['args'][k]['errors']))}")
    if d["narrative"] and not all(r["valid"] for r in d["narrative"].values()):
        out.append("> ⚠️ El texto redactado no pasó el validador.")
    return out


def cited_row(conn, analysis, ref):
    table = "fact" if ref[0] == "F" else "datum"
    return conn.execute(
        f"SELECT x.*, d.form, d.section, d.filed_at, d.url FROM {table} x JOIN document d ON d.id=x.document_id "
        "WHERE x.id=? AND x.verified=1 AND d.cik=? AND d.filed_at<=?",
        (int(ref[1:]), analysis["cik"], analysis["cutoff"])).fetchone()


def _cite(conn: sqlite3.Connection, analysis):
    """{F<n>} or {D<n>} → a link to its document."""
    def one(k: str) -> str:
        r = cited_row(conn, analysis, k)
        return f"([{r['form']}, {_month(r['filed_at'])}]({r['url']}))" if r else f"[{k}?]"
    return one


def texts(conn: sqlite3.Connection, d, fast) -> Dict[str, str]:
    """The narrative of the analysis filled with today's values (the rank among the analysed companies
    can change); the filled text is stored next to its template."""
    if not d["narrative"]:
        return {}
    vals = W.values(conn, d, fast_record(d, fast), profile=d.get("profile"))
    cite = _cite(conn, d["a"])
    out = {part: W.fill(r["template"], vals, cite) for part, r in d["narrative"].items()}
    for part, text in out.items():
        conn.execute("UPDATE narrative SET text=? WHERE analysis_id=? AND part=?", (text, d["a"]["id"], part))
    return out


def _icon(q_spec: Dict[str, Any], color: Optional[str]) -> str:
    return "" if not q_spec.get("colored", True) else ICON[color] + " "


def _headline_of(d, text: Dict[str, str]) -> str:
    return text.get("headline") or (d["the"].get("verdict") or {}).get("headline") or "*(texto pendiente)*"


def _intro_of(d, text: Dict[str, str]) -> str:
    return text.get("intro") or ""


def _tracking_lines(d) -> List[str]:
    rev = d.get("review")
    if not rev:
        return ["", "## Seguimiento", "", "Sin revisiones todavía (`honey_money deep check`)."]
    pd = json.loads(rev["path_detail"]) if rev["path_detail"] else {}
    sc = pd.get("strategy_check") or {}
    mode_txt = ("revisión por empresa y precio (informes nuevos)" if sc.get("review_mode") == "empresa_y_precio"
                else "revisión en dos capas (informes nuevos)" if sc.get("review_mode") == "dos_capas"
                else "actualización de precio (sin informes nuevos)" if sc.get("review_mode") == "solo_precio" else "")
    st_txt = ""
    if sc.get("strengths_now"):
        st_txt = (f" · fortalezas {sc['strengths_orig']} → **{sc['strengths_now']}**"
                  if sc.get("strengths_orig") and sc["strengths_orig"] != sc["strengths_now"]
                  else f" · fortalezas **{sc['strengths_now']}**")
    crit_txt = ""
    if sc.get("new_critical_reds"):
        crit_txt = f" · nuevas críticas en rojo: **{', '.join(sc['new_critical_reds'])}**"
    L = [
        "", "## Seguimiento", "",
        f"Última revisión ({rev['cutoff']}" + (f", {mode_txt}" if mode_txt else "") + f"): estado **{thesis_state_word(rev['thesis_state'])}** · "
        f"alerta **nivel {rev['alert_level']} ({rev['alert_label']})** (causa: {rev['alert_cause']}).  ",
        f"Precio {F.price(rev['price'])} (a {rev['price_as_of'] or rev['cutoff']}) · "
        f"rentabilidad implícita recalculada **{F.pct(rev['implied_return']) if rev['implied_return'] is not None else 'sin dato'}** · "
        f"camino: {pd.get('note', 'sin dato')}{st_txt}{crit_txt}.",
    ]
    if rev["text"]:
        L += ["", rev["text"]]
    return L


def fast_rank_caption(selection: Optional[sqlite3.Row]) -> str:
    rank = selection["rank"] if selection else None
    return f"Puesto {rank} en FAST" if rank else "Fuera de la selección de FAST (en seguimiento)"


def summary(d, fast, detail_link: str, text: Dict[str, str]) -> str:
    a, sel, prof = d["a"], d["sel"], d["profile"]
    qs = prof["questions"]
    framing = prof.get("framing") or {}
    st_line = _strengths_line(d)
    num = d["res"].get("numbers") or {}
    comp = num.get("comparison") or {}
    asym_line = ""
    if "asymmetry" in (prof.get("primary_metrics") or []) and comp.get("asymmetry") is not None:
        asym_line = (
            f"**Asimetría:** {F.pct(comp['asymmetry'], 0, True)} "
            f"(media normal/alcista {F.pct(comp.get('base_bull_mean_change'), 0, True)} frente a bajista {F.pct(comp.get('bear_change'), 0, True)}"
            + (f"; rent. ponderada {F.pct(num.get('weighted_return'))}" if num.get("weighted_return") is not None else "")
            + ")."
        )
    extra_hdr = "".join(f"  \n{x}" for x in (st_line, asym_line) if x)
    L = [f"# {a['ticker']} — {a['name']}",
         f"Corte {a['cutoff']} · {fast.strategy_id} {fast.strategy_version} · "
         f"{fast_rank_caption(sel)} · precio {F.price(a['price'])}\n",
         f"**Tesis:** {_headline_of(d, text)}  ",
         f"**{i18n.pick(framing, 'danger_title', default=i18n.choose('Riesgo principal', 'Main risk'))}: {d['risk_level']}** ({_risk_detail(d, prof)})."
         + (f"{extra_hdr}\n" if extra_hdr else "\n")]
    L += _invalid(d)
    ans = answers(d, fast, prof)
    for pos, (q, (color, short, _)) in enumerate(zip(qs, ans), start=1):
        if pos == 1:
            q_txt = _intro_of(d, text) or short
        else:
            q_txt = text.get(f"q{pos}", short)
        L.append(f"{pos}. {_icon(q, color)}**{q['title']}** {q_txt}")
    tbl = _scenario_table(d)
    if tbl:
        L += ["", "## Escenarios", ""] + tbl
    L += _tracking_lines(d)
    L += [""] + _invalid(d)
    L.append(f"\nDetalle por pregunta, con toda la evidencia: [{detail_link}]({detail_link})\n\n{DISCLAIMER}")
    return "\n".join(L) + "\n"


def detail(conn, d, fast, text: Dict[str, str]) -> str:
    a, the, anti, prof = d["a"], d["the"], d["anti"], d["profile"]
    qs = prof["questions"]
    framing = prof.get("framing") or {}
    st_line = _strengths_line(d)
    L = [f"# {a['ticker']} — detalle del análisis (corte {a['cutoff']})\n",
         f"Análisis {a['id']} · configuración {a['deep_config_version']} · código {str(a['code_commit'])[:8]} · huella de entradas {a['inputs_key']}\n"]
    L += _invalid(d)
    L += [f"**Tesis:** {_headline_of(d, text)}  ",
          f"**{i18n.pick(framing, 'danger_title', default=i18n.choose('Riesgo principal', 'Main risk'))}: {d['risk_level']}** ({_risk_detail(d, prof)})."
          + (f"  \n{st_line}\n" if st_line else "\n")]
    intro = _intro_of(d, text)
    for pos, (q, (color, short, lines)) in enumerate(zip(qs, answers(d, fast, prof)), start=1):
        L += [f"\n## {pos}. {_icon(q, color)}{q['title']}\n"]
        if pos == 1 and intro:
            L += [intro, ""]
        elif pos >= 2 and text.get(f"q{pos}"):
            L += [text[f"q{pos}"], ""]
        L += [f"**Datos (Python):** {short}", ""] + lines + extra_detail_lines(q, d, include_scenario_table=True)
    offs = d["res"].get("one_offs") or {}
    if offs.get("items"):
        L += ["", "## Extraordinarios quitados del margen de partida", ""]
        L += [f"- {i['concept']}: {F.usd(i.get('cash', i['amount']), 0, True)} pagados en caja al margen ({i['months']} meses a {i['end']}, "
              f"[{i['form']}]({i['url']})) — «{i['quote']}»"
              for i in offs["items"]]
    if offs.get("sensitivity"):
        L += ["", "## Extraordinarios sin pago en caja comprobado (sensibilidad, ajuste cero)", ""]
        L += [f"- {i['concept']}: {F.usd(i['amount'], 0, True)} ({i['cash_basis']}; [{i['form']}]({i['url']})) — «{i['quote']}»"
              for i in offs["sensitivity"]]
    L.append("\n## Evidencia citada\n")
    narr = " ".join(r["template"] or "" for r in d["narrative"].values())
    cited = {e for blob in (the, anti) for e in _all_ev(blob)} | {m.group(1) for m in W.MARKER.finditer(narr) if m.group(1)[0] in "FD" and "." not in m.group(1)}
    for e in sorted(cited, key=lambda x: (x[0], int(x[1:]) if x[1:].isdigit() else 0)):
        if e[0] in "FD" and e[1:].isdigit():
            f = cited_row(conn, a, e)
            if f:
                what = f["statement"] if e[0] == "F" else f"{f['kind']}: {_fields(f)}"
                L.append(f"- **{e}** [{f['form']} {f['section']}, {f['filed_at']}]({f['url']}): {what} — «{f['quote']}»")
        elif e.startswith("S:") and e[2:] in d["sig"]:
            s = d["sig"][e[2:]]
            L.append(f"- **{e}** = {fmt(s['name'], s['value'])} — {s['detail']}")
    L += _tracking_lines(d)
    L.append("\n" + DISCLAIMER)
    return "\n".join(L) + "\n"


def write(conn: sqlite3.Connection, aid: int, fast) -> Path:
    from src.deep import html_report

    d = _load(conn, aid)
    text = texts(conn, d, fast)
    folder = settings.DATA_DIR / "deep" / fast.run_dir.name
    ticker = d["a"]["ticker"]
    (folder / "detalle").mkdir(parents=True, exist_ok=True)
    (folder / "detalle" / f"{ticker}.md").write_text(detail(conn, d, fast, text), encoding="utf-8")
    out = folder / f"{ticker}.md"
    out.write_text(summary(d, fast, f"detalle/{ticker}.md", text), encoding="utf-8")
    html_report.write(conn, aid, fast, d, text)
    html_report.write_index(conn, fast)
    return out


def _all_ev(node: Any):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "evidence" and isinstance(v, list):
                yield from (str(x) for x in v)
            else:
                yield from _all_ev(v)
    elif isinstance(node, list):
        for v in node:
            yield from _all_ev(v)
