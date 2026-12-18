"""Full deterministic update orchestrator (`federales update`, zero LLM calls).

Combines:
1. Phase 3 fast market update (Macro + batch prices/splits/dividends/EUR-USD + Portfolio/Watchlist snapshots).
2. Unified calendar before evaluating technical entry alerts.
3. Phase 4 objective triggers (incremental SEC 10-K/10-Q/8-K/13D, Form 4 insiders, deterministic `deep check`,
   relative drawdown vs SPY and DEEP age).
4. Phase 4 Finnhub news (recent context only; never triggers revision).
"""
from __future__ import annotations

from datetime import date
import logging
import sqlite3
from typing import Any, Dict, Optional

from src.db import connect
from src.monitoring.calendar import sync_calendar
from src.monitoring.config import load as load_mon_cfg
from src.monitoring.news import sync_company_news
from src.monitoring.triggers import evaluate_triggers
from src.portfolio.config import load as load_pf_cfg
from src.portfolio.market import fetch_market_batch
from src.portfolio.update import _tracked_tickers, run_fast_update

logger = logging.getLogger(__name__)


def run_full_update(
    cutoff: Optional[str] = None,
    online: bool = True,
    force_refresh: bool = True,
    refresh_macro: bool = True,
    conn: Optional[sqlite3.Connection] = None,
    review_kind: str = "update",
) -> Dict[str, Any]:
    """Runs the complete deterministic update (zero LLM calls): Macro + tracked companies + retention."""
    from src import state as _state

    cut = (cutoff or date.today().isoformat())[:10]
    date.fromisoformat(cut)
    own_conn = conn is None
    db = conn or connect()
    try:
        position_fills = {}
        fast_res = run_fast_update(
            position_fills=position_fills,
            cutoff=cut,
            online=online,
            force_refresh=force_refresh,
            refresh_macro=refresh_macro,
            conn=db,
        )

        # Reuse the just-cached market series from disk (no second Yahoo batch download)
        pf_cfg = load_pf_cfg()
        mon_cfg = load_mon_cfg()
        bench = pf_cfg["market"]["benchmark_symbol"]
        tickers = _tracked_tickers(db, cutoff=cut, cfg=pf_cfg)
        market_data = fetch_market_batch(
            sorted(set(tickers) | {bench}),
            cut,
            online=False,
            force_refresh=False,
            cfg=pf_cfg,
        )

        logger.info("Actualizando calendario unificado (resultados, dividendos e hitos DEEP)...")
        cal_res = sync_calendar(db, cut, market_data=market_data, online=online, cfg=mon_cfg)

        logger.info("Comprobando empresas seguidas (SEC, directivos, seguimiento, precios y niveles técnicos)...")
        trig_res = evaluate_triggers(db, cut, market_data, online=online, cfg=mon_cfg, review_kind=review_kind,
                                     position_fills=position_fills)

        logger.info("Actualizando noticias de contexto (Finnhub)...")
        news_res = sync_company_news(db, cut, online=online, cfg=mon_cfg)

        cleanup_res = _state.cleanup_retention(db, as_of=cut)
        from src.monitoring.maintenance import prune_disk_caches

        cache_res = prune_disk_caches(conn=db, as_of=cut, cfg=mon_cfg)

        return {
            **fast_res,
            "mode": "full",
            "monitoring": trig_res,
            "news": news_res,
            "calendar": cal_res,
            "cleanup": cleanup_res,
            "cache_maintenance": cache_res,
            "new_events": trig_res["new_events"],
            "triggers_active": trig_res["triggers_active"],
            "news_added": news_res["articles_added"],
            "calendar_events": cal_res["events_synced"],
        }
    finally:
        if own_conn:
            db.close()
