"""The text of the page: the model writes it, Python puts the numbers.

Questions, titles, signal/result/data bindings, danger framing and per-question writing hints all
come from the active strategy's DEEP profile in config/deep_strategies/<strategy>.json.
"""
import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.db import upsert
from src.deep import base_rates as BR
from src.deep import fmt as F
from src.deep.argue import ask_valid
from src.deep.config import default_profile, load, prompt, strategy_profile

MARKER = re.compile(r"\{((?:S:|R:)[^{}]+|[FD]\d+(?:\.[a-z_]+)?)\}")
MONTHS_ES = "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre"
ALLOWED = [
    r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b",                                  # ISO dates
    rf"\b\d{{1,2}} de (?:{MONTHS_ES})(?: de (?:19|20)\d{{2}})?",           # 29 de enero (de 2027)
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s+(?:19|20)\d{2})?\b",
    r"\b(?:ene|feb|mar|abr|may|jun|jul|ago|sep|oct|nov|dic)-(?:19|20)\d{2}\b",
    r"\bFY ?(?:19|20)\d{2}\b", r"\b(?:19|20)\d{2}\b",                     # years
    r"\b(?:10-K|10-Q|8-K|13D|13G|Item\s+1A|1A|Form 4|S-1|20-F)\b",        # documents
    r"\bT[1-4]\b", r"\bQ[1-4]\b",                                         # quarters
    r"\bYear\s+[1-5]\b", r"\bY[1-5]\b",                                   # forecast year labels
    r"\b[A-Z][A-Za-z]{0,3}\d{1,4}[A-Za-z]?\b",                            # product/model codes (H200, GB300, A100, RTX50)
]
DIGIT = re.compile(r"\d")
SENTENCE = re.compile(r"[.!?…](?=\s+[«\"(¿¡]?[A-ZÁÉÍÓÚÑ0-9{]|\s*$)")
SCEN = {"bear": "bajista", "base": "normal", "bull": "alcista"}


def _resolve_profile(d: Optional[Dict[str, Any]] = None, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if profile is not None:
        return profile
    if d:
        if d.get("profile"):
            return d["profile"]
        a = d.get("a")
        if a is not None and "strategy_id" in a.keys() and a["strategy_id"]:
            return strategy_profile(a["strategy_id"])
    return default_profile()


def slowdown_color(d: Dict[str, Any], profile: Optional[Dict[str, Any]] = None) -> Optional[str]:
    prof = _resolve_profile(d, profile)
    test_name = (prof.get("framing") or {}).get("slowdown_test")
    if not test_name:
        return None
    spec = ((prof.get("checklist") or {}).get("tests") or {}).get(test_name)
    if not spec:
        return None
    s = (d.get("sig") or {}).get(spec["signal"])
    return s["color"] if s else None


def has_slowdown(d: Dict[str, Any], profile: Optional[Dict[str, Any]] = None) -> bool:
    return slowdown_color(d, profile) in ("red", "amber")


# ---------------------------------------------------------------------------
# Values behind the markers (all computed and formatted in Spanish by Python)
# ---------------------------------------------------------------------------

def rank(conn: sqlite3.Connection, a: sqlite3.Row) -> Tuple[Optional[int], int]:
    """Place of the company by weighted implied return among the current (latest finished) analyses of
    the same FAST run, this one included."""
    best: Dict[str, float] = {}
    rows = conn.execute("SELECT a.id, a.cik, r.content FROM analysis a JOIN result r ON r.analysis_id=a.id AND r.name='numbers' "
                        "WHERE a.fast_run_id=? AND (a.stage='done' OR a.id=?) ORDER BY a.id", (a["fast_run_id"], a["id"])).fetchall()
    for r in rows:
        w = json.loads(r["content"]).get("weighted_return")
        if w is not None and (r["cik"] != a["cik"] or r["id"] == a["id"]):
            best[r["cik"]] = w                                   # the latest analysis of each company wins
    own = best.get(a["cik"])
    if own is None:
        return None, len(best)
    return 1 + sum(v > own for v in best.values()), len(best)


def values(conn: sqlite3.Connection, d: Dict[str, Any], fast_rec,
           profile: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """{marker: formatted value in Spanish} of one analysis."""
    prof = _resolve_profile(d, profile)
    out: Dict[str, str] = {}

    def put(k: str, v: Optional[str]) -> None:
        if v is not None:
            out[k] = v

    for name, s in d["sig"].items():
        put(f"S:{name}", F.signal_value(name, s["value"]) if s["value"] is not None else None)
    num, a = d["res"].get("numbers") or {}, d["a"]
    price = a["price"]
    put("R:price", F.price(price))
    pol = num.get("policy") or {}
    put("R:discount_rate", F.pct(pol.get("discount_rate")))
    put("R:terminal_growth", F.pct(pol.get("terminal_growth")))
    nb = num.get("base") or {}
    put("R:start_margin", F.pct(nb.get("margin")))
    put("R:reported_margin", F.pct(nb.get("reported_margin")))
    put("R:net_margin_gap", F.pts(nb.get("net_margin_gap"), 1, True))
    put("R:share_change_used", F.pct(nb.get("share_change"), 1, True))
    put("R:run_rate_rev", F.usd(nb.get("run_rate_revenue")))
    if "revenue_run_rate_growth" in d["sig"] and d["sig"]["revenue_run_rate_growth"]["value"] is not None:
        put("R:run_rate_growth", F.pct(d["sig"]["revenue_run_rate_growth"]["value"], 1, True))
    if "maintenance_fcf_margin_ttm" in d["sig"] and d["sig"]["maintenance_fcf_margin_ttm"]["value"] is not None:
        put("R:maintenance_fcf_margin", F.pct(d["sig"]["maintenance_fcf_margin_ttm"]["value"]))
    if "no_growth_value_per_share" in d["sig"] and d["sig"]["no_growth_value_per_share"]["value"] is not None:
        put("R:no_growth_value", F.price(d["sig"]["no_growth_value_per_share"]["value"]))
    if "no_growth_value_to_price" in d["sig"] and d["sig"]["no_growth_value_to_price"]["value"] is not None:
        put("R:no_growth_to_price", F.num(d["sig"]["no_growth_value_to_price"]["value"], 2))
    rev_dcf = num.get("reverse_dcf") or {}
    at_pol = rev_dcf.get("at_policy") or {}
    if at_pol.get("half_life_years") is not None:
        put("R:reverse_half_life", f"{F.num(at_pol['half_life_years'], 1)} años")
    if at_pol.get("year1_growth") is not None:
        put("R:reverse_year1_growth", F.pct(at_pol["year1_growth"]))
    if "reverse_dcf_implied_margin" in d["sig"] and d["sig"]["reverse_dcf_implied_margin"]["value"] is not None:
        put("R:reverse_implied_margin", F.pct(d["sig"]["reverse_dcf_implied_margin"]["value"]))
    ev = d["sig"].get("enterprise_value")
    if ev and ev["value"] and nb.get("margin") is not None:
        put("R:cash_yield", F.pct(nb["margin"] * nb["revenue"] / ev["value"]))
    for r, g in (num.get("reverse_by_rate") or {}).items():
        put(f"R:reverse_at_{float(r) * 100:.0f}", F.pct(g))
    for k in ("bear", "base", "bull"):
        x, s, rows = (num.get("scenarios") or {}).get(k), d["scen"].get(k), d["proj"].get(k) or []
        if not (x and s):
            continue
        put(f"R:{k}.growth", F.pct(x["revenue_growth"]))
        if x.get("year1_growth") is not None:
            put(f"R:{k}.year1_growth", F.pct(x["year1_growth"]))
        if x.get("half_life_years") is not None:
            put(f"R:{k}.half_life", f"{F.num(x['half_life_years'], 1)} años")
        if x.get("year5_growth") is not None:
            put(f"R:{k}.year5_growth", F.pct(x["year5_growth"]))
        if x.get("terminal_growth") is not None:
            put(f"R:{k}.terminal_growth", F.pct(x["terminal_growth"]))
        put(f"R:{k}.margin", F.pct(x["fcf_margin"]))
        put(f"R:{k}.value", F.price(s["value_mid"]))
        put(f"R:{k}.value_low", F.price(s["value_low"]))
        put(f"R:{k}.value_high", F.price(s["value_high"]))
        put(f"R:{k}.vs_price", F.pct(s["value_mid"] / price - 1, 0, True))
        put(f"R:{k}.implied_return", F.pct(x.get("implied_return")))
        put(f"R:{k}.probability", F.pct(x.get("probability"), 0))
        put(f"R:{k}.pe_today", F.num(x.get("pe_today"), 1) if x.get("pe_today") else None)
        put(f"R:{k}.pe_justified", F.num(x.get("pe_justified"), 1) if x.get("pe_justified") else None)
        if rows:
            put(f"R:{k}.eps1", F.price(rows[0]["eps"]))
            put(f"R:{k}.revenue1", F.usd(rows[0]["revenue"]))
        if len(rows) >= 5:
            put(f"R:{k}.revenue5", F.usd(rows[4]["revenue"]))
    put("R:weighted_return", F.pct(num.get("weighted_return")))
    tri = d["res"].get("growth_triangulation") or {}
    if tri:
        cal = tri.get("calibrated_model") or {}
        put("R:growth_bu_2y", F.pct((tri.get("bottom_up") or {}).get("cagr_2y")))
        put("R:growth_model_2y", F.pct(cal.get("cagr_2y")) if cal else None)
        put("R:growth_model_5y", F.pct(cal.get("cagr_5y_p50")) if cal else None)
        put("R:growth_hist_5y", F.pct((tri.get("historical") or {}).get("cagr_5y_p50")))
        put("R:growth_discrepancy", F.pts(tri.get("discrepancy_pts"), 1))
    comp = num.get("comparison") or {}
    put("R:weighted_value", F.price(comp.get("weighted_value")))
    put("R:weighted_vs_price", F.pct(comp.get("weighted_change"), 0, True) if "weighted_change" in comp else None)
    put("R:asymmetry", F.pct(comp.get("asymmetry"), 0, True) if "asymmetry" in comp else None)
    put("R:bear_fall", F.pct(comp.get("bear_change"), 0, True) if "bear_change" in comp else None)
    put("R:base_bull_upside", F.pct(comp.get("base_bull_mean_change"), 0, True) if "base_bull_mean_change" in comp else None)
    mos = num.get("margin_of_safety") or {}
    put("R:mos_no_growth", F.pct(mos.get("no_growth"), 0, True) if mos.get("no_growth") is not None else None)
    put("R:mos_bear", F.pct(mos.get("bear"), 0, True) if mos.get("bear") is not None else None)
    put("R:mos_base", F.pct(mos.get("base"), 0, True) if mos.get("base") is not None else None)
    put("R:mos_weighted", F.pct(mos.get("weighted"), 0, True) if mos.get("weighted") is not None else None)
    pos, n = rank(conn, a)
    if pos:
        put("R:rank", f"{pos}.º de {n}")
    for sv in num.get("sensitivity") or []:
        put(f"R:sens.{sv['variable']}", f"±{F.pct(sv['effect'], 0)}" if sv.get("effect") is not None else None)
        put(f"R:sens.{sv['variable']}.step", f"±{F.pts(sv['step'], 0)}")
    coh = num.get("coherence") or {}
    put("R:reinvestment_rate", F.pct(coh.get("reinvestment_rate")))
    put("R:min_reinvestment_rate", F.pct(coh.get("min_reinvestment_rate")))
    if coh.get("measurable"):
        put("R:sales_to_capital", F.price(coh["historical_sales_to_capital"], 2))
        for k in ("bear", "base", "bull"):
            v = ((num.get("scenarios") or {}).get(k) or {}).get("sales_to_capital")
            put(f"R:{k}.sales_to_capital", F.price(v, 2) if v is not None else None)
    gc = num.get("guidance_contrast")
    if gc:
        put("R:eps_guidance_low", F.price(gc["guidance"]["low"]))
        put("R:eps_guidance_high", F.price(gc["guidance"]["high"]))
    bb = num.get("bear_balance") or {}
    if bb:
        put("R:bear_start_cash", F.usd(bb.get("start_cash")))
        put("R:bear_debt_due", F.usd(bb.get("due_total")))
        if bb.get("after_year_five") is not None:
            put("R:bear_debt_after5", F.usd(bb.get("after_year_five")))
        put("R:bear_lowest_cash", F.usd((bb.get("lowest") or {}).get("cash")))
    gm = [g for g in d["res"].get("guidance") or [] if g.get("result")]
    if gm:
        put("R:guidance_misses", str(sum(g["result"] == "por debajo" for g in gm)))
        put("R:guidance_periods", str(len(gm)))
    offs = d["res"].get("one_offs") or {}
    if offs.get("items"):
        put("R:one_offs_after_tax", F.usd(offs["after_tax"]))
    br = d["res"].get("base_rates") or {}
    react = br.get("reacceleration") or {}
    put("R:reacceleration_share", F.pct(react.get("share_above_10pct"), 0))
    put("R:reacceleration_cases", str(react["n"]) if react.get("n") else None)
    lim = br.get("limits") or {}
    for var, lv in lim.items():
        if not lv:
            continue
        for p in ("p25", "p50", "p75", "p90", "p97"):
            put(f"R:base_rate.{var}.{p}", F.pts(lv[p], 1, True) if var == "margin" else F.pct(lv[p], 1))
        put(f"R:base_rate.{var}.stopped", F.pct(lv.get("stopped"), 0))
        for k in ("bear", "base", "bull"):
            x = (num.get("scenarios") or {}).get(k)
            if x and nb:
                v = x["revenue_growth"] if var == "growth" else x["fcf_margin"] - nb["margin"]
                put(f"R:{k}.{var}_percentile", f"percentil {F.num(BR.percentile(lv, v) * 100, 0)}")
    ind = d["res"].get("industry") or {}
    for k, v in ind.items():
        if isinstance(v, dict):
            put(f"R:industry.{k}.own", F.pct(v.get("own")))
            put(f"R:industry.{k}.median", F.pct(v.get("median")))
    put("R:industry.companies", str(ind["companies"]) if ind.get("companies") else None)
    tests = (prof.get("checklist") or {}).get("tests") or {}
    test_sigs = {t["signal"] for t in tests.values()}
    reds = sum(1 for name, s in d["sig"].items() if name in test_sigs and s["color"] == "red")
    put("R:reds", str(reds))
    put("R:tests", str(len(tests)))
    if any("max_critical_score" in lv for lv in ((prof.get("checklist") or {}).get("risk_levels") or [])):
        put("R:critical_reds", str(d.get("critical_reds", 0)))
        put("R:critical_ambers", str(d.get("critical_ambers", 0)))
        put("R:warnings_red", str(d.get("warning_reds", 0)))
    st = d.get("strengths") or []
    if st:
        put("R:strengths_met", str(sum(1 for x in st if x["met"])))
        put("R:strengths_total", str(len(st)))
    inv = [r for r in d["rules"] if r["kind"] == "invalidation"]
    put("R:rules", str(len(inv)))
    put("R:rules_triggered", str(sum(r["status"] == "TRIGGERED" for r in inv)))
    ms = [r for r in d["rules"] if r["kind"] == "confirm"]
    if ms:
        put("R:milestones", str(len(ms)))
        put("R:milestones_auto", str(sum(r["source"] == "python" for r in ms)))
        put("R:milestones_thesis", str(sum(r["source"] != "python" for r in ms)))
    sel = d["sel"]
    put("R:fast_rank", str(sel["rank"]) if sel else None)
    put("R:fast_quality", F.num(fast_rec.quality if fast_rec else sel["quality"], 0) if (fast_rec or sel) else None)
    put("R:fast_valuation", F.num(sel["valuation"], 0) if sel else None)
    for k, v in (fast_rec.pillars.items() if fast_rec else []):
        put(f"R:pillar.{k}", F.num(v, 0) if v is not None else None)
    for i, s in enumerate(segments(d), start=1):
        put(f"R:seg{i}.share", F.pct(s["share"], 0))
        put(f"R:seg{i}.revenue", F.usd(s["revenue"]))
        put(f"R:seg{i}.growth", F.pct(s["growth"], 1, True))
    for x in d["data"]:
        f = json.loads(x["fields"]) if isinstance(x["fields"], str) else x["fields"]
        for k, v in f.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in ("fiscal_year", "fiscal_quarter", "months"):
                put(f"D{x['id']}.{k}", datum_value(x["kind"], k, v))
    return out


def datum_value(kind: str, field: str, v: float) -> str:
    """A number read from a document, in its Spanish unit."""
    if kind == "price_volume":
        return F.pct(v, 1, True)
    if field == "margin_points":
        return F.pts(v, 1)
    if field == "shares":
        return f"{F.millions(v, 1)} de acciones"
    if field in ("amount_usd", "low", "high", "gaap", "adjusted", "price"):
        return F.usd(v) if abs(v) >= 1e5 else F.price(v, 2)
    return F.num(v, 2)


# ---------------------------------------------------------------------------
# Segments with readable names
# ---------------------------------------------------------------------------

_PREFIX = re.compile(r"^(Sales Channel|Product (?:And|and) Service|Segment)\s+", re.I)


def readable(label: str) -> str:
    """«UGGBrand Segment» → «UGG Brand»; «Sales Channel Directly To Consumer» → «Directly To Consumer»."""
    x = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", label)
    x = re.sub(r"\s+(Segment|Member|Reportable Segment)$", "", x).strip()
    return _PREFIX.sub("", x)


def segments(d) -> List[Dict[str, Any]]:
    """Segments, products, channels and regions of at least writing.min_segment_share of total revenue."""
    from src.contracts import parse_segment_detail

    min_share = load()["writing"]["min_segment_share"]
    out = []
    for name, s in sorted(d["sig"].items()):
        if not name.startswith("segment:"):
            continue
        parsed = parse_segment_detail(s["detail"])
        if not parsed or parsed["share"] < min_share:
            continue
        _, axis, label = name.split(":", 2)
        out.append({"axis": {"StatementBusinessSegments": "segmento", "ProductOrService": "producto",
                             "ContractWithCustomerSalesChannel": "canal", "StatementGeographical": "región"}.get(axis, axis),
                    "name": readable(label), "share": parsed["share"], "revenue": parsed["rev_m"] * 1e6,
                    "growth": s["value"], "as_of": s["as_of"], "parent": parsed["parent"]})
    return out


# ---------------------------------------------------------------------------
# The package for the model (100% driven by profile["questions"])
# ---------------------------------------------------------------------------

ICON = {"red": "ROJO", "amber": "ÁMBAR", "green": "VERDE", None: "sin color"}


def _fmt_threshold(val: float, sig_name: str, signed_pts: bool = True) -> str:
    u = F.unit(sig_name)
    if u == "pts":
        return F.pts(val, 1, signed_pts)
    if u == "pct":
        return F.pct(val, 1)
    if u == "percentile":
        return f"percentil {F.num(val * 100, 0)}"
    return F.num(val, 2)


def rule_text(test: Dict[str, Any]) -> str:
    sn = test.get("signal", "")
    if "red_below" in test:
        t = f"rojo si < {_fmt_threshold(test['red_below'], sn)}, ámbar si < {_fmt_threshold(test['amber_below'], sn)}"
    elif "red_from" in test:
        t = f"rojo desde {F.pct(test['red_from'], 0)}, ámbar desde {F.pct(test['amber_from'], 0)}"
    else:
        t = f"rojo si > {_fmt_threshold(test['red_above'], sn, False)}, ámbar si > {_fmt_threshold(test['amber_above'], sn, False)}"
    if test.get("max_color") == "amber":
        t += "; como mucho ámbar (aviso, no evidencia)"
    if "amber_only_below_periods" in test:
        t += f"; con menos de {test['amber_only_below_periods']} periodos, como mucho ámbar"
    return t


def _signal_lines(d, q_spec: Dict[str, Any], vals: Dict[str, str], profile: Dict[str, Any]) -> List[str]:
    tests = (profile.get("checklist") or {}).get("tests") or {}
    danger = (profile.get("framing") or {}).get("danger_name", "peligro")
    rule = {t["signal"]: (rule_text(t), t.get("severity")) for t in tests.values()}
    wanted = [s for s in (q_spec.get("signals") or []) if not s.endswith(":*")]
    out = []
    for name in wanted:
        if name not in d["sig"] or f"S:{name}" not in vals:
            continue
        s = d["sig"][name]
        line = f"- {{S:{name}}} = {vals[f'S:{name}']} [{ICON[s['color']]}] — {s['detail']}"
        if name in rule:
            rtxt, sev = rule[name]
            sev_lbl = f" ({'crítica' if sev != 'warning' else 'aviso'})" if sev else ""
            line += f". Regla de {danger}{sev_lbl}: {rtxt}"
        out.append(line)
    return out


def package(d, vals: Dict[str, str], answers: List[Tuple[Optional[str], str, List[str]]],
            profile: Optional[Dict[str, Any]] = None) -> str:
    """The data of each question with its markers, values, references and colors."""
    prof = _resolve_profile(d, profile)
    qs = prof["questions"]
    drivers = load()["valuation"]["sensitivity_drivers"]
    L = []
    for pos, q in enumerate(qs, start=1):
        color = answers[pos - 1][0]
        if q.get("is_intro") or pos == 1:
            L.append(f"\n### Pregunta {pos}. {q['title']} (va en «intro» — sin color)")
        else:
            L.append(f"\n### Pregunta {pos}. {q['title']} — color de Python: {ICON[color]}")
        L += _signal_lines(d, q, vals, prof)
        prefixes = list(q.get("results") or [])
        blocks = set(q.get("blocks") or [])
        if "R:seg" in prefixes:
            for j, s in enumerate(segments(d), start=1):
                sub = f" (parte de {s['parent']})" if s.get("parent") else ""
                L.append(f"- {s['axis']} «{s['name']}»{sub}: peso {{R:seg{j}.share}} = {vals[f'R:seg{j}.share']}, ingresos del último "
                         f"periodo {{R:seg{j}.revenue}} = {vals[f'R:seg{j}.revenue']}, crecimiento {{R:seg{j}.growth}} = {vals[f'R:seg{j}.growth']}")
            prefixes = [p for p in prefixes if p != "R:seg"]
        rs = [k for k in vals if any(k.startswith(p) for p in prefixes)
              and not (k.startswith("R:sens.") and k.split(".")[1] not in drivers)]
        L += [f"- {{{k}}} = {vals[k]}" for k in rs]
        if "strengths" in blocks and d.get("strengths"):
            st = d["strengths"]
            L.append(f"- fortalezas cumplidas: {{R:strengths_met}} = {vals.get('R:strengths_met', '?')} de {{R:strengths_total}} = {vals.get('R:strengths_total', '?')} "
                     + "(" + "; ".join(f"{x['label']}: {'sí' if x['met'] else 'no'}" for x in st) + ")")
        if "growth_triangulation" in blocks and d["res"].get("growth_triangulation"):
            tri = d["res"]["growth_triangulation"]
            L.append(f"- contraste 3 vías crecimiento: abajo arriba 2a {{R:growth_bu_2y}} = {vals.get('R:growth_bu_2y', 'sin dato')}, "
                     f"modelo calibrado 5a {{R:growth_model_5y}} = {vals.get('R:growth_model_5y', 'sin dato')}, "
                     f"análogos históricos 5a {{R:growth_hist_5y}} = {vals.get('R:growth_hist_5y', 'sin dato')}; "
                     f"discrepancia {{R:growth_discrepancy}} = {vals.get('R:growth_discrepancy', '?')} "
                     f"({'ALTA' if tri.get('high_discrepancy') else 'acuerdo'})")
        if "downside_summary" in blocks:
            bb = (d["res"].get("numbers") or {}).get("bear_balance") or {}
            if bb.get("source"):
                L.append(f"- fuente de vencimientos de deuda en el bajista: {bb['source']}")
        if "rules_milestones" in blocks:
            for r in d["rules"]:
                if r["kind"] == "confirm":
                    who = "escenario normal (Python)" if r["source"] == "python" else "motor de la tesis"
                    dl = f", límite {r['deadline']}" if r["deadline"] else ""
                    L.append(f"- hito de confirmación ({who}{dl}): {r['description']} — hoy: {r['status'] or 'sin comprobar'}")
                else:
                    L.append(f"- criterio ({'invalidación' if r['kind'] == 'invalidation' else 'señal del escenario ' + SCEN[r['kind']]}): "
                             f"{r['description']} — hoy: {r['status'] or 'sin comprobar'}")
        kinds = set(q.get("data_kinds") or [])
        for x in (x for x in d["data"] if x["kind"] in kinds):
            marks = ", ".join(f"{{{k}}} = {v}" for k, v in vals.items() if k.startswith(f"D{x['id']}."))
            L.append(f"- dato leído {{D{x['id']}}} ({x['kind']}, {x['form']} {x['filed_at']}): «{x['quote']}»" + (f" → {marks}" if marks else ""))
    return "\n".join(L)


def scenario_rule(qs: List[Dict[str, Any]]) -> str:
    """Tells the writer not to repeat the scenario table in the question that shows it (its number depends on the strategy)."""
    pos = next((p for p, q in enumerate(qs, start=1) if "scenarios_table" in (q.get("blocks") or [])), None)
    return f" y no repitas en la pregunta {pos} los números de la tabla de escenarios, que la ficha ya muestra" if pos else ""


def request(d, vals: Dict[str, str], answers, the: Dict[str, Any], anti: Dict[str, Any], facts: str,
            profile: Optional[Dict[str, Any]] = None) -> str:
    prof = _resolve_profile(d, profile)
    cfg = load()["writing"]
    framing = prof.get("framing") or {}
    qs = prof["questions"]
    v = the.get("verdict") or {}
    slow = has_slowdown(d, prof)
    slow_pos = next((i for i, q in enumerate(qs, start=1) if q.get("slowdown_question")), None)
    if slow and v.get("answer"):
        sc = {"red": "rojo", "amber": "ámbar"}[slowdown_color(d, prof)]
        where_slow = f"dentro de la pregunta {slow_pos}, nunca en la cabecera" if slow_pos else "nunca en la cabecera"
        slowdown_status = f"hay señal de frenazo (en {sc}); diagnóstico del frenazo según la tesis: **{v['answer']}** (se menciona {where_slow});"
        slow_hint = (f"Como la señal de frenazo está en {sc}, incluye explícitamente «Diagnóstico del frenazo: {v['answer']}» "
                     "y explica brevemente por qué.")
    else:
        slowdown_status = "no hay señal de frenazo (está en verde o sin dato): no menciones ningún diagnóstico del frenazo;"
        slow_hint = "No hay frenazo: NO menciones «diagnóstico del frenazo»."

    q_sentences = "–".join(map(str, cfg["sentences"]["question"]))
    q_keys = [f'"{pos}": {{"text": "{q_sentences} frases", "tone": "positivo|mixto|negativo"}}' if pos == 2 else f'"{pos}": {{...}}'
              for pos in range(2, len(qs) + 1)]
    instr_lines = []
    for pos, q in enumerate(qs[1:], start=2):
        hint = q.get("write_hint") or q["title"]
        if q.get("slowdown_question"):
            hint = f"{slow_hint} {hint}"
        instr_lines.append(f"- Pregunta {pos} ({q['title']}): {hint}")

    danger_title = framing.get("danger_title", "Riesgo principal")
    intro_q = qs[0]
    return prompt("write.md").format(
        company=d["a"]["name"], ticker=d["a"]["ticker"], cutoff=d["a"]["cutoff"],
        n_questions=len(qs),
        danger_name=framing.get("danger_name", "peligro principal"),
        danger_hypothesis=framing.get("danger_hypothesis", ""),
        danger_title_lower=danger_title[0].lower() + danger_title[1:] if danger_title else "riesgo principal",
        slowdown_status=slowdown_status,
        risk=d["risk_level"], reds=d["reds"], package=package(d, vals, answers, prof), facts=facts,
        thesis=json.dumps(the, ensure_ascii=False, indent=1), antithesis=json.dumps(anti, ensure_ascii=False, indent=1),
        intro_title=intro_q["title"],
        intro_hint=intro_q.get("write_hint", ""),
        intro_sentences="–".join(map(str, cfg["sentences"]["intro"])),
        q_sentences=q_sentences,
        question_keys_schema=", ".join(q_keys),
        question_instructions="\n".join(instr_lines),
        scenario_rule=scenario_rule(qs),
        tones=json.dumps(cfg["tones"], ensure_ascii=False))


# ---------------------------------------------------------------------------
# Validation and filling
# ---------------------------------------------------------------------------

def sentences(text: str) -> int:
    t = MARKER.sub("X", text)
    t = re.sub(r"\d+[.,]\d+", "0", t)
    return len([s for s in SENTENCE.split(t.strip()) if s.strip()])


def stray_numbers(text: str) -> List[str]:
    """Numbers written outside a marker (years, dates, quarters and document names excepted)."""
    t = MARKER.sub(" ", text)
    for rx in ALLOWED:
        t = re.sub(rx, " ", t)
    return [m.group(0) for m in re.finditer(r"[^\s]*\d[^\s]*", t)]


def check(answer: Dict[str, Any], vals: Dict[str, str], cites: set, colors: Dict[int, Optional[str]],
          slowdown: bool = False, verdict: Optional[str] = None,
          profile: Optional[Dict[str, Any]] = None) -> List[str]:
    prof = _resolve_profile(None, profile)
    q_specs = prof["questions"]
    n_qs = len(q_specs)
    cfg = load()["writing"]
    errors: List[str] = []
    parts = {"headline": answer.get("headline"), "intro": answer.get("intro")}
    qs = answer.get("questions") or {}
    for i in range(2, n_qs + 1):
        parts[f"q{i}"] = (qs.get(str(i)) or {}).get("text")
    for part, text in parts.items():
        if not isinstance(text, str) or not text.strip():
            errors.append(f"{part}: falta el texto")
            continue
        for m in MARKER.finditer(text):
            k = m.group(1)
            if k[0] in "FD" and "." not in k:
                if k not in cites:
                    errors.append(f"{part}: cita {{{k}}}, que no está en la evidencia")
            elif k not in vals:
                errors.append(f"{part}: el marcador {{{k}}} no existe")
        bad = [x for x in re.findall(r"\{[^{}]*\}", text) if not MARKER.fullmatch(x)]
        if bad:
            errors.append(f"{part}: marcadores mal escritos: {', '.join(bad[:5])}")
        stray = stray_numbers(text)
        if stray:
            errors.append(f"{part}: cifras escritas a mano fuera de un marcador: {', '.join(stray[:6])}")
        from src import i18n
        low = text.lower()
        for w in i18n.pick_list(cfg, "forbidden_words"):
            if re.search(rf"\b{re.escape(w)}\b", low):
                errors.append(f"{part}: no se usa la palabra «{w}»")
        kind = part if part in ("headline", "intro") else "question"
        lo, hi = cfg["sentences"][kind]
        n = sentences(text)
        if not lo <= n <= hi:
            errors.append(f"{part}: tiene {n} frases; deben ser de {lo} a {hi}")
    head = str(answer.get("headline") or "").lower()
    if "diagnóstico del frenazo" in head:
        errors.append("headline: la cabecera es la tesis en una frase, no el diagnóstico del frenazo")
    slow_pos = next((i for i, q in enumerate(q_specs, start=1) if q.get("slowdown_question")), None)
    if slow_pos and slow_pos >= 2:
        from src.contracts import normalize_slowdown_verdict
        from src.labels import slowdown_verdict_label

        qs_text = str((qs.get(str(slow_pos)) or {}).get("text") or "").lower()
        if slowdown and verdict:
            v_norm = normalize_slowdown_verdict(verdict) or verdict.lower()
            v_lbl = slowdown_verdict_label(v_norm).lower()
            if v_norm not in qs_text and v_lbl not in qs_text and verdict.lower() not in qs_text:
                errors.append(f"q{slow_pos}: hay señal de frenazo; incluye el diagnóstico ({v_lbl}) en la pregunta {slow_pos}")
        elif not slowdown and "diagnóstico del frenazo" in qs_text:
            errors.append(f"q{slow_pos}: no hay señal de frenazo; no menciones «diagnóstico del frenazo»")
    from src.contracts import normalize_tone

    for i in range(2, n_qs + 1):
        q = qs.get(str(i)) or {}
        colored = q_specs[i - 1].get("colored", True)
        color = colors.get(i) if colored else None
        key = color if color in ("red", "amber", "green") else "none"
        tone_norm = normalize_tone(q.get("tone"))
        if tone_norm not in cfg["tones"][key]:
            errors.append(f"q{i}.tone: con el color {ICON[color]} de Python el tono debe ser uno de {cfg['tones'][key]}")
        else:
            q["tone"] = tone_norm
        if color == "red":
            from src import i18n
            low = str(q.get("text", "")).lower()
            for ph in i18n.pick_list(cfg, "reassuring_phrases"):
                if ph in low:
                    errors.append(f"q{i}: la pregunta está en rojo y el texto dice «{ph}»")
    return errors


def fill(text: str, vals: Dict[str, str], cite) -> str:
    """Markers → values; {F<n>} and {D<n>} → a link to the document."""
    def one(m):
        k = m.group(1)
        if k[0] in "FD" and "." not in k:
            return cite(k)
        return vals.get(k, f"[{k}?]")
    out = MARKER.sub(one, text)
    link_re = r"\(\[[^\]]+\]\([^)]+\)\)"
    def _dedup_cluster(m: re.Match) -> str:
        seen: list[str] = []
        for link in re.findall(link_re, m.group(0)):
            if link not in seen:
                seen.append(link)
        return " ".join(seen)
    out = re.sub(rf"{link_re}(?:\s*{link_re})+", _dedup_cluster, out)       # duplicate links in same citation cluster
    return out.replace(")))([", "))) ([").replace("))([", ")) ([")


def store(conn: sqlite3.Connection, aid: int, answer: Dict[str, Any], key: str, valid: bool,
          profile: Optional[Dict[str, Any]] = None) -> None:
    prof = _resolve_profile(None, profile)
    n_qs = len(prof["questions"])
    qs = answer.get("questions") or {}
    from src.contracts import normalize_tone

    parts = [("headline", answer.get("headline"), None), ("intro", answer.get("intro"), None)]
    parts += [(f"q{i}", (qs.get(str(i)) or {}).get("text"), normalize_tone((qs.get(str(i)) or {}).get("tone"))) for i in range(2, n_qs + 1)]
    conn.execute("DELETE FROM narrative WHERE analysis_id=?", (aid,))
    for part, text, tone in parts:
        upsert(conn, "narrative", {"analysis_id": aid, "part": part, "template": text or "", "text": None, "tone": tone,
                                   "llm_key": key, "valid": int(valid)}, ["analysis_id", "part"])
    conn.commit()


def write(conn: sqlite3.Connection, aid: int, d, vals: Dict[str, str], answers, the, anti, facts: str,
          cites: set, profile: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """(answer, errors); answer None while the model has not answered."""
    prof = _resolve_profile(d, profile)
    n_qs = len(prof["questions"])
    colors = {i: answers[i - 1][0] for i in range(1, n_qs + 1)}
    slow = has_slowdown(d, prof)
    verdict = (the.get("verdict") or {}).get("answer")
    user = request(d, vals, answers, the, anti, facts, profile=prof)
    key, answer, errors = ask_valid(conn, f"write:{d['a']['ticker']}", user,
                                    lambda a: check(a, vals, cites, colors, slowdown=slow, verdict=verdict, profile=prof),
                                    "write_system.md")
    if answer is not None and not errors:
        store(conn, aid, answer, key, not errors, profile=prof)
    return answer, errors
