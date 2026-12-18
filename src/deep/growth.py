"""Three-way growth estimation (triangulation) for DEEP:

1. Bottom-Up (Years 1-2): Python computes clean recent 2Q YoY trend, deseasonalized run-rate,
   XBRL segment sum-of-parts (ONLY when segments cover >= 85% of total revenue), forward book/RPO,
   organic growth and active official guidance; then a BLIND LLM call sees only those numbers +
   contract/order/guidance/segment facts (no base rates, no stock price) to estimate Y1-Y2.
2. Calibrated General Growth Model (pure Python, `src/deep/growth_model.py` + `config/growth_model.json`):
   strategy-agnostic, LLM-free, price-free empirical quantile model calibrated out-of-sample over
   36,868 SEC operating company-years in excess over US nominal GDP, producing economic archetype,
   dynamic economic peers, scale drag, coherent A1..A5 curve, CAGR 2y/5y (P25/P50/P75), half-life
   and terminal growth hint.
3. Historical Analogs (pure Python): strictly point-in-time kNN peers from companyfacts.zip
   matched on FF48 sector + size + 1y growth + 3y trend + acceleration + operating margin,
   returning empirical P25/P50/P75 for Y1, Y2, 5y CAGR, year-by-year path (A1..A5), empirical
   long-run Year-5 growth, and the 4 empirically verified regime-break symptoms.

Discrepancy is strictly HORIZON-MATCHED:
- 2-year discrepancy compares Way 1 (CAGR 2y) vs Way 2 (CAGR 2y) and Way 3 (Y2 P50).
- 5-year discrepancy compares Way 2 (CAGR 5y P50) vs Way 3 (CAGR 5y P50).
"""
import json
import logging
import math
import re
import statistics
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.contracts import (
    CONFIDENCE_LEVELS,
    normalize_confidence,
    normalize_fact_topic,
    parse_segment_detail,
)
from src.deep import fmt as F
from src.deep import growth_model as GM
from src.deep import signals as S
from src.deep.argue import ask_valid
from src.deep.collect import cache_dir
from src.deep.config import CONFIG_DIR, load, prompt
from src.deep.validate import Pack, check_claims
from src.financials.config import load_config
from src.financials.facts import CompanyFacts
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

def _tri_cfg() -> Dict[str, float]:
    return load()["growth_triangulation"]


# ---------------------------------------------------------------------------
# Compact SEC annual panel (cached once per cutoff for <0.1s lookups)
# ---------------------------------------------------------------------------

def _ff48_cfg() -> Dict[str, Any]:
    return json.loads((CONFIG_DIR / "industries_ff48.json").read_text(encoding="utf-8"))


def _ff48_of(sic: str, cfg: Dict[str, Any]) -> str:
    try:
        code = int(str(sic))
    except ValueError:
        return cfg["other"]
    return next((k for k, rs in cfg["industries"].items() if any(lo <= code <= hi for lo, hi in rs)), cfg["other"])


_ZIP_POOL: Dict[str, zipfile.ZipFile] = {}


def _extract_panel_company(args) -> Tuple[str, str, str, Dict[str, Any]]:
    """Worker: extract annual 10-K revenue, operating margin, goodwill, debt, FCF, capex/D&A."""
    zip_path, cik, sic4, ff48, tags = args
    z = _ZIP_POOL.get(zip_path)
    if z is None:
        z = zipfile.ZipFile(zip_path)
        _ZIP_POOL[zip_path] = z
    try:
        facts = json.loads(z.read(f"CIK{cik}.json")).get("facts", {}).get("us-gaap", {})
    except (KeyError, ValueError):
        return cik, sic4, ff48, {}

    def flow(tlist: List[str]) -> Dict[int, Tuple[str, float]]:
        out: Dict[int, Tuple[str, float]] = {}
        for t in tlist:
            for f in facts.get(t, {}).get("units", {}).get("USD", []):
                if f.get("form") not in ("10-K", "10-K/A") or not f.get("start") or not f.get("end"):
                    continue
                try:
                    days = (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days
                except ValueError:
                    continue
                if not 345 <= days <= 385:
                    continue
                fy = GM.fiscal_year_of(f["end"])
                fl = f.get("filed") or "9999-12-31"
                v = float(f["val"])
                p = out.get(fy)
                if p is None or fl < p[0] or (fl == p[0] and abs(v) > abs(p[1])):
                    out[fy] = (fl, v)
        return out

    rev = flow(tags["rev"])
    if len(rev) < 2:
        return cik, sic4, ff48, {}
    oi = flow(tags["oi"])
    ser: Dict[str, List[Any]] = {}
    for fy, (fl, r) in rev.items():
        if r > 0:
            om = round(oi[fy][1] / r, 4) if fy in oi else None
            ser[str(fy)] = [round(r, 1), om, fl]
    return cik, sic4, ff48, ser


_SEC_PANEL_CACHE: Dict[str, Dict[str, Any]] = {}


def load_sec_panel(cutoff: str, workers: int = 6) -> Dict[str, Any]:
    """Load (or build & cache) compact SEC annual panel for `cutoff` (memoized in-process).
    Schema: {cik: {sic4, ff48, ser: {fy_str: [rev, op_margin, filed]}}}."""
    if cutoff in _SEC_PANEL_CACHE:
        return _SEC_PANEL_CACHE[cutoff]
    dest = cache_dir() / f"sec_panel_v2_{cutoff}.json"   # v2: fiscal_year_of for 52/53-week years
    if dest.is_file():
        data = json.loads(dest.read_text(encoding="utf-8"))
        _SEC_PANEL_CACHE[cutoff] = data
        return data
    sic_path = settings.DATA_DIR / "sec_edgar" / "sic_codes.json"
    if not (settings.FACTS_ZIP_PATH.is_file() and sic_path.is_file()):
        return {}
    logger.info(f"Building SEC annual panel cache for growth triangulation (cutoff {cutoff})...")
    ff_cfg = _ff48_cfg()
    sic_map = json.loads(sic_path.read_text(encoding="utf-8"))
    cfg_fin = load_config().concepts
    tags = {
        "rev": list(cfg_fin["revenue"].tags["us-gaap"]),
        "oi": list(cfg_fin["operating_income"].tags["us-gaap"]),
    }
    zip_path = str(settings.FACTS_ZIP_PATH)
    with zipfile.ZipFile(zip_path) as z:
        avail = set(z.namelist())
    tasks = [
        (zip_path, cik, str(info.get("sic") or ""), _ff48_of(str(info.get("sic") or ""), ff_cfg), tags)
        for cik, info in sic_map.items()
        if f"CIK{cik}.json" in avail
    ]
    out: Dict[str, Any] = {}
    with ProcessPoolExecutor(workers) as ex:
        for cik, sic4, ff48, ser in ex.map(_extract_panel_company, tasks, chunksize=150):
            if ser:
                # Filter to filings on or before cutoff
                filt = {fy: v for fy, v in ser.items() if v[2] <= cutoff}
                if len(filt) >= 2:
                    out[cik] = {"sic4": sic4, "ff48": ff48, "ser": filt}
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    _SEC_PANEL_CACHE[cutoff] = out
    return out


# ---------------------------------------------------------------------------
# Pathway 1: Bottom-Up Python numbers (Years 1-2)
# ---------------------------------------------------------------------------

def segment_sum_of_parts(sigs: List[S.Signal], rev_ttm: Optional[float] = None,
                         min_coverage: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Sum-of-parts 2-year segment projection from XBRL segment signals.
    ONLY computed if non-child segments on an operating/product axis cover >= `min_coverage`
    of ACTUAL total revenue (never a partial axis like Gift Card + Royalty). Flags when segments
    are in distinct growth phases (spread >= 15 pts)."""
    if min_coverage is None:
        min_coverage = float(_tri_cfg()["segment_min_coverage"])
    axes: Dict[str, List[Dict[str, Any]]] = {}
    for s in sigs:
        if not s.name.startswith("segment:") or s.value is None:
            continue
        parts = s.name.split(":", 2)
        if len(parts) != 3:
            continue
        _, axis, label = parts
        if axis not in ("StatementBusinessSegments", "ProductOrService"):
            continue
        parsed = parse_segment_detail(s.detail)
        if not parsed or parsed["parent"]:   # skip hierarchical children ("parte de ..." / "part of ...")
            continue
        axes.setdefault(axis, []).append({
            "name": label, "rev_m": parsed["rev_m"], "share": parsed["share"], "growth": float(s.value),
            "months": parsed["months"], "is_total_basis": parsed["is_total_basis"],
        })

    best: Optional[Dict[str, Any]] = None
    for axis in ("StatementBusinessSegments", "ProductOrService"):
        rows = axes.get(axis) or []
        if len(rows) < 2:
            continue
        tot0 = sum(r["rev_m"] for r in rows)
        if tot0 <= 0:
            continue
        # Reject partial axes ("of axis total") unless verified against actual rev_ttm
        is_total_basis = all(r["is_total_basis"] for r in rows)
        months = rows[0]["months"]
        if rev_ttm and rev_ttm > 0:
            ann_ratio = (tot0 * 1e6 * (12.0 / max(months, 1))) / rev_ttm
            # Allow modest single-quarter seasonality when basis is already total revenue, else enforce >= min_coverage
            min_ann = 0.55 if (is_total_basis and months == 3) else min_coverage
            if ann_ratio < min_ann or ann_ratio > 1.65:
                continue
        elif not is_total_basis:
            continue
        cov = sum(r["share"] for r in rows)
        if cov < min_coverage or cov > 1.08:
            continue
        # Clamp individual segment extrapolations conservatively to [-50%, +80%] to avoid wild explosions
        y1_tot = sum(r["rev_m"] * (1.0 + max(-0.50, min(0.80, r["growth"]))) for r in rows)
        y2_tot = sum(r["rev_m"] * ((1.0 + max(-0.50, min(0.80, r["growth"]))) ** 2) for r in rows)
        g_y1 = y1_tot / tot0 - 1.0
        g_y2 = y2_tot / y1_tot - 1.0 if y1_tot > 0 else g_y1
        major = [r for r in rows if r["share"] >= 0.08]
        spread = (max(r["growth"] for r in major) - min(r["growth"] for r in major)) if len(major) >= 2 else 0.0
        cand = {
            "axis": axis,
            "coverage": round(cov, 3),
            "segments": sorted(
                [{"name": r["name"], "rev_m": r["rev_m"], "share": r["share"], "growth": r["growth"]} for r in rows],
                key=lambda r: -r["rev_m"],
            ),
            "y1_growth": g_y1,
            "y2_growth": g_y2,
            "mix_shift_y2_vs_y1": g_y2 - g_y1,
            "distinct_phases": spread >= 0.15,
            "phase_spread": spread,
        }
        if best is None or (axis == "StatementBusinessSegments" and best["axis"] != axis):
            best = cand
    return best


def bottom_up_summary(cf: CompanyFacts, sigs: List[S.Signal], active_guidance: Dict[str, Any],
                      rev_ttm: Optional[float]) -> Dict[str, Any]:
    """Assemble every deterministic bottom-up input (Y1-Y2) without blindly averaging outliers."""
    by = {s.name: s.value for s in sigs}
    rr = S.deseasonalized_run_rate(cf)
    qmom = GM.extract_quarterly_momentum_from_facts(cf)
    sop = segment_sum_of_parts(sigs, rev_ttm=rev_ttm)
    g_rev_guid = None
    if "revenue" in (active_guidance or {}) and rev_ttm and rev_ttm > 0:
        gr = active_guidance["revenue"]
        mid = (gr["low"] + gr["high"]) / 2.0
        g_rev_guid = {
            "fiscal_year": gr["fiscal_year"], "end": gr["end"],
            "low_usd": gr["low"], "high_usd": gr["high"], "mid_usd": mid,
            "implied_y1_growth": mid / rev_ttm - 1.0,
        }
    return {
        "revenue_ttm_usd": rev_ttm,
        "revenue_ttm_yoy": by.get("revenue_ttm_yoy"),
        "organic_revenue_growth": by.get("organic_revenue_growth"),
        "recent_2q_yoy": qmom.get("recent_2q_yoy"),
        "last_q_yoy": qmom.get("last_q_yoy"),
        "run_rate_usd": rr[0] if rr else None,
        "run_rate_growth": rr[1] if rr else None,
        "run_rate_detail": rr[2] if rr else None,
        "forward_book_yoy": by.get("forward_book_yoy"),
        "forward_book_vs_revenue": by.get("forward_book_vs_revenue"),
        "guidance_revenue": g_rev_guid,
        "segments_sop": sop,
    }


# ---------------------------------------------------------------------------
# Pathway 3: Historical Analogs (pure Python — FF48 + Phase + Size + Trend)
# ---------------------------------------------------------------------------

def historical_analogs(cik: str, rev0: float, g1: Optional[float], g3: Optional[float],
                       om0: Optional[float], ff48: str, panel: Dict[str, Any], cutoff: str,
                       k: int = 60) -> Optional[Dict[str, Any]]:
    """Strictly point-in-time historical analogs from SEC panel matched on
    (log_rev, g1, g3, accel, op_margin, ff48). Returns empirical Y1, Y2, 5y CAGR distribution
    (P25/P50/P75), empirical year-by-year path (A1..A5), and long-run Year-5 growth."""
    if not panel or not rev0 or rev0 <= 0 or g1 is None:
        return None
    g3_eff = g3 if g3 is not None else g1
    accel = g1 - g3_eff
    om_eff = om0 if om0 is not None else 0.12
    log_r = math.log10(rev0)

    pool: List[Dict[str, Any]] = []
    for c, d in panel.items():
        if c == cik:
            continue
        ser = d["ser"]
        fys = sorted(int(y) for y in ser)
        for fy in fys:
            s0 = ser.get(str(fy))
            sp1 = ser.get(str(fy - 1))
            sf5 = ser.get(str(fy + 5))
            if not (s0 and sp1 and sf5 and s0[0] >= 50e6 and sf5[2] <= cutoff):
                continue
            cg1 = s0[0] / sp1[0] - 1.0
            if not (-0.6 <= cg1 <= 3.0):
                continue
            sp3 = ser.get(str(fy - 3))
            cg3 = ((s0[0] / sp3[0]) ** (1.0 / 3.0) - 1.0) if (sp3 and sp3[0] > 0) else cg1
            cg3 = max(-0.5, min(2.0, cg3))
            c5 = (sf5[0] / s0[0]) ** 0.2 - 1.0
            if not (-0.5 <= c5 <= 1.2):
                continue
            sf1, sf2 = ser.get(str(fy + 1)), ser.get(str(fy + 2))
            path5 = None
            if all(str(fy + step) in ser for step in (1, 2, 3, 4, 5)):
                path5 = [ser[str(fy + step)][0] / ser[str(fy + step - 1)][0] - 1.0 for step in (1, 2, 3, 4, 5)]
            pool.append({
                "ff48": d["ff48"], "log_r": math.log10(s0[0]), "g1": cg1, "g3": cg3,
                "accel": cg1 - cg3, "om": s0[1] if s0[1] is not None else 0.10,
                "c1": (sf1[0] / s0[0] - 1.0) if sf1 else None,
                "c2": ((sf2[0] / s0[0]) ** 0.5 - 1.0) if sf2 else None,
                "c5": c5, "path5": path5,
            })

    if len(pool) < 20:
        return None
    same = [r for r in pool if r["ff48"] == ff48]
    if len(same) >= 25:
        use_pool = same
        mode = f"mismo sector FF48 ({ff48}, {len(same)} casos históricos)"
        sec_pen = 0.0
    else:
        use_pool = pool
        mode = f"universo SEC con peso de sector FF48 ({ff48}: {len(same)} casos)"
        sec_pen = 2.0

    scored = []
    for r in use_pool:
        dist = (
            ((r["log_r"] - log_r) / 0.85) ** 2 * 1.4
            + ((r["g1"] - g1) / 0.12) ** 2 * 1.5
            + ((r["g3"] - g3_eff) / 0.10) ** 2 * 1.6
            + ((r["accel"] - accel) / 0.10) ** 2 * 0.8
            + ((r["om"] - om_eff) / 0.12) ** 2 * 0.7
            + (sec_pen if r["ff48"] != ff48 else 0.0)
        )
        scored.append((dist, r))
    scored.sort(key=lambda x: x[0])
    top = [r for _, r in scored[: min(k, len(scored))]]
    c5s = sorted(r["c5"] for r in top)
    c1s = sorted(r["c1"] for r in top if r["c1"] is not None)
    c2s = sorted(r["c2"] for r in top if r["c2"] is not None)
    paths = [r["path5"] for r in top if r["path5"] is not None]
    curve5 = [statistics.median(p[i] for p in paths) for i in range(5)] if len(paths) >= 10 else None
    y5_med = curve5[-1] if curve5 else statistics.median(c5s)
    th = _tri_cfg()["terminal_hints"]
    return {
        "mode": mode,
        "k": len(top),
        "y1_p50": statistics.median(c1s) if c1s else None,
        "y2_p50": statistics.median(c2s) if c2s else None,
        "cagr_5y_p25": c5s[int(0.25 * len(c5s))],
        "cagr_5y_p50": statistics.median(c5s),
        "cagr_5y_p75": c5s[int(0.75 * len(c5s))],
        "curve5": curve5,
        "year5_median_growth": y5_med,
        "terminal_hint": max(float(th["min_rate"]), min(float(th["max_hint_rate"]), y5_med)),
    }


# ---------------------------------------------------------------------------
# Regime-break symptoms (4 empirically verified indicators over 14,050 SEC cases)
# ---------------------------------------------------------------------------

def regime_break_symptoms(cf: CompanyFacts, sigs: List[S.Signal]) -> List[Dict[str, str]]:
    """Empirically verified symptoms that past growth may NOT continue smoothly.
    Never an automatic formula — surfaced transparently alongside the 3 pathways."""
    by = {s.name: s.value for s in sigs}
    out: List[Dict[str, str]] = []

    # 1. M&A-driven growth distortion (3-year goodwill jump / revenue > 25% or goodwill > 35% assets)
    gw = S.instants(cf, "goodwill")
    rev_t = S.ttm(S.quarters(cf, "revenue"), 0)
    gw_jump = None
    if gw and rev_t and rev_t[1] > 0:
        old_gw = next((v for e, v in gw if (S._d(gw[0][0]) - S._d(e)).days >= 950), None)
        if old_gw is not None:
            gw_jump = (gw[0][1] - old_gw) / rev_t[1]
    gw_a = by.get("goodwill_to_assets")
    if (gw_jump is not None and gw_jump > 0.25) or (gw_a is not None and gw_a > 0.35):
        detail = (f"salto del fondo de comercio en 3 años de {F.pct(gw_jump)} sobre ingresos" if gw_jump and gw_jump > 0.25
                  else f"fondo de comercio del {F.pct(gw_a)} sobre activos")
        out.append({"id": "ma_distortion", "direction": "down",
                    "text": f"Crecimiento reciente apoyado en adquisiciones ({detail}): el crecimiento orgánico puede quedar por debajo del histórico."})

    # 2. Losing market share inside its own sector
    rel_sec = by.get("revenue_growth_vs_industry")
    if rel_sec is not None and rel_sec < -0.05:
        out.append({"id": "losing_share", "direction": "down",
                    "text": f"Pierde cuota frente a su industria ({F.pts(rel_sec, 1, True)}): riesgo de que el crecimiento no revierta al ritmo del sector."})

    # 3. Weak reinvestment fuel (heavy debt + weak ROIC or underinvestment)
    nd_fcf, roic, cap_da = by.get("net_debt_to_fcf"), by.get("roic_ttm"), by.get("capex_to_da")
    if (nd_fcf is not None and nd_fcf > 3.0) and ((roic is not None and roic < 0.12) or (cap_da is not None and cap_da < 0.90)):
        out.append({"id": "low_fuel", "direction": "down",
                    "text": f"Poco margen para reinvertir (deuda neta/FCF {F.num(nd_fcf, 1)}×, ROIC {F.pct(roic) if roic is not None else 'sin dato'}): las empresas grandes con este perfil tendieron históricamente a contraerse."})

    # 4. High reinvestment + gaining share (upside break watch)
    if (rel_sec is not None and rel_sec > 0.08) and (roic is not None and roic > 0.18) and (nd_fcf is None or nd_fcf < 1.0):
        out.append({"id": "upside_momentum", "direction": "up",
                    "text": f"Gana cuota claramente frente a su industria ({F.pts(rel_sec, 1, True)}) con ROIC alto ({F.pct(roic)}) y balance limpio: vigilar si el crecimiento supera al de los análogos maduros."})

    return out


# ---------------------------------------------------------------------------
# Blind LLM call for Pathway 1 (Bottom-Up)
# ---------------------------------------------------------------------------

def _filter_facts(conn, cik: str, cutoff: str, doc_ids: List[str], topics: set,
                  profile: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Tuple[str, str]]]:
    """Filtered facts (only selected topics) so each blind pathway only sees its own domain."""
    from src.deep.read import reading_version

    if not doc_ids:
        return "(sin hechos)", {}
    version = reading_version(profile)
    qs = ",".join("?" * len(doc_ids))
    rows = conn.execute(
        f"SELECT f.id, f.topic, f.statement, f.quote, d.form, d.filed_at FROM fact f "
        f"JOIN document d ON d.id=f.document_id WHERE f.verified=1 AND f.questionnaire_version=? "
        f"AND d.cik=? AND d.filed_at<=? AND f.document_id IN ({qs}) ORDER BY d.filed_at DESC, f.id",
        (version, cik, cutoff, *doc_ids),
    ).fetchall()
    lines, fdict = [], {}
    for r in rows:
        if len(lines) == 90:
            break
        if normalize_fact_topic(r["topic"]) not in topics:
            continue
        k = f"F{r['id']}"
        lines.append(f"- {k} [{r['form']} {r['filed_at']}, {r['topic']}]: {r['statement']} — «{r['quote']}»")
        fdict[k] = (r["statement"], r["quote"])
    return ("\n".join(lines[:90]) or "(sin hechos en estos temas)"), fdict


def _filter_data(conn, cik: str, cutoff: str, doc_ids: List[str], kinds: set,
                 profile: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Tuple[str, str]]]:
    from src.deep.read import reading_version

    if not doc_ids:
        return "(sin datos)", {}
    version = reading_version(profile)
    qs = ",".join("?" * len(doc_ids))
    rows = conn.execute(
        f"SELECT x.id, x.kind, x.fields, x.quote, d.form, d.filed_at FROM datum x "
        f"JOIN document d ON d.id=x.document_id WHERE x.verified=1 AND x.questionnaire_version=? "
        f"AND d.cik=? AND d.filed_at<=? AND x.document_id IN ({qs}) ORDER BY d.filed_at DESC, x.id",
        (version, cik, cutoff, *doc_ids),
    ).fetchall()
    lines, ddict = [], {}
    for r in rows:
        if len(lines) == 40:
            break
        if r["kind"] not in kinds:
            continue
        k = f"D{r['id']}"
        lines.append(f"- {k} [{r['form']} {r['filed_at']}, {r['kind']}]: {r['fields']} — «{r['quote']}»")
        ddict[k] = (r["fields"], r["quote"])
    return ("\n".join(lines[:40]) or "(sin datos de este tipo)"), ddict


def _format_bottom_up_block(bu: Dict[str, Any]) -> str:
    L = []
    if bu.get("revenue_ttm_usd") is not None:
        L.append(f"- Ingresos 12 meses (S:revenue_ttm): {F.usd(bu['revenue_ttm_usd'])} (YoY: {F.pct(bu.get('revenue_ttm_yoy')) or 'sin dato'})")
    if bu.get("organic_revenue_growth") is not None:
        L.append(f"- Crecimiento orgánico sin compras (S:organic_revenue_growth): {F.pct(bu['organic_revenue_growth'])}")
    if bu.get("recent_2q_yoy") is not None:
        q1_txt = f" (último trimestre YoY: {F.pct(bu['last_q_yoy'], 1, True)})" if bu.get("last_q_yoy") is not None else ""
        L.append(f"- Ritmo interanual limpio últimos 2 trimestres (2T YoY): {F.pct(bu['recent_2q_yoy'], 1, True)}{q1_txt}")
    if bu.get("run_rate_usd") is not None:
        L.append(f"- Nivel anualizado desestacionalizado (S:revenue_run_rate): {F.usd(bu['run_rate_usd'])} ({bu.get('run_rate_detail', '')})")
    if bu.get("forward_book_yoy") is not None:
        L.append(f"- Cartera / ingresos diferidos / RPO YoY (S:forward_book_yoy): {F.pct(bu['forward_book_yoy'])} (frente a ventas: {F.pts(bu.get('forward_book_vs_revenue'), 1, True) or 'sin dato'})")
    gr = bu.get("guidance_revenue")
    if gr:
        L.append(f"- Guía oficial vigente de ingresos FY{gr['fiscal_year']} (cierra {gr['end']}): {F.usd(gr['low_usd'])}–{F.usd(gr['high_usd'])} (centro {F.usd(gr['mid_usd'])}, implica {F.pct(gr['implied_y1_growth'], 1, True)} frente a 12 meses)")
    sop = bu.get("segments_sop")
    min_cov_txt = F.pct(float(_tri_cfg()["segment_min_coverage"]), 0)
    if sop:
        ph = "SÍ (segmentos en fases distintas)" if sop["distinct_phases"] else "no"
        L.append(f"- Suma de segmentos XBRL ({sop['axis']}, cobertura {F.pct(sop['coverage'], 0)} ≥ {min_cov_txt}): "
                 f"Año 1 proyectado {F.pct(sop['y1_growth'])}, Año 2 {F.pct(sop['y2_growth'])} (efecto mezcla {F.pts(sop['mix_shift_y2_vs_y1'], 1, True)}; fases distintas: {ph}):")
        for s in sop["segments"][:6]:
            L.append(f"  · {s['name']}: {F.num(s['rev_m'], 0)} M$ ({F.pct(s['share'], 0)}), YoY {F.pct(s['growth'], 1, True)}")
    else:
        L.append(f"- Suma de segmentos XBRL: no usada (cobertura < {min_cov_txt} de ingresos totales o menos de 2 segmentos en XBRL).")
    return "\n".join(L) or "(sin datos abajo-arriba)"


def _check_growth_claims(ans: Dict[str, Any], pack: Pack) -> List[str]:
    has_ev_pool = bool(pack.facts or pack.signals or pack.news)
    ev = ans.get("evidence") or []
    if not has_ev_pool and not ev:
        return []
    errors = check_claims(ans, pack)
    if has_ev_pool and not ev:
        errors.append("evidence: falta evidencia citada")
    return errors


def check_bottom_up(ans: Dict[str, Any], pack: Pack) -> List[str]:
    errors = _check_growth_claims(ans, pack)
    for k in ("year1_growth", "year2_growth"):
        v = ans.get(k)
        if not isinstance(v, (int, float)) or not (-0.40 <= float(v) <= 1.20):
            errors.append(f"{k}: debe ser una fracción numérica entre -0.40 y 1.20")
    rng = ans.get("range_y1_y2") or {}
    if not (isinstance(rng.get("low"), (int, float)) and isinstance(rng.get("high"), (int, float)) and rng["low"] <= rng["high"]):
        errors.append("range_y1_y2: falta rango numérico low <= high")
    conf = normalize_confidence(ans.get("confidence"))
    if conf not in CONFIDENCE_LEVELS:
        errors.append("confidence: debe ser high, medium o low")
    else:
        ans["confidence"] = conf
    if not str(ans.get("rationale") or "").strip():
        errors.append("rationale: falta explicación")
    return errors


def ask_bottom_up(conn, cik: str, name: str, ticker: str, cutoff: str, doc_ids: List[str],
                  sigs: List[S.Signal], bu: Dict[str, Any], profile: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Blind LLM call: Bottom-Up Y1-Y2 using ONLY recent YoY trend, XBRL segments (>=85%), RPO, guidance & contract facts."""
    facts_txt, fdict = _filter_facts(conn, cik, cutoff, doc_ids, {"business", "results", "guidance", "customers"}, profile=profile)
    data_txt, ddict = _filter_data(conn, cik, cutoff, doc_ids, {"guidance", "price_volume", "acquired_revenue"}, profile=profile)
    bu_sigs = {f"S:{s.name}": s.value for s in sigs if s.name in (
        "revenue_ttm", "revenue_ttm_yoy", "organic_revenue_growth", "revenue_run_rate",
        "revenue_run_rate_growth", "forward_book_yoy", "forward_book_vs_revenue",
    ) or s.name.startswith("segment:")}
    pack = Pack({**fdict, **ddict}, bu_sigs)
    user = prompt("growth_bottom_up.md").format(
        company=name, ticker=ticker, cutoff=cutoff,
        bottom_up_numbers=_format_bottom_up_block(bu),
        facts=facts_txt, data=data_txt,
    )
    _, ans, errs = ask_valid(conn, f"growth_bu:{ticker}", user, lambda a: check_bottom_up(a, pack))
    return ans, errs


# ---------------------------------------------------------------------------
# Full triangulation assembly & horizon-matched discrepancy measurement
# ---------------------------------------------------------------------------

def assemble(bu_py: Dict[str, Any], bu_llm: Optional[Dict[str, Any]],
             calibrated: Optional[Dict[str, Any]],
             hist: Optional[Dict[str, Any]], symptoms: List[Dict[str, str]],
             rev0: float) -> Dict[str, Any]:
    """Combine the 3 pathways with HORIZON-MATCHED discrepancy measurement (2y vs 2y, 5y vs 5y)
    and derive data-anchored terminal growth hints."""
    # Way 1: Bottom-Up Y1-Y2 (uses clean 2Q YoY / TTM YoY when LLM is absent, never broken Q*4/TTM)
    fallback_y1 = (
        bu_py.get("recent_2q_yoy")
        if bu_py.get("recent_2q_yoy") is not None
        else (bu_py.get("organic_revenue_growth") if bu_py.get("organic_revenue_growth") is not None else bu_py.get("revenue_ttm_yoy"))
    )
    w1_y1 = float(bu_llm["year1_growth"]) if bu_llm else fallback_y1
    w1_y2 = float(bu_llm["year2_growth"]) if bu_llm else w1_y1
    w1_cagr2 = (((1.0 + w1_y1) * (1.0 + w1_y2)) ** 0.5 - 1.0) if (w1_y1 is not None and w1_y2 is not None) else w1_y1

    # Way 2: Calibrated General Growth Model (pure Python, excess over GDP, size-adaptive)
    w2_cagr2 = calibrated.get("cagr_2y") if calibrated else None
    w2_base_5y = calibrated.get("cagr_5y_p50") if calibrated else None
    w2_term = calibrated.get("terminal_hint") if calibrated else None

    # Way 3: Historical Analogs (5y & 2y empirical peers)
    w3_cagr2 = hist.get("y2_p50") if hist else None
    w3_base_5y = hist.get("cagr_5y_p50") if hist else None
    w3_term = hist.get("terminal_hint") if hist else None

    # STRICT HORIZON-MATCHED DISCREPANCY (fixes artificial 2y-vs-5y spreads!)
    pts_2y = [float(x) for x in (w1_cagr2, w2_cagr2, w3_cagr2) if x is not None]
    pts_5y = [float(x) for x in (w2_base_5y, w3_base_5y) if x is not None]
    disc_2y = (max(pts_2y) - min(pts_2y)) if len(pts_2y) >= 2 else 0.0
    disc_5y = (max(pts_5y) - min(pts_5y)) if len(pts_5y) >= 2 else 0.0
    spread = max(disc_2y, disc_5y)
    high_disc = spread >= float(_tri_cfg()["discrepancy_high_pts"])

    # Data-anchored terminal growth hints for bear / base / bull (from config/deep.json)
    th = _tri_cfg()["terminal_hints"]
    min_r = float(th["min_rate"])
    max_base = float(th["max_base_rate"])
    max_bull = float(th["max_bull_rate"])
    def_mid = float(th["default_mid_rate"])
    bear_off = float(th["bear_offset"])
    bear_gap = float(th["bear_min_gap"])
    bull_gap = float(th["bull_min_gap"])
    bull_def = float(th["bull_default_offset"])
    bull_sb = float(th["bull_slope_base"])
    bull_sf = float(th["bull_slope_factor"])

    term_refs = [float(x) for x in (w2_term, w3_term) if x is not None]
    raw_mid = statistics.mean(term_refs) if term_refs else def_mid
    term_mid = max(min_r, min(max_base, raw_mid))
    if calibrated and calibrated.get("terminal_bear") is not None:
        term_bear = float(calibrated["terminal_bear"])
    else:
        term_bear = max(min_r, term_mid - bear_off)
    term_bear = max(min_r, min(term_bear, term_mid - bear_gap))

    bull_refs = []
    if calibrated and calibrated.get("path_a1_a5"):
        bull_refs.append(float(calibrated["path_a1_a5"][-1]))
    if hist and hist.get("cagr_5y_p75") is not None:
        bull_refs.append(0.5 * float(hist["cagr_5y_p75"]))
    if bull_refs:
        raw_bull = max(raw_mid + bull_gap, min(max_bull, bull_sb + bull_sf * max(0.0, statistics.mean(bull_refs))))
        term_bull = max(term_mid + bull_gap, min(max_bull, raw_bull))
    else:
        term_bull = max(term_mid + bull_gap, min(max_bull, term_mid + bull_def))

    return {
        "bottom_up": {"python": bu_py, "llm": bu_llm, "y1": w1_y1, "y2": w1_y2, "cagr_2y": w1_cagr2},
        "calibrated_model": calibrated,
        "historical": hist,
        "symptoms": symptoms,
        "discrepancy_2y_pts": disc_2y,
        "discrepancy_5y_pts": disc_5y,
        "discrepancy_pts": spread,
        "high_discrepancy": high_disc,
        "terminal_anchors": {"bear": term_bear, "base": term_mid, "bull": term_bull},
    }


def prompt_text(tri: Dict[str, Any]) -> str:
    """Concise Spanish summary of the 3 pathways + horizon-matched discrepancy + symptoms for thesis prompt."""
    L = []
    bu = tri.get("bottom_up") or {}
    bu_llm = bu.get("llm") or {}
    bu_py = bu.get("python") or {}
    sop = bu_py.get("segments_sop")
    L.append(
        f"1. **Vía 1 — Abajo arriba (Años 1–2, ciega):** Año 1 {F.pct(bu.get('y1')) or 'sin dato'}, "
        f"Año 2 {F.pct(bu.get('y2')) or 'sin dato'} (CAGR 2a {F.pct(bu.get('cagr_2y')) or 'sin dato'}"
        + (f"; confianza {bu_llm.get('confidence')}" if bu_llm else "") + "). "
        + (f"Segmentos XBRL ({F.pct(sop['coverage'], 0)} cobertura): A1 {F.pct(sop['y1_growth'])}, A2 {F.pct(sop['y2_growth'])}"
           + (" [fases distintas]" if sop["distinct_phases"] else "") + ". " if sop else "")
        + (f"Razonamiento ciego: {bu_llm.get('rationale', '')}" if bu_llm else "")
    )
    cal = tri.get("calibrated_model")
    if cal:
        crv_c = " → ".join(F.pct(g, 1) for g in (cal.get("path_a1_a5") or []))
        hl_txt = f", half-life {F.num(cal['half_life_years'], 1)} años" if cal.get("half_life_years") else ""
        flags_txt = f" · alertas: {', '.join(cal['flags'])}" if cal.get("flags") else ""
        L.append(
            f"2. **Vía 2 — Modelo general calibrado (Python puro, {cal.get('archetype_label', cal.get('archetype'))}, tamaño {cal.get('size_bucket', '?')}):** "
            f"CAGR 2a **{F.pct(cal.get('cagr_2y'))}**, CAGR 5a mediana **{F.pct(cal.get('cagr_5y_p50'))}** "
            f"(banda P25–P75: {F.pct(cal.get('cagr_5y_p25'))} a {F.pct(cal.get('cagr_5y_p75'))}{hl_txt}). "
            f"Curva coherente A1→A5: {crv_c}. "
            f"Pares económicos: {cal.get('peer_mode', '?')} (n={cal.get('peer_count', 0)}), presión de escala {F.num(cal.get('scale_drag'), 2)}{flags_txt}."
        )
        if cal.get("margin_5y_p50") is not None:
            maint_s = f", mantenimiento {F.pct(cal['maintenance_fcf_sbc_margin'])}" if cal.get("maintenance_fcf_sbc_margin") is not None else ""
            term_m_s = f"; margen terminal año 10 (crecimiento↔reinversión): **{F.pct(cal['margin_terminal'])}**" if cal.get("margin_terminal") is not None else ""
            L.append(
                f"   - **Referencia calibrada de margen FCF−SBC año 5 (Python puro):** mediana **{F.pct(cal['margin_5y_p50'])}** "
                f"(banda P25–P75: {F.pct(cal.get('margin_5y_p25'))} a {F.pct(cal.get('margin_5y_p75'))}; "
                f"hoy {F.pct(cal.get('fcf_sbc_margin_now'))}{maint_s}){term_m_s}."
            )
    else:
        L.append("2. **Vía 2 — Modelo general calibrado:** sin datos suficientes para calcular el perfil económico.")

    h = tri.get("historical")
    if h:
        crv = (" → ".join(F.pct(g, 1) for g in h["curve5"]) if h.get("curve5") else "sin curva")
        L.append(
            f"3. **Vía 3 — Análogos históricos (Python puro, {h['mode']}, k={h['k']}):** "
            f"CAGR 2a mediana {F.pct(h.get('y2_p50')) or '—'}, CAGR 5a mediana **{F.pct(h['cagr_5y_p50'])}** "
            f"(banda P25–P75: {F.pct(h['cagr_5y_p25'])} a {F.pct(h['cagr_5y_p75'])}). "
            f"Curva empírica año a año (A1→A5): {crv}."
        )
    else:
        L.append("3. **Vía 3 — Análogos históricos:** sin análogos históricos suficientes.")

    d2 = tri.get("discrepancy_2y_pts", 0.0)
    d5 = tri.get("discrepancy_5y_pts", 0.0)
    disc_lbl = "**DISCREPANCIA ALTA** (≥ 8 pts en el mismo horizonte; justifica bien qué vía pesa más)" if tri.get("high_discrepancy") else "acuerdo razonable entre vías"
    L.append(
        f"- **Contraste por horizonte (sin mezclar plazos):** 2 años {F.pts(d2, 1)} · 5 años {F.pts(d5, 1)} "
        f"(máxima **{F.pts(tri.get('discrepancy_pts'), 1)}** — {disc_lbl})."
    )
    ta = tri.get("terminal_anchors") or {}
    L.append(
        f"- **Referencia de crecimiento terminal anclada en datos** (PIB nominal + pares económicos + año 5): "
        f"bajista ~{F.pct(ta.get('bear'))}, normal ~{F.pct(ta.get('base'))}, alcista ~{F.pct(ta.get('bull'))}."
    )
    syms = tri.get("symptoms") or []
    if syms:
        L.append("- **Síntomas de posible ruptura del patrón previo:** " + " | ".join(f"[{s['direction']}] {s['text']}" for s in syms))
    else:
        L.append("- **Síntomas de posible ruptura del patrón previo:** ninguno destacado en las cuentas.")
    return "\n".join(L)
