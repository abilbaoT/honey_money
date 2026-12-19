"""Historical backtest of FAST strategies with the real engine (federales study backtest).

At every cohort date the companies are extracted with the facts filed up to that date (src/financials), get
the price they traded at that day (src/study/prices.py), go through the hygiene and mandate of each strategy
(src/screening/filter.decide) and the whole universe is scored with src/scoring/engine.score_universe, exactly
as `federales run` does. The top N by combined score (not blocked by the selection safety rules) are held one
year with equal weights, then the portfolio is rebuilt.

Differences with a live run, said in the report: no distress or integrity documents (no penalty from them),
the size range of each strategy is deflated by the SPY level of the date (the mid/large of 2012 were smaller),
and only companies that still trade have a price (survivorship bias: levels optimistic, comparisons fair).
"""
import json
import logging
import math
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.screening.config.settings import settings
from src.study import panel as P

logger = logging.getLogger(__name__)


def _strategy_spec(strat: Dict[str, Any], scale: float) -> Dict[str, Any]:
    from src.scoring.inputs import specs

    hyg = dict(strat["hygiene"])
    lo, hi = hyg.get("market_cap_usd", [None, None])
    hyg["market_cap_usd"] = [None if lo is None else lo * scale, None if hi is None else hi * scale]
    return {"hygiene": hyg, "mandate": strat["mandate"], "inputs": specs(strat), "recency": strat["quality"]["recency"],
            "business_model": strat["quality"]["business_model"]}


def _company_rows(t: Dict[str, Any], strategies: Dict[str, Dict[str, Any]], scales: Dict[str, float]) -> List[Dict[str, Any]]:
    from src.financials.catalog import Company
    from src.financials.facts import extract
    from src.screening.filter import decide

    data = P._load(t["cik"])
    if data is None:
        return []
    out = []
    for t0, (when, price) in t["prices"].items():
        facts = extract(data, t0, t["cik"])
        if not facts.has_data:
            continue
        for key, strat in strategies.items():
            c = Company(facts, {"price": price, "price_effective_at": when, "classes_included": [t["ticker"]]}, t["ticker"], t0)
            d = decide(c, t["sic"], _strategy_spec(strat, scales[t0]), t["name"])
            if not d["universe"]:
                continue
            out.append({"strategy": key, "t0": t0, "ticker": t["ticker"], "cik": t["cik"], "name": t["name"], "sic": t["sic"],
                        "passed": d["passed"], "soft": d.get("soft"), "classification": d["classification"],
                        "inputs": d["inputs"]})
    return out


def _chunk(args) -> List[Dict[str, Any]]:
    chunk, strategies, scales = args
    rows = []
    for t in chunk:
        try:
            rows.extend(_company_rows(t, strategies, scales))
        except Exception as e:   # a broken company is logged and left out
            logging.getLogger(__name__).warning(f"{t['ticker']}: {type(e).__name__}: {e}")
    return rows


def run(cfg: Dict[str, Any], strategy_names: List[str], top_n: int, *, rebuild=False, offline=False) -> Dict[str, Any]:
    from src.fetch.sec_universe import load_sic_codes
    from src.scoring.engine import score_universe
    from src.screening.parallel import chunked, parallel_map
    from src.strategy import key_of, load
    from src.study.prices import BENCHMARK, total_return, traded_price

    strategies = {key_of(n): load(n) for n in strategy_names}
    cohorts = cfg["backtest"]["cohorts"]
    pop = cfg["population"]
    spy = P.spy_close(pop["reference_date"], offline=offline)
    scales = {t0: P.size_threshold(spy, t0, {"min_market_cap_usd": 1.0, "reference_date": pop["reference_date"]}) for t0 in cohorts}

    # Candidates: the companies that reach the study's mid/large size at some cohort and still trade.
    sc = P.scan(cfg, rebuild=rebuild)
    tick = P.universe_tickers()
    sic = load_sic_codes()
    min_scale = cfg["backtest"]["candidate_min_market_cap_usd"]
    cands = []
    for r in sc.itertuples(index=False):
        if not r.us_gaap or r.cik not in tick:
            continue
        floats = [tuple(x) for x in json.loads(r.floats)]
        dates = [t0 for t0 in cohorts if (fl := P.float_at(floats, t0, pop["max_float_age_days"]))
                 and fl[1] >= min_scale * scales[t0]]
        if dates:
            cands.append((r, dates))
    px = P.price_history(cfg, {tick[r.cik] for r, _ in cands}, offline=offline)
    tasks = []
    for r, dates in cands:
        prices = {t0: p for t0 in dates for p in [traded_price(px, tick[r.cik], t0)] if p}
        if prices:
            tasks.append({"cik": r.cik, "ticker": tick[r.cik], "name": r.name,
                          "sic": (sic.get(r.cik) or {}).get("sic", ""), "prices": prices})
    logger.info(f"Backtest {sorted(strategies)}: {len(tasks)} companies with a price at some of {len(cohorts)} cohorts")
    rows: List[Dict[str, Any]] = []
    for res in parallel_map(_chunk, [(c, strategies, scales) for c in chunked(tasks, max_chunk=20)],
                            initializer=P._init, initargs=(str(settings.FACTS_ZIP_PATH),)):
        rows.extend(res)
    last = px.last_date()
    results: Dict[str, Any] = {}
    for key, strat in strategies.items():
        years = []
        for t0 in cohorts:
            uni = [r for r in rows if r["strategy"] == key and r["t0"] == t0]
            if not uni:
                continue
            for r in uni:
                r["inputs"] = {k: tuple(v) for k, v in r["inputs"].items()}
            survivors = [r["ticker"] for r in uni if r["passed"]]
            records, _ = score_universe(uni, strat, survivors, {})
            qmin = strat["selection"]["min_quality"]
            ranked = [x for x in records if x["quality"]["covered"] and x["quality"]["score"] is not None
                      and x["quality"]["score"] >= qmin and x["valuation"]["score"] is not None]   # the safety rules
            ranked.sort(key=lambda x: -x["selection"]["combined"])
            top = ranked[:top_n]
            end = P._add_years(t0, 1)
            rets = [total_return(px, x["ticker"], t0, end) for x in top] if end <= last else []
            rets = [r for r in rets if r is not None]
            spy_r = total_return(px, BENCHMARK, t0, end) if end <= last else None
            years.append({"t0": t0, "universe": len(uni), "survivors": len(survivors), "eligible": len(ranked),
                          "auto": sum(1 for x in records if x["selection"]["gate"] == "auto"),
                          "picks": [(x["ticker"], round(x["quality"]["score"] or 0, 1), round(x["valuation"]["score"] or 0, 1),
                                     x["selection"]["combined"]) for x in top],
                          "picked_ciks": [x["cik"] for x in top],
                          "observed_returns": len(rets), "missing_returns": len(top) - len(rets) if end <= last else None,
                          "return": float(np.mean(rets)) if rets and len(rets) == len(top) else None, "spy": spy_r})
        results[key] = {"strategy_id": strat["strategy_id"], "version": strat["strategy_version"], "years": years}
    return results


def summary(years: List[Dict[str, Any]], only: Optional[List[str]] = None) -> Dict[str, Optional[float]]:
    ys = [y for y in years if y["return"] is not None and y["spy"] is not None and (only is None or y["t0"] in only)]
    if not ys:
        return {}
    p, s = np.array([y["return"] for y in ys]), np.array([y["spy"] for y in ys])
    n = len(ys)
    cp, cs = float(np.prod(1 + p) ** (1 / n) - 1), float(np.prod(1 + s) ** (1 / n) - 1)
    return {"years": n, "cagr": cp, "spy": cs, "excess": cp - cs, "beat": float(np.mean(p > s)), "worst": float((p - s).min())}


def report(cfg: Dict[str, Any], results: Dict[str, Any], top_n: int, path: Path) -> None:
    from src.study.analysis import _f

    test = cfg["cohorts"]["test"]
    L = [f"# Prueba histórica de FAST con el motor real (top {top_n}, rebalanceo anual)\n",
         "Cada 30 de junio de " + f"{cfg['backtest']['cohorts'][0][:4]} a {cfg['backtest']['cohorts'][-1][:4]}: hechos publicados hasta "
         "esa fecha, precio de ese día, higiene + mandato + calidad + penalizaciones de datos + valoración + selección de cada "
         "estrategia (sin documentos de quiebra ni de integridad), tamaño deflactado por el SPY; se compran las "
         f"{top_n} de mayor nota combinada sin bloqueo y se mantienen un año. Solo cotizan hoy las que tienen precio "
         "(sesgo de supervivencia). Sin rentabilidad agregada si falta un retorno; no se sustituyen las bajas.\n",
         "| Estrategia | Años | Rentab. anual | SPY | Diferencia | Años que gana | Peor año vs SPY | Diferencia 2017+ |",
         "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for key, r in results.items():
        a, b = summary(r["years"]), summary(r["years"], test)
        L.append(f"| `{r['strategy_id']} {r['version']}` | {a.get('years', 0)} | {_f(a.get('cagr'), 1, True)} | {_f(a.get('spy'), 1, True)} | "
                 f"**{_f(a.get('excess'), 1, True)}** | {_f(a.get('beat'), 0, True)} | {_f(a.get('worst'), 1, True)} | {_f(b.get('excess'), 1, True)} |")
    for key, r in results.items():
        L.append(f"\n## `{r['strategy_id']} {r['version']}`\n")
        L.append("| Cohorte | Universo | Supervivientes | Elegibles | Auto (≥ umbral) | Cartera 1 año | SPY | Elegidas (calidad / valoración) |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---|")
        for y in r["years"]:
            picks = ", ".join(f"{t} ({q:.0f}/{v:.0f})" for t, q, v, _ in y["picks"])
            L.append(f"| {y['t0'][:4]} | {y['universe']} | {y['survivors']} | {y['eligible']} | {y['auto']} | "
                     f"{_f(y['return'], 1, True)} | {_f(y['spy'], 1, True)} | {picks} |")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def main(study: str, strategy_names: List[str], top_n: int, *, rebuild=False, offline=False) -> Path:
    cfg = P.load_config(study)
    results = run(cfg, strategy_names, top_n, rebuild=rebuild, offline=offline)
    out = P.out_dir(cfg)
    (out / "backtest.json").write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")
    path = out / "backtest.md"
    report(cfg, results, top_n, path)
    return path
