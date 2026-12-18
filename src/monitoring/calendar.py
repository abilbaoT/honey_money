"""Unified calendar engine for active Portfolio and Watchlist companies.

Combines 3 objective sources into `calendar_event`:
1. Upcoming quarterly earnings (Finnhub global 1-call calendar -> Yahoo Finance fallback -> SEC cadence fallback),
   explicitly marked as `confirmed` vs `estimated`.
2. Upcoming ex-dividend & estimated pay dates ONLY for active dividend payers (at least 1 payment in last 15 months),
   avoiding stale historical dates from Yahoo for former dividend payers.
3. DEEP confirmation milestones (`rule.deadline` where `kind='confirm'`) + verified SEC future dates (`datum.kind='date'`).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import statistics
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

from src.db import upsert
from src.deep import fmt as F
from src.deep.collect import filings as sec_filings
from src.monitoring.config import load as load_cfg
from src.monitoring.triggers import latest_done_analysis, tracked_targets
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)
FINNHUB_EARNINGS_URL = "https://finnhub.io/api/v1/calendar/earnings"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cal_cache_dir() -> Path:
    d = settings.CACHE_DIR / "monitoring" / "calendar"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _is_fresh(path: Path, max_age_hours: float) -> bool:
    if not path.is_file():
        return False
    return (datetime.now().timestamp() - path.stat().st_mtime) < max_age_hours * 3600.0


def _to_iso_date(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, (int, float)) and val > 1e8:
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc).date().isoformat()
        except Exception:
            return None
    s = str(val).strip()[:10]
    try:
        date.fromisoformat(s)
        return s
    except ValueError:
        return None


def _fetch_finnhub_earnings_global(
    cutoff: str,
    horizon_days: int,
    api_key: Optional[str],
    online: bool,
    max_age_hours: float,
) -> Dict[str, List[Dict[str, Any]]]:
    """1 single Finnhub call covers ALL US companies for the next `horizon_days`."""
    end_iso = (date.fromisoformat(cutoff) + timedelta(days=horizon_days)).isoformat()
    dest = _cal_cache_dir() / f"finnhub_earnings_{cutoff}_{end_iso}.json"
    rows: Optional[List[Dict[str, Any]]] = None

    if _is_fresh(dest, max_age_hours):
        try:
            rows = json.loads(dest.read_text(encoding="utf-8"))
        except Exception:
            rows = None

    if rows is None and online and api_key:
        try:
            r = requests.get(
                FINNHUB_EARNINGS_URL,
                params={"from": cutoff, "to": end_iso, "token": api_key},
                timeout=25,
            )
            r.raise_for_status()
            payload = r.json()
            rows = payload.get("earningsCalendar") if isinstance(payload, dict) else []
            if isinstance(rows, list):
                dest.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.warning("Finnhub global earnings calendar failed: %s", exc)
            rows = None

    if rows is None and dest.is_file():
        try:
            rows = json.loads(dest.read_text(encoding="utf-8"))
        except Exception:
            rows = []

    by_tk: Dict[str, List[Dict[str, Any]]] = {}
    for item in rows or []:
        sym = str(item.get("symbol") or "").upper().strip()
        dt = _to_iso_date(item.get("date"))
        if not sym or not dt or dt < cutoff:
            continue
        by_tk.setdefault(sym, []).append(item)
    for lst in by_tk.values():
        lst.sort(key=lambda x: str(x.get("date") or ""))
    return by_tk


def _fetch_yahoo_calendar(
    ticker: str,
    online: bool,
    max_age_hours: float,
) -> Dict[str, Any]:
    """Returns normalized {'earnings_dates': [...], 'ex_div': str|None, 'pay_div': str|None} cached 24h."""
    dest = _cal_cache_dir() / f"yahoo_{ticker.upper()}.json"
    if _is_fresh(dest, max_age_hours):
        try:
            return json.loads(dest.read_text(encoding="utf-8"))
        except Exception:
            pass
    if not online:
        if dest.is_file():
            try:
                return json.loads(dest.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    out: Dict[str, Any] = {"earnings_dates": [], "ex_div": None, "pay_div": None}
    try:
        import yfinance as yf

        cal = yf.Ticker(ticker.upper()).calendar
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)):
                out["earnings_dates"] = [d for d in (_to_iso_date(x) for x in ed) if d]
            else:
                one = _to_iso_date(ed)
                if one:
                    out["earnings_dates"] = [one]
            out["ex_div"] = _to_iso_date(cal.get("Ex-Dividend Date"))
            out["pay_div"] = _to_iso_date(cal.get("Dividend Date"))
            if cal.get("Earnings Average") is not None:
                out["eps_avg"] = float(cal["Earnings Average"])
            if cal.get("Revenue Average") is not None:
                out["rev_avg"] = float(cal["Revenue Average"])
        dest.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        logger.warning("Yahoo calendar failed for %s: %s", ticker, exc)
        if dest.is_file():
            try:
                return json.loads(dest.read_text(encoding="utf-8"))
            except Exception:
                return out
    return out


def _sec_cadence_next_earnings(
    cik: str,
    cutoff: str,
    default_interval: int,
    filings_rows: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Estimates next earnings release from recent 8-K 2.02 or 10-Q/10-K SEC filing dates."""
    rows = filings_rows
    if rows is None:
        try:
            rows = sec_filings(cik, online=False, cutoff=cutoff)
        except Exception:
            rows = []
    if not rows:
        return None
    dates = sorted({
        r["filingDate"]
        for r in rows
        if r.get("filingDate", "") <= cutoff and (
            (r.get("form") == "8-K" and "2.02" in str(r.get("items") or ""))
            or r.get("form") in ("10-Q", "10-K")
        )
    })
    if not dates:
        return None
    # Prefer 8-K 2.02 dates if available
    e8k = sorted({
        r["filingDate"]
        for r in rows
        if r.get("filingDate", "") <= cutoff and r.get("form") == "8-K" and "2.02" in str(r.get("items") or "")
    })
    ref = e8k[-5:] if len(e8k) >= 2 else dates[-5:]
    last_d = date.fromisoformat(ref[-1])
    if len(ref) >= 2:
        gaps = [
            (date.fromisoformat(b) - date.fromisoformat(a)).days
            for a, b in zip(ref, ref[1:])
            if 60 <= (date.fromisoformat(b) - date.fromisoformat(a)).days <= 125
        ]
        step = int(round(statistics.median(gaps))) if gaps else default_interval
    else:
        step = default_interval
    nxt = last_d + timedelta(days=step)
    cut_d = date.fromisoformat(cutoff)
    while nxt < cut_d:
        nxt += timedelta(days=step)
    return nxt.isoformat()


def _dividend_calendar_for_company(
    cik: str,
    ticker: str,
    cutoff: str,
    stock_df: Optional[pd.DataFrame],
    yahoo_cal: Dict[str, Any],
    ccfg: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Builds ex-dividend and pay-date events ONLY for active dividend payers (paid within 15 months)."""
    cut_d = date.fromisoformat(cutoff)
    horizon_d = cut_d + timedelta(days=int(ccfg["extended_horizon_days"]))
    active_since = (cut_d - timedelta(days=int(ccfg["dividend_active_lookback_months"]) * 31)).isoformat()

    recent_divs: List[Tuple[str, float]] = []
    if stock_df is not None and not stock_df.empty and "dividends" in stock_df.columns:
        sub = stock_df[(stock_df["dividends"] > 0) & (stock_df["date"] <= cutoff)]
        for _, r in sub.tail(8).iterrows():
            recent_divs.append((str(r["date"]), float(r["dividends"])))

    has_recent_div = any(d >= active_since for d, _ in recent_divs)
    y_ex = yahoo_cal.get("ex_div")
    y_pay = yahoo_cal.get("pay_div")
    # Also consider active if Yahoo has a confirmed future ex-dividend date or recent (< 15m) ex-date
    if not has_recent_div and not (y_ex and y_ex >= active_since):
        return []

    events: List[Dict[str, Any]] = []
    last_amt = recent_divs[-1][1] if recent_divs else None
    amt_txt = f" (~{last_amt:.2f} $/acc.)" if last_amt else ""

    # Historical pay lag (pay_date - ex_date) if Yahoo shows a matching pair
    pay_lag = int(ccfg["default_dividend_pay_lag_days"])
    if y_ex and y_pay and y_pay >= y_ex:
        lag_d = (date.fromisoformat(y_pay) - date.fromisoformat(y_ex)).days
        if 1 <= lag_d <= 60:
            pay_lag = lag_d

    if y_ex and cutoff <= y_ex <= horizon_d.isoformat():
        events.append({
            "cik": cik, "ticker": ticker, "strategy_id": "",
            "event_type": "ex_dividend", "event_date": y_ex, "time_hint": "",
            "status": "confirmed", "source": "yahoo",
            "title": f"{ticker}: fecha ex-dividendo{amt_txt}",
            "detail": f"Fecha ex-dividendo anunciada ({y_ex}, fuente Yahoo Finance).",
            "payload": {"amount_per_share": last_amt, "pay_date": y_pay},
            "dedup_key": f"exdiv:{cik}:{y_ex[:7]}",
        })
        if y_pay and y_pay >= y_ex and y_pay <= horizon_d.isoformat():
            events.append({
                "cik": cik, "ticker": ticker, "strategy_id": "",
                "event_type": "dividend_pay", "event_date": y_pay, "time_hint": "",
                "status": "confirmed", "source": "yahoo",
                "title": f"{ticker}: pago de dividendo{amt_txt}",
                "detail": f"Fecha de pago anunciada ({y_pay}, ex-dividendo {y_ex}).",
                "payload": {"amount_per_share": last_amt, "ex_date": y_ex},
                "dedup_key": f"divpay:{cik}:{y_pay[:7]}",
            })
        return events

    # Active dividend payer without an announced future ex-date yet -> estimate from historical cadence
    div_dates = [d for d, _ in recent_divs]
    if y_ex and y_ex >= active_since and y_ex not in div_dates:
        div_dates.append(y_ex)
        div_dates.sort()
    if not div_dates:
        return []

    if len(div_dates) >= 2:
        gaps = [
            (date.fromisoformat(b) - date.fromisoformat(a)).days
            for a, b in zip(div_dates[-5:], div_dates[-4:])
            if 25 <= (date.fromisoformat(b) - date.fromisoformat(a)).days <= 375
        ]
        step = int(round(statistics.median(gaps))) if gaps else int(ccfg["default_dividend_interval_days"])
    else:
        step = int(ccfg["default_dividend_interval_days"])

    nxt = date.fromisoformat(div_dates[-1]) + timedelta(days=step)
    while nxt < cut_d:
        nxt += timedelta(days=step)
    if nxt <= horizon_d:
        nxt_iso = nxt.isoformat()
        est_pay = (nxt + timedelta(days=pay_lag)).isoformat()
        events.append({
            "cik": cik, "ticker": ticker, "strategy_id": "",
            "event_type": "ex_dividend", "event_date": nxt_iso, "time_hint": "",
            "status": "estimated", "source": "yahoo",
            "title": f"{ticker}: ex-dividendo estimado{amt_txt}",
            "detail": f"Estimado por cadencia histórica cada ~{step} días (último ex-dividendo: {div_dates[-1]}).",
            "payload": {"amount_per_share": last_amt, "cadence_days": step, "last_ex_date": div_dates[-1]},
            "dedup_key": f"exdiv:{cik}:{nxt_iso[:7]}",
        })
        if est_pay <= horizon_d.isoformat():
            events.append({
                "cik": cik, "ticker": ticker, "strategy_id": "",
                "event_type": "dividend_pay", "event_date": est_pay, "time_hint": "",
                "status": "estimated", "source": "yahoo",
                "title": f"{ticker}: pago de dividendo estimado{amt_txt}",
                "detail": f"Pago estimado (+{pay_lag} días tras ex-dividendo estimado del {nxt_iso}).",
                "payload": {"amount_per_share": last_amt, "ex_date": nxt_iso, "pay_lag_days": pay_lag},
                "dedup_key": f"divpay:{cik}:{est_pay[:7]}",
            })
    return events


def sync_calendar(
    conn: sqlite3.Connection,
    cutoff: str,
    market_data: Optional[Dict[str, pd.DataFrame]] = None,
    online: bool = True,
    cfg: Optional[Dict[str, Any]] = None,
    finnhub_fetcher=None,
    yahoo_fetcher=None,
    filings_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Refreshes `calendar_event` strictly for active Portfolio and Watchlist companies."""
    c = cfg or load_cfg()
    ccfg = c["calendar"]
    api_key = os.getenv(c["news"]["key_env"])
    targets = tracked_targets(conn)
    if not targets:
        return {"companies": 0, "events_synced": 0}

    by_cik: Dict[str, List[Dict[str, Any]]] = {}
    for t in targets:
        by_cik.setdefault(t["cik"], []).append(t)

    max_age = float(ccfg["cache_max_age_hours"])
    horizon = int(ccfg["earnings_horizon_days"])
    ext_horizon = int(ccfg["extended_horizon_days"])
    conf_max = int(ccfg["confirmed_earnings_max_days"])

    if finnhub_fetcher is not None:
        fh_map = finnhub_fetcher(cutoff, horizon, online) or {}
    else:
        fh_map = _fetch_finnhub_earnings_global(cutoff, horizon, api_key, online, max_age)

    y_fetch = yahoo_fetcher or (lambda tk, onl: _fetch_yahoo_calendar(tk, onl, max_age))
    mkt = market_data or {}
    now_ts = _now()
    cut_d = date.fromisoformat(cutoff)
    ext_end = (cut_d + timedelta(days=ext_horizon)).isoformat()

    # Remove future calendar events for companies no longer tracked, and refresh tracked ones cleanly
    tracked_ciks = list(by_cik.keys())
    placeholders = ",".join("?" for _ in tracked_ciks)
    conn.execute(
        f"DELETE FROM calendar_event WHERE event_date >= ? AND cik NOT IN ({placeholders})",
        [cutoff, *tracked_ciks],
    )
    conn.execute(
        f"DELETE FROM calendar_event WHERE event_date >= ? AND cik IN ({placeholders}) "
        "AND event_type != 'earnings'",
        [cutoff, *tracked_ciks],
    )

    events_to_write: List[Dict[str, Any]] = []

    for cik, cik_targets in by_cik.items():
        ticker = cik_targets[0]["ticker"]
        y_cal = y_fetch(ticker, online) or {}

        # 1. Earnings event (Finnhub -> Yahoo -> SEC cadence)
        fh_list = fh_map.get(ticker, [])
        earnings_ev: Optional[Dict[str, Any]] = None
        if fh_list:
            nxt = fh_list[0]
            ev_dt = _to_iso_date(nxt.get("date"))
            if ev_dt and cutoff <= ev_dt <= ext_end:
                hour = str(nxt.get("hour") or "").lower().strip()
                days_away = (date.fromisoformat(ev_dt) - cut_d).days
                status = "confirmed" if (hour in ("bmo", "amc", "dmh") and days_away <= conf_max) else "estimated"
                q_lbl = f"T{nxt['quarter']} FY{nxt['year']}" if nxt.get("quarter") and nxt.get("year") else "trimestrales"
                hr_es = {"bmo": "antes de apertura", "amc": "tras el cierre", "dmh": "durante la sesión"}.get(hour, "")
                detail = f"Resultados {q_lbl}" + (f" ({hr_es})" if hr_es else "") + f" · fuente Finnhub ({'confirmada' if status == 'confirmed' else 'estimada'})."
                earnings_ev = {
                    "cik": cik, "ticker": ticker, "strategy_id": "",
                    "event_type": "earnings", "event_date": ev_dt, "time_hint": hour,
                    "status": status, "source": "finnhub",
                    "title": f"{ticker}: resultados {q_lbl}",
                    "detail": detail,
                    "payload": {
                        "quarter": nxt.get("quarter"), "year": nxt.get("year"),
                        "eps_estimate": nxt.get("epsEstimate"), "revenue_estimate": nxt.get("revenueEstimate"),
                    },
                    "dedup_key": f"earn:{cik}:{ev_dt[:7]}",
                }

        if earnings_ev is None:
            y_dates = [d for d in (y_cal.get("earnings_dates") or []) if cutoff <= d <= ext_end]
            if y_dates:
                ev_dt = y_dates[0]
                rng_txt = f" (rango {y_dates[0]} a {y_dates[-1]})" if len(y_dates) > 1 and y_dates[-1] != y_dates[0] else ""
                earnings_ev = {
                    "cik": cik, "ticker": ticker, "strategy_id": "",
                    "event_type": "earnings", "event_date": ev_dt, "time_hint": "",
                    "status": "estimated", "source": "yahoo",
                    "title": f"{ticker}: resultados trimestrales",
                    "detail": f"Fecha estimada por Yahoo Finance{rng_txt}.",
                    "payload": {"range": y_dates, "eps_avg": y_cal.get("eps_avg"), "rev_avg": y_cal.get("rev_avg")},
                    "dedup_key": f"earn:{cik}:{ev_dt[:7]}",
                }

        # Keep a known upcoming release when both feeds have no data.
        if earnings_ev is None and not conn.execute(
            "SELECT 1 FROM calendar_event WHERE cik=? AND event_type='earnings' AND event_date>=?",
            (cik, cutoff),
        ).fetchone():
            sec_dt = _sec_cadence_next_earnings(
                cik, cutoff, int(ccfg["default_earnings_interval_days"]),
                filings_rows=(filings_map or {}).get(cik),
            )
            if sec_dt and cutoff <= sec_dt <= ext_end:
                earnings_ev = {
                    "cik": cik, "ticker": ticker, "strategy_id": "",
                    "event_type": "earnings", "event_date": sec_dt, "time_hint": "",
                    "status": "estimated", "source": "sec_cadence",
                    "title": f"{ticker}: resultados estimados (cadencia SEC)",
                    "detail": f"Fecha proyectada a partir de la cadencia histórica de presentaciones SEC ({sec_dt}).",
                    "payload": {},
                    "dedup_key": f"earn:{cik}:{sec_dt[:7]}",
                }

        if earnings_ev is not None:
            conn.execute(
                "DELETE FROM calendar_event WHERE cik=? AND event_type='earnings' AND event_date>=?",
                (cik, cutoff),
            )
            events_to_write.append(earnings_ev)

        # 2. Ex-dividend & payment date (only active dividend payers)
        events_to_write.extend(
            _dividend_calendar_for_company(cik, ticker, cutoff, mkt.get(ticker), y_cal, ccfg)
        )

        # 3. DEEP milestones (`rule.deadline`) for each tracked strategy
        for t in cik_targets:
            sid = t["strategy_id"]
            a = latest_done_analysis(conn, cik, sid, cutoff)
            if a is None:
                continue
            ms_rows = conn.execute(
                "SELECT id, deadline, metric, description, source FROM rule "
                "WHERE analysis_id=? AND kind='confirm' AND deadline IS NOT NULL AND deadline >= ? "
                "ORDER BY deadline ASC",
                (a["id"], cutoff),
            ).fetchall()
            for mr in ms_rows:
                dl = str(mr["deadline"])[:10]
                events_to_write.append({
                    "cik": cik, "ticker": ticker, "strategy_id": sid,
                    "event_type": "milestone", "event_date": dl, "time_hint": "",
                    "status": "confirmed", "source": "deep_rule",
                    "title": f"{ticker}: hito DEEP ({mr['metric']})",
                    "detail": F.clean_text(mr["description"]),
                    "payload": {"analysis_id": int(a["id"]), "rule_id": int(mr["id"]), "rule_source": mr["source"]},
                    "dedup_key": f"ms:{a['id']}:{mr['id']}",
                })

        upsert(
            conn,
            "company_sync_state",
            {"cik": cik, "ticker": ticker, "last_calendar_sync": cutoff, "last_updated_at": now_ts},
            ["cik"],
        )

    for ev in events_to_write:
        upsert(
            conn,
            "calendar_event",
            {
                "cik": ev["cik"],
                "ticker": ev["ticker"],
                "strategy_id": ev.get("strategy_id", ""),
                "event_type": ev["event_type"],
                "event_date": ev["event_date"],
                "time_hint": ev.get("time_hint", ""),
                "status": ev["status"],
                "source": ev["source"],
                "title": ev["title"],
                "detail": ev.get("detail", ""),
                "payload_json": json.dumps(ev.get("payload") or {}, ensure_ascii=False, default=str),
                "dedup_key": ev["dedup_key"],
                "updated_at": now_ts,
            },
            ["dedup_key"],
        )

    conn.commit()
    return {"companies": len(by_cik), "events_synced": len(events_to_write)}


def list_calendar_events(
    conn: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
    scope: str = "all",          # all | portfolio | watchlist
    event_type: str = "all",     # all | earnings | dividend | milestone
) -> List[Dict[str, Any]]:
    """Queries `calendar_event` for FullCalendar and agenda lists, enriched with Portfolio/Watchlist context."""
    tracked = tracked_targets(conn)
    pf_ciks = {t["cik"] for t in tracked if t["in_portfolio"]}
    wl_ciks = {t["cik"] for t in tracked if t["in_watchlist"]}
    allowed_ciks = pf_ciks | wl_ciks

    rows = conn.execute(
        "SELECT * FROM calendar_event WHERE event_date >= ? AND event_date <= ? "
        "ORDER BY event_date ASC, ticker ASC, event_type ASC",
        (start_iso, end_iso),
    ).fetchall()

    out: List[Dict[str, Any]] = []
    for r in rows:
        cik = r["cik"]
        if allowed_ciks and cik not in allowed_ciks:
            continue
        in_pf = cik in pf_ciks
        in_wl = cik in wl_ciks
        if scope == "portfolio" and not in_pf:
            continue
        if scope == "watchlist" and not in_wl:
            continue
        et = r["event_type"]
        if event_type == "earnings" and et != "earnings":
            continue
        if event_type == "dividend" and et not in ("ex_dividend", "dividend_pay"):
            continue
        if event_type == "milestone" and et != "milestone":
            continue
        payload = {}
        try:
            payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
        except Exception:
            pass
        tab = "diario" if et == "milestone" else "novedades"
        strat_q = f"&strategy={r['strategy_id']}" if r["strategy_id"] else ""
        url = f"/company/{r['ticker']}?tab={tab}{strat_q}"
        out.append({
            "id": r["id"],
            "cik": cik,
            "ticker": r["ticker"],
            "strategy_id": r["strategy_id"],
            "event_type": et,
            "event_date": r["event_date"],
            "time_hint": r["time_hint"],
            "status": r["status"],
            "source": r["source"],
            "title": r["title"],
            "detail": r["detail"],
            "payload": payload,
            "in_portfolio": in_pf,
            "in_watchlist": in_wl,
            "url": url,
        })
    return out
