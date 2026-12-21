"""Round 6: scenario paths, confirmation milestones, coherence table, expected vs actual tracking,
review log and exit alert levels (Python computes every number and level; LLM only writes a short
review explanation when the thesis state or alert level changes).
"""
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.db import resolve_path
from src.deep import base_rates as BR
from src.deep import fmt as F
from src.deep import invalidation as INV
from src.deep import signals as S
from src.deep import valuation as V
from src.deep.argue import ask_valid
from src.deep.config import load, prompt
from src.deep.signals import _d, quarters, ttm
from src.financials.facts import CompanyFacts
from src.screening.config.settings import settings

SCENARIOS = ("bear", "base", "bull")
MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def _month(d: Optional[str]) -> str:
    return f"{MONTHS[int(d[5:7]) - 1]}-{d[:4]}" if d else "?"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# History & guidance helpers for coherence and milestones
# ---------------------------------------------------------------------------

def history_cagr(cf: CompanyFacts, years: Optional[int] = None) -> Optional[float]:
    """Historical revenue CAGR over the last `years` 12-month windows."""
    n = years or load()["coherence"]["history_growth_years"]
    rev = quarters(cf, "revenue")
    now, then = ttm(rev, 0), ttm(rev, 4 * n)
    if not (now and then and then[1] > 0 and now[1] > 0):
        return None
    return (now[1] / then[1]) ** (1 / n) - 1


def active_guidance(checks: List[Dict[str, Any]], as_of: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """{revenue|eps_gaap: earliest upcoming fiscal-year guidance ending after `as_of`}."""
    out: Dict[str, Dict[str, Any]] = {}
    for metric in ("revenue", "eps_gaap"):
        fut = [g for g in (checks or []) if g["metric"] == metric and g["fiscal_quarter"] == 0 and g["end"] > (as_of or "")]
        if fut:
            out[metric] = min(fut, key=lambda g: g["end"])
    return out


# ---------------------------------------------------------------------------
# Quarterly path interpolation (from annual projection)
# ---------------------------------------------------------------------------

def interpolate(as_of: str, rev0: float, margin0: float, rows: List[Dict[str, Any]],
                target_date: str) -> Optional[Tuple[float, float]]:
    """Interpolated (revenue_ttm, fcf_margin) at `target_date` along a scenario's annual projection.
    Revenue is log-linear (constant compound pace inside each year); margin is linear."""
    pts = [(as_of, rev0, margin0)] + [(r["period_end"], r["revenue"], r["fcf_margin"] if "fcf_margin" in r else r["margin"])
                                      for r in rows if r.get("period_end")]
    if len(pts) < 2:
        return None
    td = _d(target_date)
    if td <= _d(pts[0][0]):
        return pts[0][1], pts[0][2]
    for (d0, r0, m0), (d1, r1, m1) in zip(pts, pts[1:]):
        a, b = _d(d0), _d(d1)
        if a <= td <= b:
            frac = (td - a).days / max((b - a).days, 1)
            rev = r0 * ((r1 / r0) ** frac) if r0 > 0 and r1 > 0 else r0 + (r1 - r0) * frac
            return rev, m0 + (m1 - m0) * frac
    return pts[-1][1], pts[-1][2]


# ---------------------------------------------------------------------------
# A1. Confirmation milestones computed by Python (normal scenario + guidance)
# ---------------------------------------------------------------------------

def auto_milestones(b: V.Base, res: Dict[str, Any], checks: List[Dict[str, Any]],
                    run_rate_rev: Optional[float] = None,
                    discarded_out: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Milestones computed by Python without LLM:
    - at 12 and 24 months: revenue TTM and FCF-SBC margin TTM >= midpoint of bear and base paths;
    - active FY guidance (if any): meet at least the low end of revenue / GAAP EPS guidance.
    Round 7 B2: discards any revenue milestone already satisfied by `run_rate_rev` and records why."""
    cfg = load()["milestones"]
    grace = timedelta(days=cfg["filing_grace_days"])
    sc = res.get("scenarios") or {}
    bear_rows = (sc.get("bear") or {}).get("rows") or []
    base_rows = (sc.get("base") or {}).get("rows") or []
    out: List[Dict[str, Any]] = []
    for months in cfg["horizons_months"]:
        idx = months // 12 - 1
        if idx < 0 or idx >= len(bear_rows) or idx >= len(base_rows):
            continue
        br, nr = bear_rows[idx], base_rows[idx]
        end = nr.get("period_end")
        if not end:
            continue
        deadline = (_d(end) + grace).isoformat()
        mid_rev = (br["revenue"] + nr["revenue"]) / 2
        mid_m = (br["margin"] + nr["margin"]) / 2
        if run_rate_rev is not None and run_rate_rev >= mid_rev:
            if discarded_out is not None:
                discarded_out.append(
                    f"Descartado hito de ingresos a {_month(end)} ({F.usd(mid_rev)}): "
                    f"ya se cumple con el ritmo actual ({F.usd(run_rate_rev)})."
                )
        else:
            out.append({
                "kind": "confirm", "source": "python", "metric": "revenue_ttm", "operator": ">=",
                "threshold": mid_rev, "periods": 1, "deadline": deadline, "target_end": end,
                "description": f"Ingresos de 12 meses a {_month(end)} ≥ punto medio bajista-normal ({F.usd(mid_rev)})",
                "rationale": f"Camino normal ({F.usd(nr['revenue'])}) frente a bajista ({F.usd(br['revenue'])})",
                "evidence": [],
            })
        out.append({
            "kind": "confirm", "source": "python", "metric": "fcf_after_sbc_margin_ttm", "operator": ">=",
            "threshold": mid_m, "periods": 1, "deadline": deadline, "target_end": end,
            "description": f"Margen FCF−SBC de 12 meses a {_month(end)} ≥ punto medio bajista-normal ({F.pct(mid_m)})",
            "rationale": f"Camino normal ({F.pct(nr['margin'])}) frente a bajista ({F.pct(br['margin'])})",
            "evidence": [],
        })
    for metric, g in active_guidance(checks, b.as_of).items():
        deadline = (_d(g["end"]) + grace).isoformat()
        if metric == "revenue":
            if run_rate_rev is not None and run_rate_rev >= g["low"]:
                if discarded_out is not None:
                    discarded_out.append(
                        f"Descartado hito de guía de ingresos FY{g['fiscal_year']} ({F.usd(g['low'])}): "
                        f"ya se cumple con el ritmo actual ({F.usd(run_rate_rev)})."
                    )
            else:
                out.append({
                    "kind": "confirm", "source": "python", "metric": "revenue_ttm", "operator": ">=",
                    "threshold": g["low"], "periods": 1, "deadline": deadline, "target_end": g["end"],
                    "description": f"Cumplir al menos el extremo bajo de la guía de ingresos FY{g['fiscal_year']} ({F.usd(g['low'])})",
                    "rationale": f"Guía oficial publicada el {g['issued']} ({F.usd(g['low'])}–{F.usd(g['high'])})",
                    "evidence": [],
                })
        else:
            out.append({
                "kind": "confirm", "source": "python", "metric": "eps_diluted_fy", "operator": ">=",
                "threshold": g["low"], "periods": 1, "deadline": deadline, "target_end": g["end"],
                "description": f"Cumplir al menos el extremo bajo de la guía de BPA GAAP FY{g['fiscal_year']} ({F.price(g['low'])})",
                "rationale": f"Guía oficial publicada el {g['issued']} ({F.price(g['low'])}–{F.price(g['high'])})",
                "evidence": [],
            })
    return out


# ---------------------------------------------------------------------------
# A2. Coherence table (7-8 checks across all estimates)
# ---------------------------------------------------------------------------

def coherence_table(sc: Dict[str, Dict[str, Any]], b: V.Base, res: Dict[str, Any], lim: Dict[str, Any],
                    hist_cagr: Optional[float], checks: List[Dict[str, Any]], the: Dict[str, Any],
                    tracking_ok: bool = True, run_rate_rev: Optional[float] = None) -> List[Dict[str, Any]]:
    """Builds the coherence table (Round 6 A2 + Round 7 B1) shown in question 8 detail."""
    cfg_c = load()["coherence"]
    scen = res.get("scenarios") or {}
    g = {k: scen[k]["revenue_growth"] for k in SCENARIOS}
    g_br = {k: (scen[k]["year2_5_cagr"] if scen[k].get("half_life_years") is not None and scen[k].get("year2_5_cagr") is not None
                else scen[k]["revenue_growth"]) for k in SCENARIOS}
    m = {k: scen[k]["fcf_margin"] for k in SCENARIOS}
    v = {k: scen[k]["range"]["mid"] for k in SCENARIOS}
    just = (the or {}).get("coherence_justification") or {}

    # 1. Strict order
    ord_ok = g["bear"] < g["base"] < g["bull"] and m["bear"] < m["base"] < m["bull"] and v["bear"] < v["base"] < v["bull"]
    rows = [{
        "check": "Orden de escenarios",
        "status": "ok" if ord_ok else "aviso",
        "detail": (f"crecimiento {F.pct(g['bear'])} < {F.pct(g['base'])} < {F.pct(g['bull'])}; "
                   f"margen {F.pct(m['bear'])} < {F.pct(m['base'])} < {F.pct(m['bull'])}; "
                   f"valor {F.price(v['bear'], 0)} < {F.price(v['base'], 0)} < {F.price(v['bull'], 0)}"),
    }]

    # 2. Base rates (percentiles of bear, base and bull; Round 7 A3: check, no auto-reject on growth)
    br_parts, br_status = [], "ok"
    for k, label in (("bear", "bajista"), ("base", "normal"), ("bull", "alcista")):
        gp = BR.percentile(lim["growth"], g_br[k]) if lim.get("growth") else None
        mp = BR.percentile(lim["margin"], m[k] - b.margin) if lim.get("margin") else None
        br_parts.append(f"{label}: crec. p{F.num(gp * 100, 0) if gp is not None else '?'} / margen p{F.num(mp * 100, 0) if mp is not None else '?'}")
        if (gp is not None and gp > load()["base_rates"]["justify_percentile"]) or (mp is not None and mp > load()["base_rates"]["justify_percentile"]):
            br_status = "justificado"
    br_note = " (años 2–5; solo supervivientes; >p90 requiere cita, crecimiento sin rechazo automático)" if not load()["base_rates"].get("reject_growth", True) else " (solo supervivientes; >p90 requiere cita, >p97 se rechaza)"
    if lim.get("growth") and lim["growth"].get("note"):
        br_note += f" · {lim['growth']['note']}"
    rows.append({
        "check": "Tasas base del universo",
        "status": br_status,
        "detail": "; ".join(br_parts) + br_note,
    })

    # 2b. Current run-rate vs Year 1 normal (Round 7 B1)
    base_row1 = (scen.get("base") or {}).get("rows", [{}])[0] if (scen.get("base") or {}).get("rows") else {}
    if run_rate_rev is not None and base_row1.get("revenue") is not None:
        r1_rev = base_row1["revenue"]
        diff_rr = r1_rev / run_rate_rev - 1 if run_rate_rev > 0 else 0.0
        below_rr = diff_rr < -cfg_c["run_rate_max_below"] - 1e-6
        rr_status = "justificado" if (below_rr and (just.get("run_rate") or {}).get("text")) else ("aviso" if below_rr else "ok")
        rr_detail = f"ingresos año 1 normal ({F.usd(r1_rev)}) frente al ritmo actual ({F.usd(run_rate_rev)}): {F.pct(diff_rr, 1, True)}"
        if rr_status == "justificado":
            rr_detail += f" — {(just.get('run_rate') or {}).get('text')}"
        rows.append({"check": "Ritmo actual (año 1 normal)", "status": rr_status, "detail": rr_detail})

    # 3. Guidance vs Year 1 normal
    ag = active_guidance(checks, b.as_of)
    g_parts, g_status = [], "ok"
    dev_lim = cfg_c["guidance_max_deviation"]
    for mk, key, fmt_fn in (("revenue", "revenue", F.usd), ("eps_gaap", "eps", F.price)):
        if mk in ag and base_row1.get(key) is not None:
            mid_g = (ag[mk]["low"] + ag[mk]["high"]) / 2
            dev = base_row1[key] / mid_g - 1 if mid_g else 0.0
            lbl = "ingresos" if mk == "revenue" else "BPA GAAP"
            g_parts.append(f"{lbl} año 1 ({fmt_fn(base_row1[key])}) frente a guía FY{ag[mk]['fiscal_year']} ({fmt_fn(mid_g)}): {F.pct(dev, 1, True)}")
            if abs(dev) > dev_lim:
                g_status = "justificado" if (just.get("guidance") or {}).get("text") else "aviso"
    rows.append({
        "check": "Guía en vigor (año 1 normal)",
        "status": g_status if g_parts else "sin dato",
        "detail": ("; ".join(g_parts) + (f" — {(just.get('guidance') or {}).get('text')}" if g_status == "justificado" else ""))
                  if g_parts else "sin guía anual vigente para comparar",
    })

    # 4. Own 3-year history vs normal growth
    if hist_cagr is not None:
        ratio = g["base"] / hist_cagr if hist_cagr > 0 else None
        flip = hist_cagr > 0 and g["base"] < 0
        flagged = (ratio is not None and ratio > cfg_c["history_max_growth_ratio"]) or flip
        h_status = "justificado" if (flagged and (just.get("history") or {}).get("text")) else ("aviso" if flagged else "ok")
        h_detail = f"crecimiento normal {F.pct(g['base'])} frente a CAGR de {cfg_c['history_growth_years']} años {F.pct(hist_cagr)}"
        if h_status == "justificado":
            h_detail += f" — {(just.get('history') or {}).get('text')}"
    else:
        h_status, h_detail = "sin dato", "sin historial suficiente de 3 años"
    rows.append({"check": "Historia propia (3 años)", "status": h_status, "detail": h_detail})

    # 5. Reinvestment / DCF coherence
    coh = res.get("coherence") or {}
    if not coh.get("measurable"):
        r_status, r_detail = "no medible", f"reinversión neta {F.pct(coh.get('reinvestment_rate'))} (< {F.pct(coh.get('min_reinvestment_rate'))})"
    elif coh.get("warnings"):
        r_status = "aviso"
        r_detail = f"histórico {F.price(coh['historical_sales_to_capital'], 2)}/$; aviso en {', '.join(coh['warnings'])}"
    else:
        r_status = "ok"
        r_detail = f"histórico {F.price(coh['historical_sales_to_capital'], 2)}/$; los tres escenarios dentro del límite ({F.num(coh['limit_ratio'], 0)}×)"
    rows.append({"check": "Reinversión (coherencia DCF)", "status": r_status, "detail": r_detail})

    # 6. Tracking skeleton
    rows.append({
        "check": "Seguimiento (hitos, invalidación y señales)",
        "status": "ok" if tracking_ok else "aviso",
        "detail": "hitos entre bajista y normal, invalidación en bajista o por debajo, señales ordenadas por escenario"
                  if tracking_ok else "alguna regla queda fuera del esqueleto de los tres caminos",
    })

    # 7. What the price discounts (informative)
    rev_g = (scen.get("price") or {}).get("revenue_growth")
    if rev_g is None:
        p_detail = "DCF inverso no calculable"
    elif rev_g < g["bear"]:
        p_detail = f"descuenta {F.pct(rev_g)}, por debajo del escenario bajista ({F.pct(g['bear'])})"
    elif rev_g < g["base"]:
        p_detail = f"descuenta {F.pct(rev_g)}, entre el bajista ({F.pct(g['bear'])}) y el normal ({F.pct(g['base'])})"
    elif rev_g < g["bull"]:
        p_detail = f"descuenta {F.pct(rev_g)}, entre el normal ({F.pct(g['base'])}) y el alcista ({F.pct(g['bull'])})"
    else:
        p_detail = f"descuenta {F.pct(rev_g)}, por encima del escenario alcista ({F.pct(g['bull'])})"
    rows.append({"check": "Lo que descuenta el precio", "status": "informativo", "detail": p_detail})
    return rows


# ---------------------------------------------------------------------------
# C. Expected vs actual path
# ---------------------------------------------------------------------------

def compare_path(base_info: Dict[str, Any], proj: Dict[str, List[Dict[str, Any]]],
                 ser: Dict[str, List[Tuple[str, float]]]) -> Dict[str, Any]:
    """Compares actual quarterly TTM revenue and FCF-SBC margin against the interpolated bear/base/bull paths."""
    tcfg = load()["tracking"]
    as_of = base_info.get("as_of")
    rev0, m0 = base_info.get("revenue"), base_info.get("margin")
    if not (as_of and rev0 and m0 is not None and all(proj.get(k) for k in SCENARIOS)):
        return {"new_quarters": 0, "closest": None, "below_bear_quarters": 0, "quarters": [], "note": "sin proyección disponible"}
    rev_map = dict(ser.get("revenue_ttm") or [])
    m_map = dict(ser.get("fcf_after_sbc_margin_ttm") or [])
    dates = sorted([d for d in rev_map if d > as_of and d in m_map])
    if not dates:
        return {
            "new_quarters": 0, "closest": None, "below_bear_quarters": 0,
            "latest_as_of": as_of, "actual_revenue": rev0, "actual_margin": m0,
            "quarters": [], "note": f"sin trimestres nuevos desde el análisis (datos a {as_of})",
        }
    q_rows = []
    for d in dates:
        ra, ma = rev_map[d], m_map[d]
        exp = {k: interpolate(as_of, rev0, m0, proj[k], d) for k in SCENARIOS}
        rev_scale = max(abs(exp["base"][0] - exp["bear"][0]), 0.05 * exp["base"][0], 1.0)
        m_scale = max(abs(exp["base"][1] - exp["bear"][1]), tcfg["path_margin_scale_min"])
        dists = {k: (abs(ra - exp[k][0]) / rev_scale + abs(ma - exp[k][1]) / m_scale) / 2 for k in SCENARIOS}
        closest = min(dists, key=dists.get)
        # Below bear: both below bear, or weighted score clearly below bear
        score_rev = (ra - exp["bear"][0]) / rev_scale
        score_m = (ma - exp["bear"][1]) / m_scale
        below_bear = (ra < exp["bear"][0] and ma < exp["bear"][1]) or (score_rev + score_m < tcfg["path_below_bear_score"])
        q_rows.append({
            "period_end": d, "actual_revenue": ra, "actual_margin": ma,
            "expected": {k: {"revenue": exp[k][0], "margin": exp[k][1]} for k in SCENARIOS},
            "closest": closest, "below_bear": below_bear,
            "vs_base_rev": ra / exp["base"][0] - 1 if exp["base"][0] else None,
            "vs_base_margin": ma - exp["base"][1],
        })
    trailing_below = 0
    for r in reversed(q_rows):
        if r["below_bear"]:
            trailing_below += 1
        else:
            break
    last = q_rows[-1]
    return {
        "new_quarters": len(q_rows), "closest": last["closest"], "below_bear_quarters": trailing_below,
        "latest_as_of": last["period_end"], "actual_revenue": last["actual_revenue"], "actual_margin": last["actual_margin"],
        "vs_base_rev": last["vs_base_rev"], "vs_base_margin": last["vs_base_margin"],
        "quarters": q_rows,
        "note": (f"último trimestre {last['period_end']}: más cerca del escenario "
                 f"{ {'bear': 'bajista', 'base': 'normal', 'bull': 'alcista'}[last['closest']] } "
                 f"(ingresos {F.pct(last['vs_base_rev'], 1, True)} y margen {F.pts(last['vs_base_margin'], 1, True)} frente al normal)"),
    }


# ---------------------------------------------------------------------------
# D. Latest price, recalculated return, thesis state & exit alert level
# ---------------------------------------------------------------------------

_SNAP_PRICE_CACHE: Dict[str, Dict[str, float]] = {}


def _snapshot_prices(path: Path) -> Dict[str, float]:
    key = str(path)
    if key in _SNAP_PRICE_CACHE:
        return _SNAP_PRICE_CACHE[key]
    prices: Dict[str, float] = {}
    try:
        import pandas as pd

        # Long format written by `federales fetch market`: one row per (canonical_ticker, field_id)
        df = pd.read_parquet(path, columns=["canonical_ticker", "field_id", "value"])
        cur = df[df["field_id"] == "current_price"]
        for sym, val in zip(cur["canonical_ticker"], cur["value"]):
            if isinstance(sym, str) and pd.notna(val) and float(val) > 0:
                prices[sym.upper()] = float(val)
    except Exception:
        pass
    _SNAP_PRICE_CACHE[key] = prices
    return prices


def latest_price(ticker: str, cutoff: str, fallback_price: Optional[float],
                 fallback_date: Optional[str]) -> Tuple[Optional[float], Optional[str], str]:
    """Most recent price <= cutoff without network: the daily close kept by the last update (Cartera,
    Watchlist and DEEP companies) or the frozen FAST market snapshots, whichever is newer, never older
    than the analysis price; falls back to the analysis price otherwise."""
    from src.fetch.market_data import closed_cutoff
    from src.portfolio.market import _read_market_cache, latest_close

    floor = str(fallback_date)[:10] if fallback_date else ""
    best: Optional[Tuple[float, str, str]] = None
    try:
        px, dt = latest_close(_read_market_cache(ticker.upper(), closed_cutoff(cutoff)))
    except Exception:
        px, dt = None, None
    if px and px > 0 and dt and dt >= floor:
        best = (px, dt, f"cierre diario guardado ({dt})")
    folder = settings.DATA_DIR / "market_data"
    if folder.is_dir():
        snaps = []
        for p in folder.glob("preliminary_market_data_snapshot_*.parquet"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})\.parquet$", p.name)
            if m and m.group(1) <= cutoff and m.group(1) >= floor and (best is None or m.group(1) > best[1]):
                snaps.append((m.group(1), p))
        tk = ticker.upper()
        for snap_date, path in sorted(snaps, reverse=True):
            px = _snapshot_prices(path).get(tk)
            if px is not None:
                return px, snap_date, f"instantánea de mercado FAST ({snap_date})"
    if best is not None:
        return best
    return fallback_price, fallback_date, "precio guardado del análisis (sin instantánea posterior)"


def recalculate_return(base_info: Dict[str, Any], net_debt: Optional[float], sc_data: Dict[str, Any],
                       pol: V.Policy, price: Optional[float]) -> Optional[float]:
    """Recalculates weighted implied annual return at `price` using the stored scenarios."""
    if not (price and base_info.get("revenue") and base_info.get("margin") is not None and base_info.get("shares") and net_debt is not None):
        return None
    if not all(k in sc_data for k in SCENARIOS):
        return None
    b = V.Base(revenue=base_info["revenue"], margin=base_info["margin"], net_debt=net_debt,
               shares=base_info["shares"], price=price, as_of=base_info.get("as_of"))
    three = {}
    for k in SCENARIOS:
        s = sc_data[k]
        tg = s.get("terminal_growth")
        mt = s.get("margin_terminal")
        if s.get("half_life_years") is not None and s.get("year1_growth") is not None:
            three[k] = (s["year1_growth"], s["fcf_margin"], s["half_life_years"], tg, s.get("recovery_growth"), mt)
        else:
            three[k] = (s["revenue_growth"], s["fcf_margin"], None, tg, None, mt)
    raw_probs = {k: sc_data[k].get("probability") for k in SCENARIOS}
    if (
        all(isinstance(raw_probs[k], (int, float)) and raw_probs[k] > 0 for k in SCENARIOS)
        and abs(sum(raw_probs.values()) - 1.0) < 0.02
    ):
        probs = {k: float(raw_probs[k]) for k in SCENARIOS}
    else:
        probs = load()["valuation"]["scenario_probabilities"]
    return V.implied_return(b, three, pol, probs)


def _invalidation_group_summary(metrics: Optional[List[str]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Classify triggered company-specific invalidation metrics into demand vs profitability/cash groups."""
    groups = cfg["invalidation_cross_groups"]
    dem_set = set(groups.get("demand") or groups.get("demanda") or ())
    prof_set = set(groups.get("profitability_cash") or groups.get("rentabilidad_caja") or ())
    uniq = list(dict.fromkeys(metrics or []))
    dem = [m for m in uniq if m in dem_set]
    prof = [m for m in uniq if m in prof_set]
    other = [m for m in uniq if m not in dem_set and m not in prof_set]
    groups_hit = [g for g, hs in (("demand", dem), ("profitability_cash", prof), ("other", other)) if hs]
    return {
        "demand_hits": dem,
        "profit_hits": prof,
        "other_hits": other,
        "groups_hit": groups_hit,
        "cross_confirmed": bool(dem) and bool(prof),
    }


def assess_alert(price: Optional[float], bull_mid: Optional[float], weighted_return: Optional[float],
                 discount_rate: float, inv_triggered: int, missed: int, met: int,
                 path_info: Dict[str, Any], heading: Optional[str],
                 has_amber_or_red: bool,
                 new_critical_reds: int = 0,
                 new_critical_red_labels: Optional[List[str]] = None,
                 inv_triggered_metrics: Optional[List[str]] = None) -> Dict[str, Any]:
    """Computes thesis_state and exit alert level (0..4) from config/deep.json `tracking` rules.

    Company-specific invalidation rules follow the cross-group confirmation rule validated on 2012-2026:
      - Only 1 group broken (e.g. demand OR profitability/cash alone) -> monitoring warning Level 1-2 (`debilitada`).
      - Both demand AND profitability/cash broken simultaneously -> strong exit alert Level 3 (`rota`),
        or Level 4 if combined with severe path/milestone failure.
    Price side triggers Level 3 (return < discount_rate) and Level 4 (price >= bull_mid)."""
    cfg = load()["tracking"]
    # Price side
    price_level, price_why = 0, None
    if price is not None and bull_mid is not None and price >= bull_mid:
        price_level, price_why = 4, f"precio ({F.price(price)}) alcanza el valor alcista ({F.price(bull_mid, 0)})"
    elif weighted_return is not None and weighted_return < discount_rate:
        price_level, price_why = 3, f"rentabilidad implícita ({F.pct(weighted_return)}) por debajo de la tasa exigida ({F.pct(discount_rate)})"

    # Thesis side (company-specific rules with cross-group confirmation + path/milestones)
    below_q = path_info.get("below_bear_quarters", 0)
    closest = path_info.get("closest")
    new_q = path_info.get("new_quarters", 0)
    crit_l2 = cfg["new_critical_reds_level_2"]
    crit_l3 = cfg["new_critical_reds_level_3"]
    crit_names = ", ".join((new_critical_red_labels or [])[:3])
    inv_info = _invalidation_group_summary(inv_triggered_metrics, cfg)
    cross_confirmed = inv_info["cross_confirmed"]
    thesis_level, thesis_state, thesis_why = 0, "intact", None
    if cross_confirmed:
        severe_extra = missed >= cfg["missed_milestones_level_3"] or below_q >= cfg["path_bear_quarters_level_3"]
        thesis_level = 4 if severe_extra else 3
        thesis_state = "broken"
        thesis_why = (
            f"doble confirmación cruzada: demanda ({', '.join(inv_info['demand_hits'])}) "
            f"y rentabilidad/caja ({', '.join(inv_info['profit_hits'])}) deterioradas a la vez"
        )
    elif missed >= cfg["missed_milestones_level_3"] or below_q >= cfg["path_bear_quarters_level_3"] or new_critical_reds >= crit_l3:
        thesis_level, thesis_state = 3, "weakened"
        if new_critical_reds >= crit_l3:
            thesis_why = f"{new_critical_reds} nuevas señales críticas de la estrategia en rojo" + (f" ({crit_names})" if crit_names else "")
        elif missed >= cfg["missed_milestones_level_3"]:
            thesis_why = f"{missed} hitos vencidos"
        else:
            thesis_why = f"camino real por debajo del bajista durante {below_q} trimestres"
    elif (
        (inv_triggered >= 1 and (inv_triggered >= 2 or missed >= cfg["missed_milestones_level_2"] or (new_q > 0 and closest == "bear") or heading == "bear"))
        or missed >= cfg["missed_milestones_level_2"]
        or (new_q > 0 and closest == "bear")
        or heading == "bear"
        or new_critical_reds >= crit_l2
    ):
        thesis_level, thesis_state = 2, "weakened"
        if inv_triggered >= 1:
            g_lbl = ", ".join(inv_info["groups_hit"]) if inv_info["groups_hit"] else "1 grupo"
            m_lbl = ", ".join(inv_triggered_metrics or [])
            thesis_why = (
                f"aviso de vigilancia (1 grupo roto: {g_lbl}"
                + (f" — {m_lbl}" if m_lbl else "")
                + "; sin doble confirmación cruzada)"
            )
        elif new_critical_reds >= crit_l2:
            thesis_why = f"nueva señal crítica de la estrategia en rojo" + (f" ({crit_names})" if crit_names else "")
        elif missed >= cfg["missed_milestones_level_2"]:
            thesis_why = f"{missed} hito vencido"
        elif closest == "bear":
            thesis_why = "camino real más cerca del bajista que del normal"
        else:
            thesis_why = "señales de escenario apuntan al bajista"
    elif inv_triggered >= 1:
        thesis_level, thesis_state = 1, "weakened"
        g_lbl = ", ".join(inv_info["groups_hit"]) if inv_info["groups_hit"] else "1 grupo"
        m_lbl = ", ".join(inv_triggered_metrics or [])
        thesis_why = (
            f"tesis debilitada — bloquea promediación hasta revisar (1 criterio en un solo grupo: {g_lbl}"
            + (f" — {m_lbl}" if m_lbl else "")
            + "; sin doble confirmación cruzada)"
        )
    elif met >= 1 and missed == 0 and new_critical_reds == 0 and (closest in ("base", "bull") or heading in ("base", "bull")):
        thesis_state = "strengthened"
        if has_amber_or_red:
            thesis_level, thesis_why = 1, "señales de la lista de la trampa en ámbar o rojo"
    elif has_amber_or_red:
        thesis_level, thesis_why = 1, "señales de la lista de la trampa en ámbar o rojo"

    level = max(price_level, thesis_level)
    if level == 0:
        cause = "none"
    elif price_level == level and thesis_level == level:
        cause = "both"
    elif price_level > thesis_level:
        cause = "price"
    else:
        cause = "thesis"
    reasons = [x for x in (price_why, thesis_why) if x]
    from src import i18n
    alert_labels = i18n.pick_map(cfg, "alert_levels")
    return {
        "thesis_state": thesis_state,
        "alert_level": level,
        "alert_label": alert_labels[str(level)],
        "alert_cause": cause,
        "price_level": price_level,
        "thesis_level": thesis_level,
        "reason": "; ".join(reasons) or i18n.choose(
            "sin cambios relevantes (revisión inicial o periódica)",
            "no material changes (initial or periodic review)",
        ),
    }


# ---------------------------------------------------------------------------
# Evaluating milestones + running `federales deep check`
# ---------------------------------------------------------------------------

def evaluate_milestone(rule: Dict[str, Any], ser: Dict[str, List[Tuple[str, float]]],
                       cutoff: str, analysis_cutoff: str) -> Tuple[str, List[Tuple[str, float]]]:
    """Evaluates a confirmation milestone (`kind='confirm'`) → PENDING | MET | MISSED."""
    pts = ser.get(rule["metric"], [])
    deadline = rule.get("deadline") or ""
    if rule.get("source") == "python":
        # Target period end is deadline minus filing_grace_days
        grace = load()["milestones"]["filing_grace_days"]
        target_end = (_d(deadline) - timedelta(days=grace)).isoformat() if deadline else analysis_cutoff
        eligible = [(e, v) for e, v in pts if e >= target_end and (_d(e) - _d(target_end)).days <= 120]
        if not eligible:
            return ("MISSED" if deadline and cutoff > deadline else "PENDING"), pts[:1]
        e, v = eligible[-1]  # earliest report covering target_end
        if INV.OPS[rule["operator"]](v, rule["threshold"]):
            return "MET", [(e, v)]
        return ("MISSED" if deadline and cutoff > deadline else "PENDING"), [(e, v)]
    # Thesis milestone: needs `periods` consecutive quarters after analysis (or latest) meeting condition
    status, last = INV.evaluate(rule, pts)
    if status == "TRIGGERED":
        # Only mark MET if the latest observation is strictly after the analysis cutoff (real confirmation)
        # or if no newer quarter is required yet we stay PENDING until new data arrives
        if last and last[0][0] > analysis_cutoff:
            return "MET", last
        return ("MISSED" if deadline and cutoff > deadline else "PENDING"), last
    return ("MISSED" if deadline and cutoff > deadline else "PENDING"), last


def _check_review_text(answer: Dict[str, Any], vals: Dict[str, str]) -> List[str]:
    from src.deep import write as W

    cfg = load()["writing"]
    text = answer.get("text")
    if not isinstance(text, str) or not text.strip():
        return ["text: falta el texto de la revisión"]
    errors: List[str] = []
    for m in W.MARKER.finditer(text):
        k = m.group(1)
        if k not in vals:
            errors.append(f"text: el marcador {{{k}}} no existe")
    stray = W.stray_numbers(text)
    if stray:
        errors.append(f"text: cifras escritas a mano fuera de un marcador: {', '.join(stray[:6])}")
    from src import i18n
    low = text.lower()
    for w in i18n.pick_list(cfg, "forbidden_words"):
        if re.search(rf"\b{re.escape(w)}\b", low):
            errors.append(f"text: no se usa la palabra «{w}»")
    lo, hi = cfg["sentences"]["review"]
    n = W.sentences(text)
    if not lo <= n <= hi:
        errors.append(f"text: tiene {n} frases; deben ser de {lo} a {hi}")
    return errors


def _review_narrative(conn: sqlite3.Connection, a: sqlite3.Row, cutoff: str, assessment: Dict[str, Any],
                      path_info: Dict[str, Any], price: Optional[float], price_src: str,
                      w_ret: Optional[float], discount_rate: float, bull_mid: Optional[float],
                      rules_summary: Dict[str, Any], prev: Optional[sqlite3.Row]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Returns (llm_key, template, filled_text); (None, None, None) while waiting for the skill."""
    from src.contracts import normalize_thesis_state
    from src.deep import write as W
    from src.labels import thesis_state_word

    prev_ts = normalize_thesis_state(prev["thesis_state"], default="") if prev is not None else None
    cur_ts = normalize_thesis_state(assessment["thesis_state"], default="")
    need_llm = prev is None or prev_ts != cur_ts or prev["alert_level"] != assessment["alert_level"]
    if not need_llm:
        note = f"Sin cambios desde la revisión anterior ({prev['cutoff']}): estado {thesis_state_word(cur_ts)}, nivel {assessment['alert_level']} ({assessment['alert_label']})."
        return None, note, note
    from src.deep import llm
    a_mode = a["mode"] if "mode" in a.keys() else "llm"
    if not llm.is_llm_enabled(conn) or a_mode == "mechanical":
        prefix = "Revisión mecánica (sin LLM)" if not llm.is_llm_enabled(conn) else "Revisión mecánica de análisis sin LLM"
        note = (f"{prefix}: estado {thesis_state_word(cur_ts)}, nivel {assessment['alert_level']} "
                f"({assessment['alert_label']}). {assessment['reason'][:1].upper()}{assessment['reason'][1:]}.")
        return None, note, note
    vals = {
        "R:price": F.price(price) or "sin dato",
        "R:analysis_price": F.price(a["price"]) or "sin dato",
        "R:implied_return": F.pct(w_ret) or "sin dato",
        "R:discount_rate": F.pct(discount_rate),
        "R:bull_value": F.price(bull_mid, 0) or "sin dato",
        "R:inv_triggered": str(rules_summary["inv_triggered"]),
        "R:inv_total": str(rules_summary["inv_total"]),
        "R:milestones_met": str(rules_summary["met"]),
        "R:milestones_missed": str(rules_summary["missed"]),
        "R:milestones_pending": str(rules_summary["pending"]),
        "R:alert_level": str(assessment["alert_level"]),
    }
    if path_info.get("vs_base_rev") is not None:
        vals["R:path_vs_base_rev"] = F.pct(path_info["vs_base_rev"], 1, True)
    if path_info.get("vs_base_margin") is not None:
        vals["R:path_vs_base_margin"] = F.pts(path_info["vs_base_margin"], 1, True)
    markers_text = "\n".join(f"- {{{k}}} = {v}" for k, v in vals.items())
    prev_text = (f"Revisión anterior ({prev['cutoff']}): estado {prev['thesis_state']}, nivel {prev['alert_level']} ({prev['alert_label']})."
                 if prev else "Es la primera revisión de este análisis.")
    cfg = load()["writing"]
    user = prompt("review.md").format(
        company=a["name"], ticker=a["ticker"], cutoff=cutoff, analysis_cutoff=a["cutoff"],
        prev=prev_text, state=assessment["thesis_state"], level=assessment["alert_level"],
        label=assessment["alert_label"], cause=assessment["alert_cause"], reason=assessment["reason"],
        price_src=price_src, path_note=path_info.get("note", ""),
        markers=markers_text, sentences="–".join(map(str, cfg["sentences"]["review"])),
    )
    key, answer, errors = ask_valid(conn, f"review:{a['ticker']}:{cutoff}", user,
                                    lambda ans: _check_review_text(ans, vals), "review_system.md")
    if answer is None:
        return key, None, None
    tmpl = answer.get("text", "")
    filled = W.fill(tmpl, vals, lambda k: k)
    return key, tmpl, filled


def evaluate_deterministic(
    conn: sqlite3.Connection,
    a: sqlite3.Row,
    cutoff: str,
    price_override: Optional[float] = None,
    price_date_override: Optional[str] = None,
    record_checks: bool = True,
    business_model: Optional[str] = None,
    industry_rows: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Pure Python Layer 1 + Layer 2 deterministic evaluation for one finished analysis (zero LLM)."""
    from src.deep import capital, run as deep_run
    from src.deep.config import profile_signals, strategy_profile
    from src.financials import store

    cf = store.load(a["cik"], cutoff)
    ser = S.series(cf) if cf else {}
    rows, by_scenario = [], {k: [] for k in SCENARIOS}
    inv_triggered = inv_total = met = missed = pending = 0
    inv_triggered_metrics: List[str] = []
    for r in conn.execute("SELECT * FROM rule WHERE analysis_id=? ORDER BY id", (a["id"],)):
        rd = dict(r)
        if r["metric"] == "eps_diluted_fy" and cf and rd.get("threshold") is not None:
            # Per-share thresholds were set on the share basis of the analysis; the series is on today's.
            from src.financials.facts import conflicting_class_splits, split_factor_after
            if not conflicting_class_splits(cf.split_events or [], a["cutoff"], cutoff, cover_classes=getattr(cf, "cover_classes", None)):
                rd["threshold"] = float(rd["threshold"]) / split_factor_after(
                    cf.split_events or [], a["cutoff"], cutoff, symbol=a["ticker"]
                )
        if r["kind"] == "confirm":
            status, last = evaluate_milestone(rd, ser, cutoff, a["cutoff"])
            met += status == "MET"
            missed += status == "MISSED"
            pending += status == "PENDING"
        else:
            status, last = INV.evaluate(rd, ser.get(r["metric"], []))
            if r["kind"] == "invalidation":
                inv_total += 1
                if status == "TRIGGERED":
                    inv_triggered += 1
                    inv_triggered_metrics.append(str(r["metric"]))
            elif r["kind"] in by_scenario:
                by_scenario[r["kind"]].append(status)
        if record_checks:
            INV.record(conn, r["id"], cutoff, status, last)
        rows.append({"kind": r["kind"], "source": r["source"], "deadline": r["deadline"],
                     "rule": f"{r['metric']} {r['operator']} {r['threshold']:g} ({r['periods']} periodos)",
                     "status": status, "last": last, "description": r["description"]})

    head = INV.heading(by_scenario)
    num_row = conn.execute("SELECT content FROM result WHERE analysis_id=? AND name='numbers'", (a["id"],)).fetchone()
    num = json.loads(num_row["content"]) if num_row else {}
    base_info = num.get("base") or {}
    proj = {}
    for pr in conn.execute("SELECT * FROM projection WHERE analysis_id=? ORDER BY scenario, year", (a["id"],)):
        proj.setdefault(pr["scenario"], []).append(dict(pr))
    path_info = compare_path(base_info, proj, ser)

    if price_override is not None and price_override > 0:
        cur_price = float(price_override)
        price_as_of = price_date_override or cutoff
        price_src = f"precio de mercado actualizado ({price_as_of})"
    else:
        cur_price, price_as_of, price_src = latest_price(a["ticker"], cutoff, a["price"], a["cutoff"])
    # DEEP per-share figures are on the share basis of the analysis cutoff: a later split is undone on the price
    from src.portfolio.market import split_factor_between
    from src.portfolio.store import splits_for_cik

    split_fac = split_factor_between(
        splits_for_cik(conn, a["cik"], a["ticker"]),
        str(a["cutoff"]),
        str(price_as_of or cutoff),
    )
    px_basis = cur_price * split_fac if cur_price else cur_price
    nd_row = conn.execute("SELECT value FROM signal WHERE analysis_id=? AND name='net_debt'", (a["id"],)).fetchone()
    net_debt = nd_row["value"] if nd_row else None
    pol_d = num.get("policy") or {}
    vcfg = load()["valuation"]
    rate = pol_d.get("discount_rate") or strategy_profile(a["strategy_id"])["scenarios"]["discount_rate"]
    pol = V.Policy(rate, pol_d.get("terminal_growth", vcfg["terminal_growth"]),
                   vcfg["explicit_years"], vcfg["fade_years"])
    w_ret = recalculate_return(base_info, net_debt, num.get("scenarios") or {}, pol, px_basis)
    if w_ret is None:
        w_ret = num.get("weighted_return")
    bull_row = conn.execute("SELECT value_mid FROM scenario WHERE analysis_id=? AND name='bull'", (a["id"],)).fetchone()
    bull_mid = bull_row["value_mid"] if bull_row else None

    sid = a["strategy_id"] if "strategy_id" in a.keys() else ""
    if not sid and "fast_run_id" in a.keys() and a["fast_run_id"]:
        fr = conn.execute("SELECT strategy_id FROM fast_run WHERE id=?", (a["fast_run_id"],)).fetchone()
        sid = fr["strategy_id"] if fr else ""
    prof = strategy_profile(sid)
    tests_cfg = (prof.get("checklist") or {}).get("tests") or {}
    orig_rows = {
        r["name"]: {"name": r["name"], "value": r["value"], "color": r["color"]}
        for r in conn.execute("SELECT name, value, color FROM signal WHERE analysis_id=?", (a["id"],))
    }
    latest_q = max((pts[0][0] for pts in ser.values() if pts), default=None)
    base_as_of = base_info.get("as_of") or a["cutoff"]
    has_new_filings = bool(cf and latest_q and latest_q > base_as_of)

    use_generic_chk = bool((load().get("tracking") or {}).get("use_generic_checklist_in_reviews", False))
    new_crit_labels: List[str] = []
    if has_new_filings and use_generic_chk:
        wanted = profile_signals(prof)
        bm = business_model
        if bm is None and "run_dir" in a.keys() and a["run_dir"]:
            try:
                from src.deep.fast_reader import read_fast_run
                rp = resolve_path(a["run_dir"])
                if rp.is_dir():
                    fr = read_fast_run(rp)
                    match = next((c for c in fr.companies if c.cik == a["cik"]), None)
                    bm = match.classification.get("business_model") if match else None
            except Exception:
                bm = None
        fresh_sigs = S.company_signals(cf, bm)
        if industry_rows is not None:
            own = industry_rows.get(a["cik"]) or S.industry_row({}, cf)
            lbl, ps = deep_run.peers(a["cik"], industry_rows)
            fresh_sigs += S.industry_signals(own, ps, lbl)
        elif (orig_rows.get("revenue_growth_vs_industry") or {}).get("value") is not None:
            fresh_sigs.append(S.Signal("revenue_growth_vs_industry", orig_rows["revenue_growth_vs_industry"]["value"], None, "última referencia de industria guardada"))
        try:
            raw_gaap = capital.raw_facts(a["cik"])
        except Exception:
            raw_gaap = None
        if raw_gaap:
            fresh_sigs += capital.facts_signals(raw_gaap, cf, cutoff)
        shares_val = base_info.get("shares")
        if px_basis and shares_val and net_debt is not None and (wanted & deep_run._VALUE_SIGNALS):
            fresh_sigs += capital.value_signals(
                cf, {"price": float(px_basis), "shares": float(shares_val), "net_debt": float(net_debt)},
                a["ticker"], cutoff, pol.discount_rate,
            )
        fresh_sigs += deep_run.catalog_signals(cf, a["ticker"], cutoff, prof)
        if "structural_slowdown" in wanted:
            slow = S.structural_slowdown(fresh_sigs)
            if slow is not None:
                fresh_sigs.append(slow)
        S.checklist(fresh_sigs, prof)
        fresh_by = {s.name: s for s in fresh_sigs}
        chk_colors = []
        crit_reds_now: List[str] = []
        for tname, tspec in tests_cfg.items():
            sname = tspec["signal"]
            cur_s = fresh_by.get(sname)
            cur_col = cur_s.color if cur_s else (orig_rows.get(sname) or {}).get("color")
            orig_col = (orig_rows.get(sname) or {}).get("color")
            if cur_col:
                chk_colors.append(cur_col)
            if tspec.get("severity", "critical") == "critical" and cur_col == "red":
                lbl = tspec.get("label", tname)
                crit_reds_now.append(lbl)
                if orig_col != "red":
                    new_crit_labels.append(lbl)
        has_amber_or_red = any(c in ("amber", "red") for c in chk_colors)
        st_now = S.evaluate_strengths({**orig_rows, **fresh_by}, prof)
        st_orig = S.evaluate_strengths(orig_rows, prof)
        path_info["strategy_check"] = {
            "review_mode": "dos_capas",
            "latest_period": latest_q,
            "new_critical_reds": new_crit_labels,
            "critical_reds_now": crit_reds_now,
            "strengths_now": f"{sum(x['met'] for x in st_now)}/{len(st_now)}" if st_now else None,
            "strengths_orig": f"{sum(x['met'] for x in st_orig)}/{len(st_orig)}" if st_orig else None,
        }
    else:
        has_amber_or_red = False
        if use_generic_chk:
            test_sigs = {t["signal"] for t in tests_cfg.values()}
            chk_colors = [r["color"] for name, r in orig_rows.items() if name in test_sigs]
            has_amber_or_red = any(c in ("amber", "red") for c in chk_colors)
        path_info["strategy_check"] = {
            "review_mode": "empresa_y_precio" if has_new_filings else "solo_precio",
            "latest_period": latest_q,
            "new_critical_reds": [],
        }

    assessment = assess_alert(px_basis, bull_mid, w_ret, pol.discount_rate, inv_triggered, missed, met,
                              path_info, head, has_amber_or_red,
                              new_critical_reds=len(new_crit_labels),
                              new_critical_red_labels=new_crit_labels,
                              inv_triggered_metrics=inv_triggered_metrics)
    return {
        "rows": rows,
        "by_scenario": by_scenario,
        "heading": head,
        "path_info": path_info,
        "cur_price": cur_price,
        "price_as_of": price_as_of,
        "price_src": price_src,
        "w_ret": w_ret,
        "discount_rate": pol.discount_rate,
        "bull_mid": bull_mid,
        "has_new_filings": has_new_filings,
        "latest_period": latest_q,
        "new_critical_reds": new_crit_labels,
        "rules_summary": {
            "inv_triggered": inv_triggered, "inv_total": inv_total,
            "inv_triggered_metrics": inv_triggered_metrics,
            "met": met, "missed": missed, "pending": pending,
        },
        "assessment": assessment,
    }


def check(conn: sqlite3.Connection, cutoff: str, only: Optional[List[str]] = None,
          strategy: Optional[str] = None) -> List[Dict[str, Any]]:
    """Recomputes rules, milestones, expected vs actual path, latest price, exit alert level and
    records a review for each current (cik, strategy_id) analysis (refreshing Markdown and HTML reports)."""
    from src.deep import report as R
    from src.deep.fast_reader import read_fast_run

    from src.deep.current import current_analyses
    from src import state as _st

    # A past cutoff sees the analyses as they were then (never one made later)
    historical = cutoff < datetime.now(timezone.utc).date().isoformat()
    analyses = current_analyses(conn, cutoff=cutoff if historical else None, only=only, strategy=strategy,
                                exclude_controls=historical)
    rr_cur = conn.execute(
        "INSERT INTO review_run (kind, cutoff, started_at, total_targets) VALUES ('deep_check', ?, ?, ?)",
        (cutoff, _now(), len(analyses)),
    )
    rr_id = int(rr_cur.lastrowid)

    from src.deep import run as deep_run
    ind_cache: Dict[str, Optional[Dict[str, Dict[str, Any]]]] = {}
    # The sector panels only feed the generic checklist of the reviews (off in config/deep.json): skip them
    needs_panels = bool((load().get("tracking") or {}).get("use_generic_checklist_in_reviews", False))
    out = []
    price_only_n, deep_req_n, unchanged_n = 0, 0, 0
    for a in analyses:
        rdir = a["run_dir"] or ""
        if not needs_panels:
            ind_cache[rdir] = None
        elif rdir not in ind_cache:
            ufile = resolve_path(rdir) / "universe.json" if rdir else None
            try:
                ind_cache[rdir] = deep_run._industry_rows(resolve_path(rdir), cutoff) if (ufile and ufile.is_file()) else None
            except Exception:
                ind_cache[rdir] = None
        ev = evaluate_deterministic(conn, a, cutoff, record_checks=True, industry_rows=ind_cache[rdir])
        rows = ev["rows"]
        by_scenario = ev["by_scenario"]
        head = ev["heading"]
        path_info = ev["path_info"]
        cur_price = ev["cur_price"]
        price_as_of = ev["price_as_of"]
        price_src = ev["price_src"]
        w_ret = ev["w_ret"]
        bull_mid = ev["bull_mid"]
        assessment = ev["assessment"]
        rs_sum = ev["rules_summary"]
        path_json = json.dumps(path_info, ensure_ascii=False)
        same_day = conn.execute(
            "SELECT * FROM review WHERE analysis_id=? AND cutoff=? ORDER BY id DESC LIMIT 1",
            (a["id"], cutoff),
        ).fetchone()
        def _same_path(old_raw: Optional[str], new_info: Dict[str, Any]) -> bool:
            if old_raw == path_json:
                return True
            if not old_raw:
                return False
            try:
                old_d = json.loads(old_raw)
            except Exception:
                return False
            if "strategy_check" not in old_d and (new_info.get("strategy_check") or {}).get("review_mode") == "solo_precio":
                return old_d == {k: v for k, v in new_info.items() if k != "strategy_check"}
            return False

        from src.contracts import normalize_alert_cause, normalize_thesis_state
        if (same_day
                and normalize_thesis_state(same_day["thesis_state"], default="") == normalize_thesis_state(assessment["thesis_state"], default="")
                and same_day["alert_level"] == assessment["alert_level"]
                and normalize_alert_cause(same_day["alert_cause"], default="") == normalize_alert_cause(assessment["alert_cause"], default="")
                and same_day["reason"] == assessment["reason"]
                and same_day["price"] == cur_price
                and _same_path(same_day["path_detail"], path_info)):
            filled = same_day["text"]
        else:
            prev = conn.execute(
                "SELECT * FROM review WHERE analysis_id=? AND cutoff<? ORDER BY id DESC LIMIT 1",
                (a["id"], cutoff),
            ).fetchone()
            llm_key, tmpl, filled = _review_narrative(conn, a, cutoff, assessment, path_info, cur_price, price_src,
                                                      w_ret, ev["discount_rate"], bull_mid, rs_sum, prev)
            if tmpl is None:
                out.append({"ticker": a["ticker"], "analysis_id": a["id"], "status": "waiting",
                            "assessment": assessment, "heading": head, "rules": rows,
                            "signposts": {k: f"{sum(s == 'TRIGGERED' for s in v)}/{len(v)}" for k, v in by_scenario.items() if v}})
                continue
            from src.deep import llm as _llm
            from src.deep.current import pending_llm_triggers

            a_mode = a["mode"] if "mode" in a.keys() else "llm"
            rev_mode = "llm" if (_llm.is_llm_enabled(conn) and a_mode == "llm") else "mechanical"
            needs_llm = 1 if pending_llm_triggers(conn, a["cik"], a["strategy_id"]) else 0
            if same_day:
                conn.execute(
                    "UPDATE review SET reviewed_at=?, reason=?, thesis_state=?, alert_level=?, alert_label=?, "
                    "alert_cause=?, price=?, price_as_of=?, implied_return=?, path_closest=?, path_detail=?, "
                    "template=?, text=?, llm_key=?, mode=?, needs_llm_review=? WHERE id=?",
                    (_now(), assessment["reason"], assessment["thesis_state"], assessment["alert_level"],
                     assessment["alert_label"], assessment["alert_cause"], cur_price, price_as_of, w_ret,
                     path_info.get("closest"), path_json, tmpl, filled, llm_key, rev_mode, needs_llm, same_day["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO review (analysis_id, cik, reviewed_at, cutoff, reason, thesis_state, alert_level, alert_label, "
                    "alert_cause, price, price_as_of, implied_return, path_closest, path_detail, template, text, llm_key, mode, needs_llm_review) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (a["id"], a["cik"], _now(), cutoff, assessment["reason"], assessment["thesis_state"],
                     assessment["alert_level"], assessment["alert_label"], assessment["alert_cause"],
                     cur_price, price_as_of, w_ret, path_info.get("closest"),
                     path_json, tmpl, filled, llm_key, rev_mode, needs_llm),
                )
            conn.commit()
        if (a["mode"] if "mode" in a.keys() else "llm") == "llm" and a["run_dir"] and resolve_path(a["run_dir"]).is_dir():
            try:
                R.write(conn, a["id"], read_fast_run(str(resolve_path(a["run_dir"]))))
            except Exception:
                pass
        out.append({
            "ticker": a["ticker"], "analysis_id": a["id"], "status": "done",
            "assessment": assessment, "heading": head, "path": path_info, "text": filled,
            "price": cur_price, "price_as_of": price_as_of, "price_src": price_src, "implied_return": w_ret,
            "rules": rows, "milestones": rs_sum,
            "signposts": {k: f"{sum(s == 'TRIGGERED' for s in v)}/{len(v)}" for k, v in by_scenario.items() if v},
        })
        from src.db import upsert as _upsert
        if int(assessment["alert_level"] or 0) >= 2:
            outcome = "deep_required"
            deep_req_n += 1
        elif cur_price is not None:
            outcome = "price_only"
            price_only_n += 1
        else:
            outcome = "unchanged"
            unchanged_n += 1
        _upsert(
            conn,
            "review_run_item",
            {
                "review_run_id": rr_id,
                "cik": a["cik"],
                "strategy_id": a["strategy_id"],
                "ticker": a["ticker"] or a["cik"],
                "outcome": outcome,
                "detail": assessment.get("reason") or "",
                "price_usd": cur_price,
                "expected_return": w_ret,
            },
            ["review_run_id", "cik", "strategy_id"],
        )
        _st.sync_pair_state(conn, a["cik"], a["strategy_id"], as_of=cutoff, commit=False)
    conn.execute(
        "UPDATE review_run SET finished_at=?, price_only_count=?, deep_required_count=?, unchanged_count=? WHERE id=?",
        (_now(), price_only_n, deep_req_n, unchanged_n, rr_id),
    )
    conn.commit()
    return out
