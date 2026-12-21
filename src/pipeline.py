"""FAST pipeline of a strategy: screen (hygiene, mandate, distress) and score (quality, valuation, DEEP).

A run directory holds everything one execution produces:

    screen  -> filter.json      every company of the universe: sector profile and why it passes or not
               universe.json    the companies that pass the hygiene (the universe of the strategy) with their
                                classification and the inputs of the score
               distress.json    distress of the survivors of the filter
               metric_coverage.json, run.json (cutoff, strategy and code versions)
    score   -> company_scores.json   quality (pillars and penalties), valuation and DEEP selection of the
                                     survivors; company_scores.csv, the same in one line per company
"""
import csv
import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def run(strategy: str, data_cutoff: str, run_dir: str, online: bool = True, limit: int = 0) -> None:
    """screen + score. Online, first downloads what the cutoff (today) needs."""
    if online:
        from src.fetch import companyfacts, market_data, sec_universe

        # Universe and prices are downloaded once per date, so the two always match.
        universe_file = sec_universe.universe_dir() / f"universe_snapshot_{data_cutoff}.json"
        if universe_file.is_file():
            logger.info(f"Universe of {data_cutoff} already downloaded: {universe_file}")
        else:
            sec_universe.run(data_cutoff)
        companyfacts.run()
        from src.fetch import splits as fetch_splits
        from src.financials import splits as splits_reg

        if not splits_reg.registry_path().is_file() or (splits_reg.load_registry().get("cutoff") or "") < data_cutoff:
            fetch_splits.run(cutoff=data_cutoff, online=True)
        market_file = settings.DATA_DIR / "market_data" / f"preliminary_market_data_snapshot_{data_cutoff}.parquet"
        if market_file.is_file():
            logger.info(f"Market data of {data_cutoff} already downloaded: {market_file}")
        else:
            market_data.run(data_cutoff)
    screen(strategy, data_cutoff, run_dir, limit=limit, fetch_documents=online)
    score(run_dir, data_cutoff=data_cutoff, fetch_statements=online)


def _strategy(strategy: str) -> Dict[str, Any]:
    from src.strategy import load
    return load(strategy)


def _provenance(strategy: str, data_cutoff: str) -> Dict[str, Any]:
    """Record the cutoff, strategy, policy and code versions, and the Company Facts snapshot."""
    import subprocess

    from src.fetch.sec_universe import UNIVERSE_CONFIG
    from src.financials.config import load_config as financial_config
    from src.screening.distress import config as distress_config
    from src.screening.sectors import sectors
    from src.strategy import path_of

    def _git(*args: str) -> str:
        try:
            return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            return ""

    zip_path = settings.FACTS_ZIP_PATH
    st = zip_path.stat()
    strat = _strategy(strategy)
    veto_sources = {}
    if strat.get("use_deep_entry_veto"):
        from src.deep.config import load as deep_config, strategy_profile

        veto_sources = {
            "entry_veto_profile_version": strategy_profile(strat["strategy_id"])["version"],
            "entry_veto_deep_config_version": deep_config()["version"],
        }
    return {
        "strategy": strategy,
        "strategy_file": str(path_of(strategy)),
        "strategy_id": strat["strategy_id"],
        "strategy_version": strat["strategy_version"],
        "policy_versions": {
            "financial_data": financial_config().version,
            "distress": distress_config()["version"],
            "sectors": sectors()["version"],
            "universe": json.loads(UNIVERSE_CONFIG.read_text(encoding="utf-8"))["version"],
        },
        **veto_sources,
        "data_cutoff": data_cutoff,
        "code_commit": _git("rev-parse", "HEAD"),
        "code_uncommitted_changes": bool(_git("status", "--porcelain", "--", "src", "config")),
        "companyfacts_zip": {
            "path": str(zip_path),
            "bytes": st.st_size,
            "sec_last_modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
        },
    }


# ---------------------------------------------------------------------------
# screen
# ---------------------------------------------------------------------------

def screen(strategy: str, data_cutoff: str, run_dir: str, limit: int = 0, fetch_documents: bool = False) -> int:
    """Filter on the local data of the cutoff, then distress of the survivors.

    fetch_documents (online run): downloads the XBRL of the reports of the companies the filter leaves out for
    missing data and filters again (src/fetch/sec_xbrl.py), then the SEC documents of the survivors before the
    distress check; otherwise what is on disk is used. A full run (no limit) records its missing-data cases for
    the maintenance of the extraction (src/financials/health.py).
    """
    from src.screening.offline import OfflineNetworkGuard

    _strategy(strategy)  # stops here if the strategy file is not valid
    os.makedirs(run_dir, exist_ok=True)
    with OfflineNetworkGuard():
        survivors = _screen(strategy, data_cutoff, run_dir, limit=limit)
    if fetch_documents:
        from src.fetch import sec_xbrl

        if sec_xbrl.run(sec_xbrl.targets_of_runs([run_dir]), data_cutoff):
            with OfflineNetworkGuard():
                survivors = _screen(strategy, data_cutoff, run_dir, limit=limit)
    if not limit:
        from src.db import connect
        from src.financials import health

        conn = connect()
        n = health.record(conn, run_dir, _strategy(strategy)["strategy_id"])
        logger.info(f"Missing-data cases recorded for maintenance: {n} (`honey_money health --run-dir {run_dir}`)")
        conn.close()
    if survivors and fetch_documents:
        from src.fetch import sec_documents

        sec_documents.run_for({s["cik"]: (s["ticker"], s["name"]) for s in survivors}, data_cutoff)
    with OfflineNetworkGuard():
        _distress(survivors, data_cutoff, run_dir)
    meta = _provenance(strategy, data_cutoff)
    if limit:
        meta["universe_limit"] = limit   # a test cut: never the strategy's latest cut in the app (src/state.py)
    Path(run_dir, "run.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return 0


def _screen(strategy: str, data_cutoff: str, output_dir: str, limit: int) -> List[Dict[str, Any]]:
    from collections import Counter

    from src.financials import coverage, store
    from src.fetch.sec_universe import load_universe
    from src.scoring.inputs import specs
    from src.screening.filter import screen_company
    from src.screening.providers.yfinance_provider import YFinanceProvider

    strat = _strategy(strategy)
    logger.info(f"Strategy: {strat['strategy_id']} v{strat['strategy_version']}")

    logger.info("Step 1: universe of the cutoff")
    universe = load_universe(data_cutoff)
    if limit > 0:
        logger.info(f"Test mode: first {limit} issuers only.")
        universe = universe[:limit]
    logger.info(f"Universe: {len(universe)} issuers")

    logger.info(f"Step 2: financial facts from SEC EDGAR (all concepts, filed <= {data_cutoff})")
    has_facts = store.prepare(universe, data_cutoff)
    listed = [u for u in universe if has_facts.get(u["symbol"])]
    logger.info(f"With financial facts: {len(listed)} issuers")

    logger.info("Step 3: market data of the cutoff (local snapshot)")
    prices = YFinanceProvider().get_market_data([u["symbol"] for u in listed], data_cutoff=data_cutoff)

    logger.info("Step 4: catalog metrics, hygiene, mandate and inputs of the score")
    veto_profile = None
    if strat.get("use_deep_entry_veto"):
        from src.deep.config import strategy_profile

        veto_profile = strategy_profile(strat["strategy_id"])
    spec = {"hygiene": strat["hygiene"], "mandate": strat["mandate"], "inputs": specs(strat),
            "entry_veto_profile": veto_profile,
            "recency": strat["quality"]["recency"], "business_model": strat["quality"]["business_model"]}
    info = {u["symbol"]: u for u in listed}
    extra = {t["filename"]: {"market": {s: prices.get(s, {}) for s in t["symbols"]},
                             "sic": {s: str(info[s].get("sic") or "") for s in t["symbols"]},
                             "name": {s: str(info[s].get("name", "")) for s in t["symbols"]},
                             "cutoff": data_cutoff, "strategy": spec}
             for t in store.targets(listed)}
    decisions, statuses = {}, {}
    for t, per_symbol in store.map_companies(screen_company, listed, data_cutoff, extra):
        for sym, (d, st) in per_symbol.items():
            u = info[sym]
            decisions[sym] = dict(d, ticker=sym, cik=str(u.get("cik", "")).zfill(10), name=u["name"],
                                  sic=str(u.get("sic") or ""))
            statuses[sym] = st

    rows = [decisions[s] for s in sorted(decisions)]
    if veto_profile:
        from src.screening.filter import apply_entry_veto

        apply_entry_veto(rows, veto_profile)
    counts = Counter("PASS" if d["passed"] else d["failure_type"] for d in rows)
    keep = ("ticker", "cik", "name", "sic", "profile", "passed", "failure_type", "reasons", "branches", "missing",
            "calculated", "publication", "inflection")
    Path(output_dir, "filter.json").write_text(json.dumps(
        {"data_cutoff": data_cutoff, "counts": dict(counts), "issuers": len(universe), "with_facts": len(listed),
         "companies": [{k: d[k] for k in keep} for d in rows]},
        indent=1), encoding="utf-8")
    uni = [d for d in rows if d["universe"]]
    Path(output_dir, "universe.json").write_text(json.dumps(
        {"data_cutoff": data_cutoff, "companies": [{k: d[k] for k in ("ticker", "cik", "name", "sic", "passed", "soft",
                                                                      "classification", "profile_metrics", "inputs")} for d in uni]}),
        encoding="utf-8")
    survivors = [d for d in rows if d["passed"]]
    logger.info(f"Universe of the strategy: {len(uni)} companies; passed the filter: {len(survivors)} ({dict(counts)})")
    coverage.write(output_dir, "universe", statuses.values())
    coverage.write(output_dir, "survivors", [statuses[d["ticker"]] for d in survivors])
    return survivors


def _distress(survivors: List[Dict[str, Any]], data_cutoff: str, output_dir: str) -> None:
    from src.fetch.sec_documents import load_documentary_snapshot
    from src.screening import distress

    logger.info("Step 5: distress of the survivors (bankruptcy, going concern, liquidation)")
    entities = (load_documentary_snapshot(data_cutoff) or {}).get("entities") or {}
    report = []
    for s in survivors:
        d = distress.evaluate(entities.get(s["cik"]), data_cutoff, s["name"])
        report.append({"cik": s["cik"], "ticker": s["ticker"], "status": d.status, "reason": d.reason, "evidence": d.evidence})
        if d.status == distress.BLOCKED:
            logger.warning(f"  {s['ticker']}: blocked by distress ({d.reason}): {'; '.join(d.evidence)}")
    counts = {k: sum(r["status"] == k for r in report) for k in (distress.BLOCKED, distress.CLEAR, distress.NO_EVIDENCE)}
    Path(output_dir, "distress.json").write_text(json.dumps(
        {"data_cutoff": data_cutoff, "documentary_snapshot": bool(entities), "counts": counts, "companies": report},
        indent=1), encoding="utf-8")
    logger.info(f"Distress: {counts}")


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------

def score(run_dir: str, data_cutoff: Optional[str] = None, fetch_statements: bool = False) -> Dict[str, Any]:
    """Quality, valuation and FAST -> DEEP gate of the survivors of a screened run, plus 10-K contrast
    for automatically selected companies (manual 80-90 companies are contrasted on the fly when sent to DEEP)."""
    from src.fetch.sec_documents import load_documentary_snapshot
    from src.scoring import bias, integrity
    from src.scoring.engine import score_universe, select
    from src.screening.offline import OfflineNetworkGuard

    run_path = Path(run_dir)
    meta = json.loads((run_path / "run.json").read_text(encoding="utf-8"))
    data_cutoff = data_cutoff or meta["data_cutoff"]
    date.fromisoformat(data_cutoff[:10])
    strat = _strategy(meta["strategy"])
    uni = json.loads((run_path / "universe.json").read_text(encoding="utf-8"))["companies"]
    blocked = {c["ticker"] for c in json.loads((run_path / "distress.json").read_text(encoding="utf-8"))["companies"]
               if c["status"] == "BLOCKED"}
    for r in uni:
        r["inputs"] = {k: tuple(v) for k, v in r["inputs"].items()}

    with OfflineNetworkGuard():
        entities = (load_documentary_snapshot(data_cutoff) or {}).get("entities") or {}
        lookback = strat["penalties"]["lookback_years"]
        survivors = [r for r in uni if r["passed"] and r["ticker"] not in blocked]
        signals = {r["ticker"]: integrity.signals(entities.get(r["cik"]), data_cutoff, lookback) for r in survivors}
        records, fit = score_universe(uni, strat, [r["ticker"] for r in survivors], signals)
    checks: Dict[str, Dict[str, Any]] = {}
    held: Dict[str, str] = {}
    while True:   # a company held back by its 10-K leaves its auto slot to the next >= auto_threshold candidate
        new = [x for x in records if x["selection"]["selected"] and x["ticker"] not in checks]
        if not new:
            break
        checks.update(_contrast(new, data_cutoff, fetch_statements))
        held = {t: "10-K contrast: " + ", ".join(f"{k} differs from the 10-K" for k in ck["blocking"]) + " (to review)"
                for t, ck in checks.items() if ck["status"] == "BLOCKED"}
        select(records, strat, held)
    for x in records:
        if x["ticker"] in checks:
            x["ten_k_check"] = checks[x["ticker"]]
    _warn_contrast(records)
    records.sort(key=lambda x: (x["selection"]["rank"] is None, x["selection"]["rank"] or 0, x["ticker"]))
    bias_rep = bias.compute(uni, records, strat)
    out = {"data_cutoff": data_cutoff, "strategy_id": strat["strategy_id"], "strategy_version": strat["strategy_version"],
           "code_commit": meta.get("code_commit"), "universe_size": len(uni), "survivors": len(survivors),
           "distress_blocked": sorted(blocked), "relative_fit": fit,
           "selection_config": {k: v for k, v in strat["selection"].items() if k != "description"},
           "bias_report": bias_rep,
           "selected": [x["ticker"] for x in records if x["selection"]["selected"]],
           "manual_eligible": [x["ticker"] for x in records if x["selection"].get("gate") == "manual"],
           "companies": records}
    (run_path / "company_scores.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    (run_path / "bias_report.md").write_text(bias.render_markdown(bias_rep, strat, data_cutoff), encoding="utf-8")
    _write_csv(run_path / "company_scores.csv", records, strat)
    try:
        from src.db import connect as _db_connect
        from src import state as _state

        _conn = _db_connect()
        try:
            from src.portfolio.market import sync_symbols
            sync_symbols(_conn, data_cutoff)
            run_id = _state.import_fast_run_to_db(_conn, run_path)
            if _conn.execute("SELECT 1 FROM fast_run WHERE id=? AND is_latest=1", (run_id,)).fetchone():
                # Operational state uses today's clock even when the most recent data is an older snapshot.
                _state.sync_all_states(_conn)
        finally:
            _conn.close()
    except Exception as exc:
        # The app reads FAST only from SQLite: a run it cannot see is a failed run, not a finished one
        raise RuntimeError(f"El corte FAST se calculó en {run_path} pero no se pudo guardar en la base de datos: {exc}") from exc
    logger.info(f"Scored {len(records)} survivors; auto DEEP: {', '.join(out['selected']) or 'none'} "
                f"(manual eligible: {len(out['manual_eligible'])})")
    return out


def contrast_company(cik: str, ticker: str, data_cutoff: str, fetch: bool = True) -> Dict[str, Any]:
    """On-the-fly 10-K contrast for a single company (e.g. manually promoted from the 80-90 zone)."""
    res = _contrast([{"cik": str(cik).zfill(10), "ticker": ticker}], data_cutoff, fetch=fetch)
    return res.get(ticker, {"status": "NOT_CHECKED", "reason": "no facts available", "figures": {}})


def _contrast(selected: List[Dict[str, Any]], data_cutoff: str, fetch: bool) -> Dict[str, Dict[str, Any]]:
    """Key figures of the companies selected for DEEP against the statements of their latest 10-K: {ticker: check}."""
    from src.fetch import sec_statements
    from src.financials import store
    from src.financials.catalog import Company
    from src.scoring import contrast

    facts = {x["ticker"]: store.load(x["cik"], data_cutoff) for x in selected}
    companies = {t: Company(f, {}, t, data_cutoff) for t, f in facts.items() if f is not None}
    filings = {c.facts.cik: contrast.latest_accession(c) for c in companies.values()}
    if fetch:
        sec_statements.run_for(filings)
    out = {}
    for x in selected:
        c = companies.get(x["ticker"])
        if c is None:
            out[x["ticker"]] = {"status": "NOT_CHECKED", "reason": "no facts in companyfacts.zip", "figures": {}}
            continue
        acc = filings.get(c.facts.cik)
        out[x["ticker"]] = contrast.check(c, sec_statements.load(acc) if acc else None)
    return out


def _warn_contrast(records: List[Dict[str, Any]]) -> None:
    for x in records:
        ck = x.get("ten_k_check", {})
        if ck.get("status") == "BLOCKED":
            logger.warning(f"  10-K contrast of {x['ticker']}: held back from DEEP, figures to review {ck['mismatches']}")
        elif ck.get("status") == "MISMATCH":
            logger.warning(f"  10-K contrast of {x['ticker']}: goes to DEEP with figures to review {ck['mismatches']}")
    unchecked = [x["ticker"] for x in records if x["selection"]["selected"]
                 and x.get("ten_k_check", {}).get("status") == "NOT_CHECKED"]
    if unchecked:
        logger.warning(f"  10-K contrast not done (statements not downloaded; `honey_money fetch statements`): "
                       f"{', '.join(unchecked)}")


def _write_csv(path: Path, records: List[Dict[str, Any]], strat: Dict[str, Any]) -> None:
    pillars = list(strat["quality"]["pillars"])
    cols = (["rank", "selected", "gate", "ticker", "name", "quality", "quality_before_penalties", "penalty_factor",
             "valuation", "valuation_profitable", "combined"] + [f"pillar_{p}" for p in pillars]
            + ["penalties", "industry", "business_model", "life_cycle_adjusted", "ten_k_check", "reason"])
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for x in records:
            q, s = x["quality"], x["selection"]
            pen = "; ".join(f"{p['id']} -{p['points']}" for p in q["penalties"] if p.get("points"))
            w.writerow([s["rank"], s["selected"], s.get("gate", "auto" if s["selected"] else "blocked"),
                        x["ticker"], x["name"], q["score"], q["quality_before_penalties"],
                        q["penalty_factor"], x["valuation"]["score"], x["valuation"].get("profitable_score"), s["combined"]]
                       + [q["pillars"][p]["score"] for p in pillars]
                       + [pen, x["classification"].get("industry"), x["classification"].get("business_model"),
                          x["classification"].get("life_cycle_adjusted"),
                          x.get("ten_k_check", {}).get("status", ""), s["reason"]])
