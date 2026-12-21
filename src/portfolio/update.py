"""Fast update orchestrator (`federales update --fast`, zero LLM calls).

Runs in seconds:
1. Refreshes deterministic Macro snapshot (no LLM).
2. Batch-fetches daily prices, splits, dividends and EUR/USD + SPY ONLY for active Portfolio + Watchlist
   (and finished DEEP tickers if any), respecting the funnel.
3. Syncs corporate splits and creates 1-click dividend proposals for newly eligible ex-dates.
4. Evaluates Portfolio + Watchlist (recalculating DEEP expected return at today's price in Python)
   and persists day-1 snapshots into `tracking_snapshot` and `portfolio_snapshot`.
"""
from __future__ import annotations

from datetime import date, timedelta
import logging
import sqlite3
from typing import Any, Dict, List, Optional

from src.db import connect, upsert
from src.macro import engine as macro_engine
from src.portfolio.config import load as load_cfg
from src.portfolio.market import fetch_eurusd, tracked_quotes, sync_symbols
from src.portfolio.metrics import evaluate_portfolio, evaluate_watchlist, latest_fast_quality_map
from src.portfolio.store import sync_splits_and_propose_dividends

logger = logging.getLogger(__name__)


def _tracked_tickers(conn: sqlite3.Connection, cutoff: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    c = cfg or load_cfg()
    cut_d = date.fromisoformat((cutoff or date.today().isoformat())[:10])
    closed_days = int((c.get("journal") or {}).get("closed_price_tracking_days", 400))
    closed_since = (cut_d - timedelta(days=closed_days)).isoformat()
    rows = conn.execute(
        "SELECT ticker FROM portfolio_position WHERE status='open' "
        "UNION SELECT ticker FROM portfolio_position WHERE status='closed' AND closed_at >= ? "
        "UNION SELECT ticker FROM watchlist_item WHERE status='active' "
        "UNION SELECT DISTINCT c.ticker FROM analysis a JOIN company c ON c.cik=a.cik WHERE a.stage='done'",
        (closed_since,),
    ).fetchall()
    return sorted({str(r["ticker"]).upper() for r in rows if r["ticker"]})


def run_fast_update(
    cutoff: Optional[str] = None,
    online: bool = True,
    force_refresh: bool = True,
    refresh_macro: bool = True,
    conn: Optional[sqlite3.Connection] = None,
    position_fills: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Executes the fast deterministic update (zero LLM) and stores periodic snapshots in SQLite."""
    cut = (cutoff or date.today().isoformat())[:10]
    date.fromisoformat(cut)
    cfg = load_cfg()
    own_conn = conn is None
    db = conn or connect()

    try:
        macro_ok = False
        macro_alert_level = None
        if refresh_macro:
            try:
                snap, _, _ = macro_engine.run(cutoff=cut, online=online, explain=False)
                macro_ok = snap.get("complete", True)
                if macro_ok:
                    macro_alert_level = snap["tactical"]["alert_level"]
            except Exception as exc:
                logger.warning("Macro fast update skipped (%s)", exc)

        sync_symbols(db, cut)
        tickers = _tracked_tickers(db, cutoff=cut, cfg=cfg)
        bench = cfg["market"]["benchmark_symbol"]
        batch_symbols = sorted(set(tickers) | {bench})
        logger.info("Actualización rápida (%s): %d tickers + %s + EUR/USD...", cut, len(tickers), bench)

        market_data = tracked_quotes(db, batch_symbols, cut, online=online, force_refresh=force_refresh, cfg=cfg)
        fx_df = fetch_eurusd(cut, online=online, force_refresh=force_refresh, cfg=cfg)
        spy_df = market_data.get(bench)

        sync_res = sync_splits_and_propose_dividends(db, market_data, fx_df, cut, cfg=cfg)

        fq_map = latest_fast_quality_map(db)
        pf = evaluate_portfolio(db, market_data, fx_df, spy_df, cut, fast_quality=fq_map, cfg=cfg)
        wl = evaluate_watchlist(db, market_data, fx_df, cut, fast_quality=fq_map, cfg=cfg)

        # Persist periodic day-1 snapshots for Portfolio positions and active Watchlist items
        for p in pf["open_positions"]:
            if position_fills is not None and p["effective_target_weight"] > 0:
                position_fills[p["cik"]] = p["weight"] / p["effective_target_weight"]
            upsert(
                db,
                "tracking_snapshot",
                {
                    "as_of": cut,
                    "cik": p["cik"],
                    "strategy_id": p["strategy_id"],
                    "context": "portfolio",
                    "ticker": p["ticker"],
                    "price_usd": p["price_usd"],
                    "fx_eurusd": pf["fx_eurusd"],
                    "expected_return": p["expected_return"],
                    "max_acceptable_price": p["max_acceptable_price"],
                    "thesis_state": p["thesis_state"],
                    "alert_level": p["alert_level"],
                    "alert_label": p["alert_label"],
                    "tech_status": p["tech_status"],
                },
                ["as_of", "cik", "strategy_id", "context"],
            )

        for w in wl["active"]:
            upsert(
                db,
                "tracking_snapshot",
                {
                    "as_of": cut,
                    "cik": w["cik"],
                    "strategy_id": w["strategy_id"],
                    "context": "watchlist",
                    "ticker": w["ticker"],
                    "price_usd": w["price_usd"],
                    "fx_eurusd": pf["fx_eurusd"],
                    "expected_return": w["expected_return"],
                    "max_acceptable_price": w["effective_ceiling"],
                    "thesis_state": w["thesis_state"],
                    "alert_level": w["alert_level"],
                    "alert_label": w["alert_label"],
                    "tech_status": w["tech_status"],
                },
                ["as_of", "cik", "strategy_id", "context"],
            )

        s = pf["summary"]
        upsert(
            db,
            "portfolio_snapshot",
            {
                "as_of": cut,
                "total_value_usd": s["total_value_usd"],
                "total_value_eur": s["total_value_eur"],
                "cost_basis_usd": s["cost_basis_usd"],
                "cost_basis_eur": s["cost_basis_eur"],
                "dividends_net_usd": s["dividends_net_usd"],
                "dividends_net_eur": s["dividends_net_eur"],
                "twr_usd": s["twr_usd"],
                "twr_eur": s["twr_eur"],
                "spy_twr_usd": s["spy_twr_usd"],
                "spy_twr_eur": s["spy_twr_eur"],
                "mwr_usd": s["mwr_usd"],
                "mwr_eur": s["mwr_eur"],
                "weighted_expected_return": s["weighted_expected_return"],
                "deep_coverage_weight": s["deep_coverage_weight"],
                "weighted_beta": s["weighted_beta"],
                "fx_eurusd": pf["fx_eurusd"],
                "positions_count": s["open_count"],
            },
            ["as_of"],
        )
        db.commit()

        return {
            "cutoff": cut,
            "online": online,
            "macro_updated": macro_ok,
            "macro_alert_level": macro_alert_level,
            "tickers_updated": len(tickers),
            "fx_eurusd": pf["fx_eurusd"],
            "splits_added": sync_res["splits_added"],
            "dividends_proposed": sync_res["dividends_proposed"],
            "portfolio_positions": s["open_count"],
            "portfolio_value_eur": s["total_value_eur"],
            "portfolio_value_usd": s["total_value_usd"],
            "weighted_expected_return": s["weighted_expected_return"],
            "watchlist_active": len(wl["active"]),
            "alerts_count": len(pf["alerts"]) + len(wl["alerts"]),
        }
    finally:
        if own_conn:
            db.close()
