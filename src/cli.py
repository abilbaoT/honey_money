"""Command line interface.

    honey_money run    --strategy value-investing
        Downloads today's data (SEC and market prices) and runs FAST: screen, the SEC
        documents of the candidates, and score. Repeated runs only recompute what changed.

    honey_money run    --strategy value-investing --offline --cutoff 2026-11-22
        Reproduces a past run from the files kept in data/ (no network). The SEC corrects
        old facts in later copies of companyfacts.zip; --facts-zip uses the copy of that time.

    honey_money screen --strategy value-investing --cutoff 2026-11-22 --run-dir data/runs/2026-11-22_value-investing
    honey_money score  --run-dir data/runs/2026-11-22_value-investing
    honey_money run    --strategy path/to/my_strategy.json --offline --cutoff 2026-11-22
        Any strategy file (config/strategies/*.json schema) runs without code changes.

    honey_money fetch universe                  universe and SIC codes (today)
    honey_money fetch facts                     companyfacts.zip (only if the SEC has a newer one)
    honey_money fetch market    --cutoff D      market data snapshot of D
    honey_money fetch documents --cutoff D --run-dir R   SEC documents of the candidates of R
    honey_money fetch statements --run-dir R             10-K statements of the companies R sends to DEEP

    honey_money deep  --run-dir data/runs/2026-11-22_value-investing [--only DECK] [--offline]
        DEEP for the companies the run selects: documents, signals, reading, 3-way growth, thesis,
        antithesis, smell test, scenarios and tracking rules (data/federales.db and data/deep/<run>/).
        Resumable: a new run only does what is missing.
    honey_money deep check [--cutoff D] [--only DECK]
        Updates price & implied return (fast mode if no new filings) or runs two-layer review
        (strategy critical signals + company rules/milestones/path) when new filings arrive.
    honey_money deep baseline --run-dir R [--offline]
        Text change of items 1A and 7 of every 10-K of the universe (reference of the 1A percentile).
    honey_money deep base-rates --cutoff D
        Base rates of companyfacts (all companies, also those that stopped filing) up to D.
    honey_money macro [--cutoff D] [--offline] [--explain]
        Deterministic market-climate snapshot (FRED rates/credit/curve + Yahoo VIX/SPY + internal FAST/DEEP comparison),
        plus optional grounded LLM commentary with Finnhub general headlines (`--explain`).
    honey_money technical [--only DECK ...] [--cutoff D] [--offline] [--explain] [--position-pct 0.0]
        Deterministic technical profile and valuation-constrained entry/position plan (connected to DEEP and macro).
    honey_money study growth-persistence [--rebuild]
        Historical study over companyfacts.zip (living and gone companies): which variables, known at each
        date, separate the companies that kept growing with a sound ROIC, and the price checks of the
        proposals (config/studies/*.json). Writes data/studies/<id>/panel.parquet and report.md.
    honey_money study growth-persistence --backtest mid-large value-investing [--top 15]
        The strategies with the real FAST engine at every cohort date (point-in-time facts and prices), top N
        held one year against the SPY: data/studies/<id>/backtest.md.
    honey_money ui [--host 127.0.0.1] [--port 8000] [--no-open] [--ssl-certfile CERT --ssl-keyfile KEY]
        Launches the local web interface (FastAPI + HTMX + Tabler) over HTTP or optional HTTPS.
    honey_money demo [--lang es|en] [--host 127.0.0.1] [--port 8000] [--no-open]
        Creates a temporary SQLite database with four fictional companies and opens the web app in demo mode.

screen / score always work on local files; only `fetch`, an online `run` and `deep` use the network.
"""
import argparse
import logging
import json
import sys
from datetime import date
from pathlib import Path
from typing import List

from src import pipeline
from src.deep import fmt as F


def _default_run_dir(cutoff: str, strategy: str) -> str:
    from src.screening.config.settings import settings

    from src.strategy import key_of

    return str(settings.DATA_DIR / "runs" / f"{cutoff}_{key_of(strategy)}")


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(prog="honey_money", description="Honey Money: análisis fundamental, valoración DCF y seguimiento de cartera.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Download today's data and run FAST (or reproduce a past run with --offline).")
    p_run.add_argument("--strategy", required=True, help="value-investing, mid-large, small or the path of a strategy file.")
    p_run.add_argument("--offline", action="store_true", help="Use only local files (needs --cutoff).")
    p_run.add_argument("--cutoff", help="Data cutoff YYYY-MM-DD; today when online.")
    p_run.add_argument("--run-dir", help="Defaults to data/runs/<cutoff>_<strategy>.")
    p_run.add_argument("--limit", type=int, default=0, help="Only the first N issuers (quick test).")
    p_run.add_argument("--facts-zip", help="An archived companyfacts.zip (offline), to reproduce a past run exactly.")

    p_screen = sub.add_parser("screen", help="Stage 1 filter on local files.")
    p_screen.add_argument("--strategy", required=True, help="value-investing, mid-large, small or the path of a strategy file.")
    p_screen.add_argument("--cutoff", required=True, help="Data cutoff YYYY-MM-DD.")
    p_screen.add_argument("--run-dir", required=True)
    p_screen.add_argument("--limit", type=int, default=0, help="Only the first N issuers (quick test).")
    p_screen.add_argument("--facts-zip", help="An archived companyfacts.zip, to reproduce a past run exactly.")

    p_score = sub.add_parser("score", help="Quality, valuation and DEEP selection of a screened run.")
    p_score.add_argument("--run-dir", required=True)
    p_score.add_argument("--cutoff", help="Defaults to the cutoff recorded by screen.")

    p_deep = sub.add_parser("deep", help="DEEP analysis of the companies a FAST run selects.")
    p_deep.add_argument("action", nargs="?", default="analyse", choices=["analyse", "check", "review", "resume", "reconcile", "baseline", "base-rates"])
    p_deep.add_argument("--run-dir", help="FAST run whose DEEP selection is analysed.")
    p_deep.add_argument("--only", nargs="+", help="Tickers or CIKs to analyse/review (auto, manual 80-90 or Portfolio/Watchlist).")
    p_deep.add_argument("--strategy", help="check / review: optional strategy filter (e.g. VALUE_INVESTING).")
    p_deep.add_argument("--offline", action="store_true", help="Only documents already downloaded.")
    p_deep.add_argument("--cutoff", help="check / review / base-rates: facts filed up to this date (default: today).")
    p_deep.add_argument("--force", action="store_true", help="review: force a fresh blind analysis even on the same cutoff.")
    p_deep.add_argument("--reread", action="store_true",
                        help="review: one more targeted re-read of the sections whose retries were spent (selective resume).")
    p_deep.add_argument("--analysis-id", type=int, help="reconcile: ID of the new DEEP analysis to reconcile.")
    p_deep.add_argument("--prev-id", type=int, help="reconcile: optional ID of the previous DEEP analysis.")

    p_macro = sub.add_parser("macro", help="Market climate, multi-strategy context and tracked companies update.")
    p_macro.add_argument("--cutoff", help="Data cutoff YYYY-MM-DD (default: today).")
    p_macro.add_argument("--offline", action="store_true", help="Read only from local cache (no network).")
    p_macro.add_argument("--explain", action="store_true", help="Add plain-Spanish LLM commentary + Finnhub general headlines (via the subscription assistant).")
    p_macro.add_argument("--include-tracked", action="store_true", help="Also update tracked companies (Portfolio + Watchlist) and classify price-only vs DEEP review.")

    p_tech = sub.add_parser("technical", help="Technical profile and valuation-constrained entry plan (DEEP + macro + OHLCV).")
    p_tech.add_argument("--only", nargs="+", help="Tickers or CIKs of finished DEEP companies (default: all finished DEEP).")
    p_tech.add_argument("--strategy", help="Optional strategy filter (e.g. VALUE_INVESTING).")
    p_tech.add_argument("--cutoff", help="Data cutoff YYYY-MM-DD (default: today).")
    p_tech.add_argument("--offline", action="store_true", help="Read only from local cache (no network).")
    p_tech.add_argument("--explain", action="store_true", help="Add plain-Spanish LLM execution guidance (via the subscription assistant).")
    p_tech.add_argument("--position-pct", type=float, default=0.0, help="Current position fill as fraction 0.0–1.0 (default: 0.0).")

    p_ui = sub.add_parser("ui", help="Launch the local web interface (HTTP by default, optional HTTPS).")
    p_ui.add_argument("--lang", choices=["es", "en"], default=None, help="Override UI language for this session (es or en).")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_ui.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000).")
    p_ui.add_argument("--no-open", action="store_true", help="Do not open the browser automatically.")
    p_ui.add_argument("--no-auto-update", action="store_true", help="Do not launch automatic startup update (Macro + tracked companies).")
    p_ui.add_argument("--no-auto-shutdown", action="store_true", help="Keep server running after all browser tabs close.")
    p_ui.add_argument("--ssl-certfile", help="Optional TLS certificate path for local HTTPS (e.g. from mkcert).")
    p_ui.add_argument("--ssl-keyfile", help="Optional TLS private key path for local HTTPS (e.g. from mkcert).")
    p_ui.add_argument("--reload", action="store_true", help="Auto-reload on code changes (development).")

    p_demo = sub.add_parser("demo", help="Launch the local web interface with four fictional companies in a temporary SQLite DB (no network or keys).")
    p_demo.add_argument("--lang", choices=["es", "en"], default="es", help="Demo language (es or en; default: es).")
    p_demo.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_demo.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000).")
    p_demo.add_argument("--no-open", action="store_true", help="Do not open the browser automatically.")
    p_demo.add_argument("--no-auto-shutdown", action="store_true", help="Keep server running after all browser tabs close.")
    p_demo.add_argument("--keep-temp", action="store_true", help="Keep the temporary demo directory after exiting.")

    p_study = sub.add_parser("study", help="Historical study of a config/studies/*.json (or `compare` / `growth-model` / `exit-deterioration` / `technical`).")
    p_study.add_argument("study", help="Study id, path (e.g. growth-persistence), `compare`, `growth-model`, `exit-deterioration`, or `technical`.")
    p_study.add_argument("--config", default="strategy_comparison", help="Config id or path for `study compare`.")
    p_study.add_argument("--rebuild", action="store_true", help="Rebuild cached panel/snapshots (else reused).")
    p_study.add_argument("--start", help="Optional start date YYYY-MM-DD for `study compare`.")
    p_study.add_argument("--end", help="Optional end date YYYY-MM-DD for `study compare`.")
    p_study.add_argument("--offline", action="store_true", help="Use only local cached price/macro files (no network).")
    p_study.add_argument("--workers", type=int, default=6, help="Worker processes for `study compare` (default: 6).")
    p_study.add_argument("--backtest", nargs="+", metavar="STRATEGY",
                         help="Backtest these strategies with the real FAST engine over the study's cohorts instead.")
    p_study.add_argument("--top", type=int, help="Portfolio size of the backtest (default: the study's top_n).")

    p_upd = sub.add_parser("update", help="Update Portfolio, Watchlist, SEC/Insiders triggers, context news and calendar (no LLM).")
    p_upd.add_argument("--fast", action="store_true", default=False, help="Fast market-only update (prices, EUR/USD, Macro; skip SEC/News/Calendar).")
    p_upd.add_argument("--cutoff", help="Data cutoff YYYY-MM-DD (default: today).")
    p_upd.add_argument("--offline", action="store_true", help="Use only local cached series (no network).")
    p_upd.add_argument("--no-macro", action="store_true", help="Skip refreshing Macro snapshot.")

    p_health = sub.add_parser("health", help="Companies left out for missing data: categories, new cases, regressions "
                                             "against the previous run, split discrepancies and, past a threshold, an LLM review.")
    p_health.add_argument("--run-dir", help="Screened run to record and compare (without it: the pending proposals).")
    p_health.add_argument("--splits", action="store_true", help="Show corporate split discrepancies from the unified splits registry.")
    p_health.add_argument("--review", action="store_true", help="Ask for the LLM review even below the thresholds.")
    p_health.add_argument("--proposals", action="store_true", help="List the pending proposals of the LLM reviews.")
    p_health.add_argument("--accept", type=int, metavar="ID", help="Accept a proposal (a tag is written into financial_data.json).")
    p_health.add_argument("--reject", type=int, metavar="ID", help="Reject a proposal.")

    p_fetch = sub.add_parser("fetch", help="Download data (network).")
    fetch_sub = p_fetch.add_subparsers(dest="what", required=True)
    fetch_sub.add_parser("universe", help="Universe and SIC codes for today.")
    fetch_sub.add_parser("facts", help="companyfacts.zip, if the SEC has a newer copy.")
    p_splits = fetch_sub.add_parser("splits", help="Unified corporate splits registry (Yahoo + XBRL + SEC restatements).")
    p_splits.add_argument("--cutoff", default="", help="Optional cutoff YYYY-MM-DD (default: latest universe).")
    p_splits.add_argument("--offline", action="store_true", help="Rebuild registry from local caches and companyfacts.zip without network.")
    p_splits.add_argument("--refresh", action="store_true", help="Re-query Yahoo split history for all universe tickers.")
    p_market = fetch_sub.add_parser("market", help="Market data snapshot (incremental yfinance cache + SEC shares).")
    p_market.add_argument("--cutoff", required=True)
    p_market.add_argument("--refresh", action="store_true", help="Ignore local Yahoo cache and re-download full 3-year history.")
    p_docs = fetch_sub.add_parser("documents", help="SEC documentary evidence for a screened run.")
    p_docs.add_argument("--cutoff", required=True)
    p_docs.add_argument("--run-dir", required=True)
    p_docs.add_argument("--workers", type=int, default=4)
    p_xbrl = fetch_sub.add_parser("xbrl", help="XBRL of the reports of the companies screened runs leave out for missing data "
                                               "(own tags, cover shares by class, reports missing from companyfacts).")
    p_xbrl.add_argument("--cutoff", required=True)
    p_xbrl.add_argument("--run-dir", required=True, nargs="+", help="Screened runs whose DATA_QUALITY companies are fetched.")
    p_xbrl.add_argument("--workers", type=int, default=4)
    p_stm = fetch_sub.add_parser("statements", help="10-K statements of the companies a scored run sends to DEEP.")
    p_stm.add_argument("--run-dir", required=True)

    p_lab = sub.add_parser("lab", help="Strategy Laboratory: evaluate draft today or run historical backtest.")
    lab_sub = p_lab.add_subparsers(dest="lab_cmd", required=True)
    p_le = lab_sub.add_parser("eval", help="Evaluate a Lab draft against the latest local SEC universe.")
    p_le.add_argument("--slug", required=True)
    p_le.add_argument("--cutoff", default=None)
    p_le.add_argument("--limit", type=int, default=0)
    p_le.add_argument("--force", action="store_true")
    p_lb = lab_sub.add_parser("backtest", help="Run weekly point-in-time historical backtest for a Lab draft.")
    p_lb.add_argument("--slug", required=True)
    p_lb.add_argument("--mode", choices=["quick", "full"], default="quick")
    p_lb.add_argument("--start", default=None)
    p_lb.add_argument("--end", default=None)
    p_lb.add_argument("--rebuild", action="store_true")
    p_lb.add_argument("--offline", action="store_true", help="Use frozen local prices only.")
    p_lb.add_argument("--workers", type=int, default=6)

    args = parser.parse_args(argv)
    try:
        return _dispatch(args, parser)
    except UserError as exc:
        import os
        if os.getenv("HONEY_MONEY_DEBUG"):
            raise
        print(f"honey_money {args.command}: error: {exc}", file=sys.stderr)
        return 2


class UserError(Exception):
    """A request the user can fix (unknown strategy, missing run, draft or proposal): one line, no traceback."""


def _user_errors():
    from src.strategy import StrategyError
    return (UserError, StrategyError, FileNotFoundError)


def _dispatch(args, parser) -> int:
    try:
        return _dispatch_command(args, parser)
    except _user_errors() as exc:
        if isinstance(exc, UserError):
            raise
        raise UserError(str(exc)) from exc


def _require_run_dir(run_dir: str, needs: str, producer: str) -> None:
    p = Path(run_dir)
    if not (p / needs).is_file():
        raise UserError(f"{p} has no {needs}; run `honey_money {producer}` first (see data/runs/ for the existing runs).")


def _dispatch_command(args, parser) -> int:
    if args.command != "demo":
        from src.strategy_registry import migrate_checkout_strategies
        migrate_checkout_strategies()
    if getattr(args, "lang", None) and args.command != "demo":
        import os
        os.environ["HONEY_MONEY_LANG"] = args.lang
    if getattr(args, "facts_zip", None):
        if args.command == "run" and not args.offline:
            parser.error("--facts-zip is only for offline runs")
        _use_facts_zip(args.facts_zip)
    if args.command == "fetch":
        _fetch(args)
    elif args.command == "health":
        _with_agent(lambda: _health(args), args)
    elif args.command == "deep":
        _with_agent(lambda: _deep(args, parser), args)
    elif args.command == "macro":
        _with_agent(lambda: _macro(args), args)
    elif args.command == "technical":
        failed: list = []
        _with_agent(lambda: failed.__setitem__(slice(None), _technical(args)), args)
        if failed:
            print(f"Técnico terminó con error en {len(failed)} empresa(s): {', '.join(failed)}.")
            return 1
    elif args.command == "ui":
        _ui(args, parser)
    elif args.command == "demo":
        _demo(args)
    elif args.command == "update":
        _update(args)
    elif args.command == "study":
        _study(args)
    elif args.command == "lab":
        _lab(args)
    elif args.command == "screen":
        pipeline.screen(args.strategy, args.cutoff, args.run_dir, limit=args.limit)
    elif args.command == "score":
        _require_run_dir(args.run_dir, "run.json", "screen")
        pipeline.score(args.run_dir, data_cutoff=args.cutoff)
    elif args.command == "run":
        if args.offline and not args.cutoff:
            parser.error("--offline needs --cutoff")
        today = date.today().isoformat()
        cutoff = args.cutoff or today
        if not args.offline and cutoff != today:
            parser.error(f"Data can only be downloaded for today ({today}); use --offline to reproduce {cutoff}.")
        run_dir = args.run_dir or _default_run_dir(cutoff, args.strategy)
        pipeline.run(args.strategy, cutoff, run_dir, online=not args.offline, limit=args.limit)
    return 0


def _with_agent(step, args) -> None:
    """Runs a step that may ask the LLM; the assistant of the user's subscription answers the queue and
    the step runs again until nothing is left (src/deep/agent.py). A forced new analysis is forced once."""
    from src.deep import agent

    def once():
        step()
        if hasattr(args, "force"):
            args.force = False

    agent.run_until_answered(once)


def _study(args) -> None:
    from src.i18n import choose

    if args.study == "compare":
        from src.study import compare

        md_p, html_p, json_p = compare.main(
            config_ref=args.config,
            start=args.start,
            end=args.end,
            rebuild=args.rebuild,
            offline=args.offline,
            workers=args.workers,
        )
        print(choose("Comparativa de estrategias completada", "Strategy comparison complete")
              + f":\n  Markdown: {md_p}\n  HTML:     {html_p}\n  JSON:     {json_p}")
        return
    if args.study == "growth-model":
        from src.study import growth_study

        md_p, json_p = growth_study.run(
            rebuild=args.rebuild,
            workers=args.workers,
            online=not args.offline,
        )
        print(choose("Estudio de crecimiento completado", "Growth model study complete")
              + f":\n  Markdown: {md_p}\n  JSON:     {json_p}")
        return
    if args.study == "exit-deterioration":
        from src.study import exit_study

        md_p, json_p = exit_study.run(
            rebuild=args.rebuild,
            workers=args.workers,
        )
        print(choose("Estudio de deterioro completado", "Exit deterioration study complete")
              + f":\n  Markdown: {md_p}\n  JSON:     {json_p}")
        return
    if args.study == "technical":
        from src.study import technical_study

        res = technical_study.run(offline=args.offline, rebuild=args.rebuild)
        out_d = technical_study._out_dir()
        print(choose("Estudio técnico completado", "Technical study complete")
              + f" ({res['n_episodes']} {choose('episodios', 'episodes')}, {res['n_tickers']} tickers):"
              + f"\n  Markdown: {out_d / 'report.md'}\n  JSON:     {out_d / 'results.json'}")
        return
    from src.study import analysis, panel

    if not Path(args.study).is_file() and not (panel.CONFIG_DIR / f"{args.study.replace('-', '_')}.json").is_file():
        known = sorted(p.stem.replace("_", "-") for p in panel.CONFIG_DIR.glob("*.json") if p.stem != "strategy_comparison")
        raise UserError(f"Unknown study {args.study!r}: use compare, growth-model, exit-deterioration, technical"
                        + (f" or {', '.join(known)}" if known else ""))
    cfg = panel.load_config(args.study)
    if args.backtest:
        from src.study import backtest

        path = backtest.main(args.study, args.backtest, args.top or cfg["backtest"]["top_n"],
                             offline=args.offline, rebuild=args.rebuild)
        print(f"Backtest of {', '.join(args.backtest)}: {path}")
        return
    df = panel.build(cfg, rebuild=args.rebuild, offline=args.offline)
    out = panel.out_dir(cfg)
    analysis.run(cfg, df, out)
    print(f"Study {cfg['study_id']}: {len(df)} universe observations; report: {out / 'report.md'}")


def _lab(args) -> None:
    from src import lab as LAB
    from src.i18n import choose

    if LAB.load_draft(args.slug) is None:
        known = ", ".join(sorted(d["slug"] for d in LAB.list_drafts())) or choose("ninguno", "none")
        raise UserError(choose(f"No existe el borrador «{args.slug}» (borradores: {known}).",
                               f"Lab draft {args.slug!r} not found (drafts: {known})."))
    if args.lab_cmd == "eval":
        res = LAB.evaluate_draft_today(args.slug, cutoff=args.cutoff, limit=args.limit, force=args.force)
        fn = res["funnel"]
        print(
            f"{choose('Evaluación', 'Lab eval')} '{args.slug}' ({res['cutoff']}, {res['elapsed_s']}s, "
            f"{choose('caché', 'cache')}={res['used_cache']}): "
            f"SEC {fn['total_sec']} -> {choose('Higiene', 'Hygiene')} {fn['passed_hygiene']} -> "
            f"{choose('Mandato', 'Mandate')} {fn['passed_mandate']} "
            f"(auto {fn['auto_selected']}, manual {fn['manual_eligible']})"
        )
        return
    if args.lab_cmd == "backtest":
        res = LAB.run_backtest(
            args.slug, mode=args.mode, start=args.start, end=args.end,
            rebuild=args.rebuild, workers=args.workers, offline=args.offline,
        )
        a1 = res["escalones"]["e1_fast"]["a1"]
        alpha = choose("n/d", "n/a") if a1["alpha_spy"] is None else f"{a1['alpha_spy']:+.1%}"
        sharpe = choose("n/d", "n/a") if a1["sharpe"] is None else format(a1["sharpe"], ".2f")
        print(
            f"{choose('Simulación', 'Lab backtest')} '{args.slug}' ({res['mode']}, "
            f"{res['period']['start']}->{res['period']['end']}, {res['elapsed_s']}s): "
            f"CAGR A1 {a1['cagr']*100:.1f}%, MaxDD {a1['max_drawdown']*100:.1f}%, "
            f"Sharpe {sharpe}, {choose('coste', 'cost')} {res['cost_bps']:.0f} {choose('pb', 'bp')}, "
            f"{choose('Alfa frente a SPY', 'Alpha vs SPY')} {alpha}"
        )
        return


def _use_facts_zip(path: str) -> None:
    import os
    from pathlib import Path

    from src.screening.config.settings import settings

    zip_path = Path(path).resolve()
    if not zip_path.is_file():
        raise SystemExit(f"companyfacts zip not found: {zip_path}")
    os.environ["FEDERALES_FACTS_ZIP"] = str(zip_path)  # worker processes read it from the environment
    settings.FACTS_ZIP_PATH = zip_path


def _deep(args, parser) -> None:
    from src.deep import run as deep_run

    if args.action == "check":
        from src.db import connect
        from src.deep import llm, tracking

        names = {"bear": "bajista", "base": "normal", "bull": "alcista"}
        checked = tracking.check(connect(), args.cutoff or date.today().isoformat(), only=args.only, strategy=args.strategy)
        if not checked:
            print("No hay análisis DEEP terminados que coincidan con los filtros indicados.")
        for a in checked:
            ass = a["assessment"]
            if a["status"] == "waiting":
                print(f"{a['ticker']:6s} esperando nota de revisión (estado: {ass['thesis_state']} · "
                      f"nivel {ass['alert_level']} {ass['alert_label']} · {ass['reason']})")
                continue
            head = names.get(a["heading"], "sin dirección clara")
            print(f"{a['ticker']:6s} {ass['thesis_state']:10s} | nivel {ass['alert_level']} · {ass['alert_label']} "
                  f"({ass['alert_cause']}) | {ass['reason']} | camino/señales: {head}")
        n = llm.pending() if llm.is_llm_enabled() else 0
        if n:
            print(f"{n} petición(es) de revisión esperan respuesta en {llm.queue_dir()} (las contesta el asistente LLM elegido en Ajustes); después vuelve a lanzar `deep check`.")
        return
    if args.action == "resume":
        res = deep_run.resume(online=not args.offline)
        for tk, stage in res.items():
            print(f"{tk:6s} {stage}")
        if not res:
            print("No hay análisis DEEP en curso.")
        return
    if args.action == "review":
        if not args.only:
            parser.error("deep review needs --only TICKER [TICKER ...]")
        res = deep_run.review(
            only=args.only,
            strategy=args.strategy,
            cutoff=args.cutoff,
            online=not args.offline,
            force=bool(args.force),
            reread=bool(getattr(args, "reread", False)),
        )
        for tk, info in res.items():
            rec_s = f" | conciliación: {info['reconciliation_status']}" if info.get("reconciliation_status") else ""
            tr_s = f" | disparadores resueltos: {info['triggers_resolved']}" if info.get("triggers_resolved") else ""
            print(f"{tk:6s} {info['stage']:16s} ({info['strategy_id']} · {info['cutoff']}){rec_s}{tr_s}")
        return
    if args.action == "reconcile":
        from src.db import connect
        from src.deep import llm as deep_llm, reconcile as REC

        if not args.analysis_id:
            parser.error("deep reconcile needs --analysis-id ID")
        conn = connect()
        try:
            if conn.execute("SELECT 1 FROM analysis WHERE id = ?", (args.analysis_id,)).fetchone() is None:
                raise UserError(f"DEEP analysis #{args.analysis_id} does not exist.")
            llm_on = deep_llm.is_llm_enabled(conn)
            res = REC.reconcile(conn, args.analysis_id, prev_analysis_id=args.prev_id, run_llm=llm_on)
            if not res:
                print("No existe un análisis anterior de la misma estrategia para conciliar.")
                return
            print(f"Conciliación #{res['prev_analysis_id']} -> #{res['new_analysis_id']}: {res['status']}")
        finally:
            conn.close()
        return
    if args.action == "base-rates":
        from src.db import connect
        from src.deep import base_rates

        print(base_rates.run(connect(), args.cutoff or date.today().isoformat()))
        return
    if not args.run_dir:
        parser.error("deep needs --run-dir")
    _require_run_dir(args.run_dir, "company_scores.json", "score")
    if args.action == "baseline":
        from src.deep import baseline

        print(baseline.run(args.run_dir, online=not args.offline))
        return
    for ticker, stage in deep_run.run(args.run_dir, only=args.only, online=not args.offline).items():
        print(f"{ticker:6s} {stage}")


def _macro(args) -> None:
    from src.deep import llm as deep_llm
    from src.macro import engine as macro_engine

    snap, json_path, md_path = macro_engine.run(
        cutoff=args.cutoff,
        online=not args.offline,
        explain=args.explain,
        include_tracked=bool(getattr(args, "include_tracked", False)),
    )
    if snap.get("complete") is False:
        from src.i18n import choose
        print(choose("Lectura Macro incompleta. Sin cambios automáticos.",
                     "Incomplete Macro reading. No automatic changes."), ", ".join(snap["incomplete_series"]))
        return
    print(snap["deep_context_line"])
    alloc = snap["allocation"]
    w_str = " · ".join(f"{alloc['labels'].get(k, k)}: {F.pct(v, 0)}" for k, v in alloc["suggested_weights"].items())
    print(f"Orientación dinero nuevo: {w_str}")
    if snap["tactical"]["alert_level"]:
        print(f"Aviso Macro nivel {snap['tactical']['alert_level']} ({snap['tactical']['alert_label']}): {snap['tactical']['note']}")
    tsum = snap.get("tracked_summary")
    if tsum:
        n_po = len(tsum.get("price_only") or [])
        n_hit = len(tsum.get("entry_level_hit") or [])
        n_dr = len(tsum.get("deep_required") or [])
        print(f"Empresas seguidas ({tsum['targets']}): {n_po} solo ajuste de precio, {n_hit} en nivel de entrada técnico, {n_dr} requieren revisar DEEP.")
    if snap.get("explain_status") == "waiting":
        print(
            f"Petición de explicación macro esperando respuesta en {deep_llm.queue_dir()} "
            f"(asistente LLM · clave {snap.get('explain_queue_key')}); después vuelve a lanzar `honey_money macro --cutoff {snap['cutoff']} --explain --offline`."
        )
    elif snap.get("explain_status") == "invalid":
        print("La explicación LLM no pasó la validación y no se publicó:", "; ".join(snap.get("explain_errors") or []))
    elif snap.get("explain_status") == "skipped_no_llm":
        print("Lectura LLM omitida: modo mecánico (sin LLM) activo en Ajustes.")
    elif snap.get("explain_status") == "done":
        print("Lectura LLM integrada incluida.")
    print(f"Corte Macro {snap['cutoff']} guardado en la base de datos.")


def _technical(args) -> List[str]:
    """Prints the plans; returns the tickers that ended in error (the command then exits with code 1)."""
    from src.deep import llm as deep_llm
    from src.technical import engine as tech_engine

    rows = tech_engine.run(
        cutoff=args.cutoff,
        only=args.only,
        online=not args.offline,
        explain=args.explain,
        current_position_pct=args.position_pct,
        strategy=args.strategy,
    )
    if not rows:
        print("No se encontraron análisis DEEP terminados para los filtros indicados.")
        return []
    waiting = 0
    skipped_no_llm = False
    for r in rows:
        if r["status"] == "vetoed":
            print(f"{r['ticker']:6s} sin plan: {r['error']}")
            continue
        if r["status"] != "ok":
            print(f"{r['ticker']:6s} ERROR: {r['error']}")
            continue
        beta_s = f"beta={r['beta']:.2f}" if r.get("beta") is not None else "beta=n/d"
        print(
            f"{r['ticker']:6s} {r['plan_status']:26s} | precio {r['price']:7.2f} $ (máx {r['max_price']:7.2f} $) "
            f"| {r['regime']:18s} | {beta_s} -> {r['md_path']}"
        )
        if r.get("explain_status") == "waiting":
            waiting += 1
        elif r.get("explain_status") == "skipped_no_llm":
            skipped_no_llm = True
    if skipped_no_llm:
        print("Guía narrativa LLM omitida: modo mecánico (sin LLM) activo en Ajustes.")
    if waiting:
        print(
            f"{waiting} petición(es) técnicas esperando respuesta en {deep_llm.queue_dir()} "
            "(las contesta el asistente LLM elegido en Ajustes); después vuelve a lanzar `honey_money technical ... --explain --offline`."
        )
    return [r["ticker"] for r in rows if r["status"] not in ("ok", "vetoed")]


def _local_host(host: str) -> str:
    """Address this computer's browser uses: a server listening on every interface is opened on 127.0.0.1."""
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host


def _ui(args, parser) -> None:
    import socket
    import threading
    import time
    import webbrowser

    if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
        parser.error("HTTPS requires both --ssl-certfile and --ssl-keyfile")
    scheme = "https" if args.ssl_certfile else "http"
    local = _local_host(args.host)
    url = f"{scheme}://{local}:{args.port}/"
    if not args.no_open:
        def _open_when_ready() -> None:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection((local, int(args.port)), timeout=0.4):
                        webbrowser.open(url)
                        return
                except OSError:
                    time.sleep(0.2)
        threading.Thread(target=_open_when_ready, daemon=True).start()
    print(f"Honey Money disponible en {url} (Ctrl+C para detener)")
    import uvicorn

    kwargs = {
        "host": args.host,
        "port": args.port,
        "reload": args.reload,
        "log_level": "info",
    }
    if args.ssl_certfile and args.ssl_keyfile:
        kwargs["ssl_certfile"] = args.ssl_certfile
        kwargs["ssl_keyfile"] = args.ssl_keyfile
    if args.reload:
        uvicorn.run("src.ui.app:create_app", factory=True, **kwargs)
    else:
        from src.ui.app import create_app

        server_holder = {}

        def _request_exit() -> None:
            srv = server_holder.get("server")
            if srv is not None:
                srv.should_exit = True

        app = create_app(
            auto_update=not bool(getattr(args, "no_auto_update", False)),
            auto_shutdown=not bool(getattr(args, "no_auto_shutdown", False)),
            shutdown_enabled=True,
            shutdown_callback=_request_exit,
            trusted_hosts=[args.host],
        )
        cfg_kwargs = {k: v for k, v in kwargs.items() if k != "reload"}
        config = uvicorn.Config(app, **cfg_kwargs)
        server = uvicorn.Server(config)
        server_holder["server"] = server
        server.run()


def _demo(args) -> None:
    import os
    import shutil
    import socket
    import tempfile
    import threading
    import time
    import webbrowser

    from src.demo import seed_demo_data
    from src.screening.config.settings import settings

    tmp_dir = Path(tempfile.mkdtemp(prefix="honey_money_demo_"))
    demo_lang = (getattr(args, "lang", None) or "es").strip().lower()
    prev_env = {k: os.environ.get(k) for k in ("FEDERALES_DATA_DIR", "FEDERALES_CACHE_DIR", "SEC_EDGAR_DIR", "HONEY_MONEY_DEMO", "HONEY_MONEY_LANG")}
    prev_paths = (settings.DATA_DIR, settings.CACHE_DIR, settings.SEC_DIR)
    try:
        os.environ["FEDERALES_DATA_DIR"] = str(tmp_dir)
        os.environ["FEDERALES_CACHE_DIR"] = str(tmp_dir / "cache")
        os.environ["SEC_EDGAR_DIR"] = str(tmp_dir / "sec_edgar")
        os.environ["HONEY_MONEY_DEMO"] = "1"
        os.environ["HONEY_MONEY_LANG"] = demo_lang
        settings.DATA_DIR = tmp_dir
        settings.CACHE_DIR = tmp_dir / "cache"
        settings.SEC_DIR = tmp_dir / "sec_edgar"

        t0 = time.monotonic()
        info = seed_demo_data(tmp_dir, lang=demo_lang)
        elapsed = time.monotonic() - t0

        local = _local_host(args.host)
        url = f"http://{local}:{args.port}/"
        if demo_lang == "en":
            print(
                f"Honey Money (DEMO MODE) ready in {elapsed:.2f} s · 4 fictional companies ({', '.join(info['tickers'])})\n"
                f"  URL:  {url}\n"
                f"  Temp DB: {info['db_path']} (your real DB is never touched; Ctrl+C to stop)"
            )
        else:
            print(
                f"Honey Money (MODO DEMO) listo en {elapsed:.2f} s · 4 empresas ficticias ({', '.join(info['tickers'])})\n"
                f"  URL:  {url}\n"
                f"  Base temporal: {info['db_path']} (tu base real no se toca; Ctrl+C para detener)"
            )
        if not args.no_open:
            def _open_when_ready() -> None:
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection((local, int(args.port)), timeout=0.4):
                            webbrowser.open(url)
                            return
                    except OSError:
                        time.sleep(0.15)
            threading.Thread(target=_open_when_ready, daemon=True).start()

        import uvicorn
        from src.ui.app import create_app

        server_holder: dict = {}

        def _request_exit() -> None:
            srv = server_holder.get("server")
            if srv is not None:
                srv.should_exit = True

        app = create_app(
            auto_update=False,
            auto_shutdown=not bool(getattr(args, "no_auto_shutdown", False)),
            shutdown_enabled=True,
            shutdown_callback=_request_exit,
            demo_mode=True,
            trusted_hosts=[args.host],
        )
        config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info")
        server = uvicorn.Server(config)
        server_holder["server"] = server
        server.run()
    finally:
        settings.DATA_DIR, settings.CACHE_DIR, settings.SEC_DIR = prev_paths
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if not getattr(args, "keep_temp", False):
            import gc
            gc.collect()
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _update(args) -> None:
    if args.fast:
        from src.portfolio.update import run_fast_update

        res = run_fast_update(
            cutoff=args.cutoff,
            online=not args.offline,
            force_refresh=not args.offline,
            refresh_macro=not args.no_macro,
        )
        ret_s = F.pct(res["weighted_expected_return"]) or "n/d"
        print(
            f"Actualización rápida ({res['cutoff']}): {res['tickers_updated']} tickers · EUR/USD {F.num(res['fx_eurusd'], 4)} | "
            f"Portfolio: {res['portfolio_positions']} posiciones ({F.num(res['portfolio_value_eur'], 2)} € · rentabilidad esperada {ret_s}) | "
            f"Watchlist: {res['watchlist_active']} activas | Dividendos propuestos: +{res['dividends_proposed']} | "
            f"Splits nuevos: +{res['splits_added']} | Alertas: {res['alerts_count']}"
        )
        return

    from src.monitoring.update import run_full_update

    res = run_full_update(
        cutoff=args.cutoff,
        online=not args.offline,
        force_refresh=not args.offline,
        refresh_macro=not args.no_macro,
    )
    ret_s = F.pct(res["weighted_expected_return"]) or "n/d"
    print(
        f"Actualización completa ({res['cutoff']}): {res['tickers_updated']} tickers · EUR/USD {F.num(res['fx_eurusd'], 4)} | "
        f"Portfolio: {res['portfolio_positions']} pos. ({F.num(res['portfolio_value_eur'], 2)} € · rentabilidad esperada {ret_s}) | "
        f"Watchlist: {res['watchlist_active']} activas | Disparadores activos: {res['triggers_active']} (+{res['new_events']} nuevos) | "
        f"Noticias contexto: +{res['news_added']} | Calendario: {res['calendar_events']} eventos"
    )


def _health(args) -> None:
    from src.db import connect
    from src.financials import health

    conn = connect()
    if args.accept or args.reject:
        try:
            print(health.decide(conn, args.accept or args.reject, accept=bool(args.accept)))
        except ValueError as exc:  # unknown or already decided proposal
            raise UserError(f"{exc} (`honey_money health --proposals` lists the pending ones)") from exc
        return
    if args.splits and not args.run_dir:
        print(health.render_splits(health.splits_report()))
        return
    if args.proposals or not args.run_dir:
        rows = health.proposals(conn)
        print(f"{len(rows)} pending proposals" + ("" if rows else " (none)"))
        for r in rows:
            print(f"  [{r['id']}] {r['ticker']} {r['category']}: {r['cause']} -> {r['type']} {r['concept']} {r['tag']}".rstrip())
        return
    _require_run_dir(args.run_dir, "run.json", "screen")
    meta = json.loads((Path(args.run_dir) / "run.json").read_text(encoding="utf-8"))
    health.record(conn, args.run_dir, meta["strategy_id"])
    rep = health.report(conn, args.run_dir)
    result = health.review(conn, rep, force=args.review)
    if result["status"] == "waiting":
        print(f"LLM review waiting for the assistant LLM: {result['detail']}; run again afterwards.")
    elif result["status"] in ("skipped", "rejected"):
        print(f"LLM review {result['status']}: {result['detail']}")
    text = health.render(rep, result if result["status"] == "done" else None)
    (Path(args.run_dir) / "data_quality.md").write_text(text, encoding="utf-8")
    print(text)


def _fetch(args) -> None:
    if args.what == "universe":
        from src.fetch import sec_universe
        sec_universe.run()
    elif args.what == "facts":
        from src.fetch import companyfacts
        companyfacts.run()
    elif args.what == "splits":
        from src.fetch import splits as fetch_splits
        fetch_splits.run(cutoff=args.cutoff, online=not args.offline, refresh=args.refresh)
    elif args.what == "market":
        from src.fetch import market_data
        market_data.run(args.cutoff, refresh=args.refresh)
    elif args.what == "statements":
        _require_run_dir(args.run_dir, "run.json", "screen")
        pipeline.score(args.run_dir, fetch_statements=True)
    elif args.what == "xbrl":
        from src.fetch import sec_xbrl
        for rd in args.run_dir:
            _require_run_dir(rd, "filter.json", "screen")
        sec_xbrl.run(sec_xbrl.targets_of_runs(args.run_dir), args.cutoff, workers=args.workers)
    else:
        from src.fetch import sec_documents
        _require_run_dir(args.run_dir, "filter.json", "screen")
        sec_documents.run(args.run_dir, args.cutoff, workers=args.workers)


if __name__ == "__main__":
    sys.exit(main())
