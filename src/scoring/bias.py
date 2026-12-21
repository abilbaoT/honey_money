"""Bias report of a FAST run: selected companies vs survivors vs strategy universe.

Measures whether a strategy selects the kind of business it claims to seek: size, growth,
sector concentration, dividend & shareholder yield, valuation yields and quality.
"""
import statistics
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional


def _med(xs: Iterable[Optional[float]]) -> Optional[float]:
    vals = [float(x) for x in xs if x is not None]
    return round(statistics.median(vals), 4) if vals else None


def _mean(xs: Iterable[Optional[float]]) -> Optional[float]:
    vals = [float(x) for x in xs if x is not None]
    return round(statistics.mean(vals), 4) if vals else None


def _profile_val(row: Dict[str, Any], key: str) -> Optional[float]:
    pm = row.get("profile_metrics") or {}
    if key in pm:
        return pm[key]
    if key == "market_cap":
        inp = (row.get("inputs") or {}).get("valuation:market_cap")
        return inp[0] if inp else None
    return None


def _group_stats(uni_rows: List[Dict[str, Any]], rec_by_ticker: Dict[str, Dict[str, Any]],
                 yield_ids: List[str]) -> Dict[str, Any]:
    n = len(uni_rows)
    if not n:
        return {"count": 0}
    mc = [_profile_val(r, "market_cap") for r in uni_rows]
    rev3 = [_profile_val(r, "revenue_cagr_3y") for r in uni_rows]
    revy = [_profile_val(r, "revenue_growth_ttm_yoy") for r in uni_rows]
    div_raw = [_profile_val(r, "dividend_yield_ttm") for r in uni_rows]
    div_zero = [0.0 if v is None else v for v in div_raw]
    payers = sum(1 for v in div_raw if v is not None and v > 0)
    sh = [_profile_val(r, "shareholder_yield_ttm") for r in uni_rows]
    sectors = Counter(str((r.get("classification") or {}).get("industry") or "Other") for r in uni_rows)
    sector_dist = {k: {"count": v, "share": round(v / n, 3)} for k, v in sectors.most_common()}

    recs = [rec_by_ticker[r["ticker"]] for r in uni_rows if r["ticker"] in rec_by_ticker]
    q_med = _med(x["quality"]["score"] for x in recs) if recs else None
    v_med = _med(x["valuation"]["score"] for x in recs) if recs else None
    yields = {}
    for yid in yield_ids:
        vals = []
        for r in uni_rows:
            x = rec_by_ticker.get(r["ticker"])
            if x is not None:
                yv = (x["valuation"].get("yields") or {}).get(yid, {}).get("value")
            else:
                inp = (r.get("inputs") or {}).get(f"yield:{yid}")
                yv = inp[0] if inp else None
            if yv is not None:
                vals.append(yv)
        yields[yid] = _med(vals)

    return {
        "count": n,
        "market_cap_usd_median": _med(mc),
        "revenue_cagr_3y_median": _med(rev3),
        "revenue_growth_ttm_yoy_median": _med(revy),
        "dividend_payers_share": round(payers / n, 3),
        "dividend_yield_median": _med(div_zero),
        "dividend_yield_mean": _mean(div_zero),
        "shareholder_yield_median": _med(sh),
        "quality_median": q_med,
        "valuation_median": v_med,
        "yields_median": yields,
        "sectors": sector_dist,
    }


def compute(uni: List[Dict[str, Any]], records: List[Dict[str, Any]], strat: Dict[str, Any]) -> Dict[str, Any]:
    """Compare selected companies, mandate survivors and the full strategy universe."""
    rec_by_ticker = {x["ticker"]: x for x in records}
    selected_tickers = {x["ticker"] for x in records if x["selection"]["selected"]}
    manual_tickers = {x["ticker"] for x in records if x["selection"].get("gate") == "manual"}
    survivor_tickers = set(rec_by_ticker)
    yield_ids = list(strat["valuation"]["yields"])

    # Also evaluate universe yields with the exact same required_return / floor scaling used in scoring
    from src.scoring.valuation import _yield
    floor = strat["valuation"].get("ev_floor_to_market_cap")
    uni_scaled = []
    for r in uni:
        scaled = {yid: _yield(r, yid, yspec, floor) for yid, yspec in strat["valuation"]["yields"].items()
                  if f"yield:{yid}" in (r.get("inputs") or {})}
        uni_scaled.append((r, scaled))

    def _stats_for(subset):
        rows = [r for r, _ in subset]
        st = _group_stats(rows, rec_by_ticker, yield_ids)
        if st["count"]:
            st["yields_median"] = {yid: _med(sc.get(yid) for _, sc in subset) for yid in yield_ids}
        return st

    return {
        "universe": _stats_for(uni_scaled),
        "survivors": _stats_for([(r, sc) for r, sc in uni_scaled if r["ticker"] in survivor_tickers]),
        "selected": _stats_for([(r, sc) for r, sc in uni_scaled if r["ticker"] in selected_tickers]),
        "manual": _stats_for([(r, sc) for r, sc in uni_scaled if r["ticker"] in manual_tickers]),
    }


def _pct(v: Optional[float], digits: int = 1) -> str:
    return "—" if v is None else f"{v * 100:.{digits}f} %".replace(".", ",")


def _usd_b(v: Optional[float]) -> str:
    return "—" if v is None else f"{v / 1e9:,.1f} B$".replace(",", "X").replace(".", ",").replace("X", ".")


def _num(v: Optional[float], digits: int = 1) -> str:
    return "—" if v is None else f"{v:.{digits}f}".replace(".", ",")


def render_markdown(report: Dict[str, Any], strat: Dict[str, Any], cutoff: str) -> str:
    """Human-readable Spanish bias report for a FAST run."""
    u, s, sel = report["universe"], report["survivors"], report["selected"]
    manual = report.get("manual", {})
    lines = [
        f"# Informe de sesgos de FAST — {strat['strategy_id']} {strat['strategy_version']}",
        f"Corte: {cutoff} · Universo (tras higiene): {u['count']} · Supervivientes: {s['count']} · Seleccionadas: {sel['count']}",
        f"Zona manual: {manual.get('count', '—')} · Calidad mediana: {_num(manual.get('quality_median'))} · "
        f"Valoración mediana: {_num(manual.get('valuation_median'))} · "
        f"Capitalización mediana: {_usd_b(manual.get('market_cap_usd_median'))}",
        "",
        "| Dimensión | Seleccionadas | Supervivientes | Universo |",
        "|---|---:|---:|---:|",
        f"| Tamaño (capitalización mediana) | {_usd_b(sel.get('market_cap_usd_median'))} | {_usd_b(s.get('market_cap_usd_median'))} | {_usd_b(u.get('market_cap_usd_median'))} |",
        f"| Crecimiento ingresos CAGR 3 años (mediana) | {_pct(sel.get('revenue_cagr_3y_median'))} | {_pct(s.get('revenue_cagr_3y_median'))} | {_pct(u.get('revenue_cagr_3y_median'))} |",
        f"| Crecimiento ingresos TTM interanual (mediana) | {_pct(sel.get('revenue_growth_ttm_yoy_median'))} | {_pct(s.get('revenue_growth_ttm_yoy_median'))} | {_pct(u.get('revenue_growth_ttm_yoy_median'))} |",
        f"| Pagadoras de dividendo | {_pct(sel.get('dividend_payers_share'), 0)} | {_pct(s.get('dividend_payers_share'), 0)} | {_pct(u.get('dividend_payers_share'), 0)} |",
        f"| Rentabilidad por dividendo (mediana / media) | {_pct(sel.get('dividend_yield_median'))} / {_pct(sel.get('dividend_yield_mean'))} | {_pct(s.get('dividend_yield_median'))} / {_pct(s.get('dividend_yield_mean'))} | {_pct(u.get('dividend_yield_median'))} / {_pct(u.get('dividend_yield_mean'))} |",
        f"| Retorno total al accionista (mediana) | {_pct(sel.get('shareholder_yield_median'))} | {_pct(s.get('shareholder_yield_median'))} | {_pct(u.get('shareholder_yield_median'))} |",
        f"| Calidad FAST (mediana) | {_num(sel.get('quality_median'))} | {_num(s.get('quality_median'))} | — |",
        f"| Valoración FAST (mediana) | {_num(sel.get('valuation_median'))} | {_num(s.get('valuation_median'))} | — |",
    ]
    for yid, yspec in strat["valuation"]["yields"].items():
        fmt = (lambda v: "—" if v is None else f"{_num(v, 2)}×") if yspec.get("required_return") else _pct
        lines.append(
            f"| Valoración · `{yid}` (mediana) | {fmt((sel.get('yields_median') or {}).get(yid))} "
            f"| {fmt((s.get('yields_median') or {}).get(yid))} "
            f"| {fmt((u.get('yields_median') or {}).get(yid))} |"
        )
    lines += ["", "## Distribución sectorial (Fama-French 12)", "", "| Sector | Seleccionadas | % sel. | % universo |", "|---|---:|---:|---:|"]
    sel_sec = sel.get("sectors") or {}
    uni_sec = u.get("sectors") or {}
    all_sec = sorted(set(sel_sec) | set(uni_sec), key=lambda k: (-(sel_sec.get(k, {}).get("count", 0)), -(uni_sec.get(k, {}).get("count", 0)), k))
    for sec in all_sec:
        sc = sel_sec.get(sec, {"count": 0, "share": 0.0})
        uc = uni_sec.get(sec, {"count": 0, "share": 0.0})
        if sc["count"] == 0 and uc["share"] < 0.05:
            continue
        lines.append(f"| {sec} | {sc['count']} | {_pct(sc['share'], 0)} | {_pct(uc['share'], 0)} |")
    return "\n".join(lines) + "\n"
