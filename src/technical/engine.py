"""End-to-end orchestrator for `federales technical`.

Connects:
  - DEEP (`data/federales.db` scenarios, rules, dates, `deep check` reviews),
  - `src/macro/` (`technical_contract`),
  - `src/technical/fetch.py` (Twelve Data primary + Yahoo fallback, cached locally),
  - `src/technical/profile.py` + `planner.py` + `report.py` + optional `explain.py`,
  and persists outputs to `data/technical/<cutoff>_<TICKER>.md/.json` and SQLite `technical_plan`.
"""
from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.db import connect, upsert
from src.screening.config.settings import settings
from src.technical.bridge import list_deep_targets, load_deep_context, load_macro_contract
from src.technical.config import load
from src.deep.llm import is_llm_enabled as _is_llm_enabled
from src.technical.explain import run_explain
from src.technical.fetch import fetch_daily_ohlcv
from src.technical.planner import build_position_plan
from src.technical.profile import build_technical_profile
from src.technical.report import render_markdown


def run(
    cutoff: Optional[str] = None,
    only: Optional[List[str]] = None,
    online: bool = True,
    explain: bool = False,
    current_position_pct: float = 0.0,
    strategy: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Runs technical profile + position plan for finished DEEP `(cik, strategy_id)` pairs up to `cutoff`."""
    c = load()
    cut = cutoff or date.today().isoformat()
    with closing(connect()) as conn:
        return _run(conn, c, cut, only, online, explain, current_position_pct, strategy)


def _run(conn, c, cut, only, online, explain, current_position_pct, strategy):
    from src.state import fast_entry_veto

    targets = list_deep_targets(conn, cut, only=only, strategy=strategy)
    if not targets:
        return []

    macro_contract = load_macro_contract(cut, online=online, conn=conn)
    spy_sym = c["data"]["benchmark_symbol"]
    spy_df, spy_prov, _, _ = fetch_daily_ohlcv(spy_sym, cut, online=online, cfg=c)

    out_dir = settings.DATA_DIR / "technical"
    out_dir.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, Any]] = []

    positions = {}
    if conn.execute("SELECT 1 FROM portfolio_position WHERE opened_at<=? AND (closed_at IS NULL OR closed_at>?)",
                    (cut, cut)).fetchone():
        from src.portfolio.market import fetch_eurusd, fetch_market_batch
        from src.portfolio.metrics import evaluate_portfolio
        from src.portfolio.update import _tracked_tickers

        market = fetch_market_batch(_tracked_tickers(conn, cut), cut, online=False)
        fx = fetch_eurusd(cut, online=False)
        pf = evaluate_portfolio(conn, market, fx, None, cut)
        positions = {pos["cik"]: pos for pos in pf["open_positions"]}

    for tgt in targets:
        ticker = tgt["ticker"]
        veto = fast_entry_veto(conn, tgt["cik"], tgt["strategy_id"], cut)
        if veto:      # the strategy keeps it out: an expected outcome, not a failure
            results.append({"ticker": ticker, "strategy_id": tgt.get("strategy_id") or "", "status": "vetoed",
                            "error": f"Veto de entrada FAST: {veto}"})
            continue
        try:
            deep_ctx = load_deep_context(conn, int(tgt["id"]), cut, cfg=c)
        except ValueError as exc:
            results.append({"ticker": ticker, "strategy_id": tgt.get("strategy_id") or "", "status": "error", "error": str(exc)})
            continue
        df_daily, prov, q_status, q_warns = fetch_daily_ohlcv(ticker, cut, online=online, cfg=c)
        if df_daily.empty:
            results.append({"ticker": ticker, "status": "error", "error": "; ".join(q_warns)})
            continue

        profile = build_technical_profile(
            ticker=ticker,
            df_daily_raw=df_daily,
            spy_daily_raw=spy_df,
            analysis_date=cut,
            provider=prov,
            spy_provider=spy_prov,
            include_chart=True,
            quality_status=q_status,
            quality_warnings=q_warns,
            cfg=c,
            strategy_id=deep_ctx["strategy_id"],
        )
        position = positions.get(deep_ctx["cik"], {})
        plan = build_position_plan(
            deep_ctx=deep_ctx,
            profile=profile,
            macro_contract=macro_contract,
            current_position_pct=current_position_pct,
            portfolio_weight=position.get("weight"),
            target_position_weight=position.get("effective_target_weight"),
            cfg=c,
        )

        commentary: Optional[Dict[str, Any]] = None
        explain_status = "off"
        explain_key: Optional[str] = None
        explain_errors: List[str] = []
        if explain:
            if not _is_llm_enabled(conn):
                explain_status = "skipped_no_llm"
            else:
                explain_key, commentary, explain_errors = run_explain(conn, profile, plan, cfg=c)
                if commentary is not None:
                    explain_status = "done"
                elif explain_errors:
                    explain_status = "invalid"
                else:
                    explain_status = "waiting"

        bundle = {
            "profile": profile,
            "plan": plan,
            "analysis_mode": deep_ctx.get("analysis_mode", "llm"),
            "explain_status": explain_status,
            "explain_queue_key": explain_key if explain_status == "waiting" else None,
            "explain_errors": explain_errors,
            "llm_commentary": commentary,
        }

        strat_id = deep_ctx.get("strategy_id") or ""
        strat_slug = strat_id.lower() if strat_id else "default"
        json_path = out_dir / f"{cut}_{ticker}_{strat_slug}.json"
        md_path = out_dir / f"{cut}_{ticker}_{strat_slug}.md"
        json_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(render_markdown(profile, plan, commentary=commentary), encoding="utf-8")

        upsert(
            conn,
            "technical_plan",
            {
                "cik": deep_ctx["cik"],
                "strategy_id": strat_id,
                "ticker": ticker,
                "analysis_id": deep_ctx["analysis_id"],
                "analysis_mode": deep_ctx.get("analysis_mode", "llm"),
                "cutoff": cut,
                "config_version": c["version"],
                "price": profile["current_price"]["close"],
                "max_acceptable_price": plan["price_valuation_alignment"]["maximum_acceptable_price"],
                "plan_status": plan["plan_status"],
                "regime": profile["regime"]["value"],
                "extension": profile["extension"]["extension_status"],
                "technical_reliability": profile["technical_reliability"],
                "allow_average_down": int(plan["allow_average_down"]),
                "allow_pyramiding": int(plan["allow_pyramiding"]),
                "thesis_state": plan["fundamental_context"]["thesis_state"],
                "alert_level": plan["fundamental_context"]["alert_level"],
                "macro_alert_level": int(plan["macro_context"]["alert_level"]),
                "profile_json": profile,
                "plan_json": plan,
                "explain_json": commentary,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
            ["cik", "strategy_id", "cutoff"],
        )
        from src import state as st
        st.sync_pair_state(conn, deep_ctx["cik"], strat_id, as_of=cut, commit=False)
        conn.commit()

        results.append({
            "ticker": ticker,
            "strategy_id": strat_id,
            "status": "ok",
            "plan_status": plan["plan_status"],
            "price": profile["current_price"]["close"],
            "max_price": plan["price_valuation_alignment"]["maximum_acceptable_price"],
            "regime": profile["regime"]["value"],
            "beta": profile["market_sensitivity"].get("beta_2y_weekly"),
            "explain_status": explain_status,
            "explain_queue_key": explain_key,
            "md_path": str(md_path),
            "json_path": str(json_path),
        })

    return results
