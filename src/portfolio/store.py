"""SQLite persistence for Watchlist, Portfolio positions/trades, corporate splits, dividends and snapshots.

Design guarantees:
- US SEC-covered companies only (resolved by CIK).
- Watchlist unit is `(cik, strategy_id)`; Portfolio position unit is `cik` with ONE assigned `strategy_id`.
- Zero physical deletion: Watchlist items archive (`archived`), closed positions stay (`closed`),
  trades can only be logically voided (`voided_at`), dividends move `proposed -> confirmed | dismissed`.
- Splits are stored separately in `corporate_split`; original user trade entries stay intact and are
  split-adjusted deterministically on read.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import math
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd

from src.db import upsert
from src.portfolio.config import load
from src.portfolio.market import (
    fetch_eurusd,
    fetch_market_batch,
    fx_on_date,
    latest_close,
    resolve_us_company,
    quote_symbol,
    sector_label,
    split_factor_between,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_strategy_id(raw: Optional[str]) -> str:
    from src.labels import normalize_strategy_id as _norm

    return _norm(raw, allow_external=True)


# ---------------------------------------------------------------------------
# Watchlist (unit: cik, strategy_id)
# ---------------------------------------------------------------------------

def _validate_target_weight(target_weight: Optional[float]) -> Optional[float]:
    if target_weight is None:
        return None
    w = float(target_weight)
    nm = load().get("new_money") or {}
    lo = float(nm["min_target_position_weight"])
    hi = float(nm["max_target_position_weight"])
    if not (math.isfinite(w) and lo <= w <= hi):
        raise ValueError(
            f"El peso objetivo por empresa debe estar entre {lo*100:.0f} % y {hi*100:.0f} %."
        )
    return round(w, 4)


def _validate_target_price(target_price: Optional[float]) -> Optional[float]:
    if target_price is None:
        return None
    px = float(target_price)
    if not (math.isfinite(px) and px > 0):
        raise ValueError("El precio límite debe ser mayor que 0 (déjalo vacío para usar solo el techo DEEP).")
    return px


def set_company_target_weight(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    target_weight: Optional[float],
    strategy_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Sets (or resets to default if None) the user-chosen target portfolio weight for a company."""
    tw = _validate_target_weight(target_weight)
    comp = resolve_us_company(conn, ticker_or_cik)
    updated_pos = conn.execute(
        "UPDATE portfolio_position SET target_weight=? WHERE cik=? AND status='open'",
        (tw, comp["cik"]),
    ).rowcount
    if strategy_id:
        sid = normalize_strategy_id(strategy_id)
        updated_wl = conn.execute(
            "UPDATE watchlist_item SET target_weight=? WHERE cik=? AND strategy_id=? AND status='active'",
            (tw, comp["cik"], sid),
        ).rowcount
    else:
        updated_wl = conn.execute(
            "UPDATE watchlist_item SET target_weight=? WHERE cik=? AND status='active'",
            (tw, comp["cik"]),
        ).rowcount
    conn.commit()
    return {
        "cik": comp["cik"],
        "ticker": comp["ticker"],
        "target_weight": tw,
        "updated_positions": updated_pos,
        "updated_watchlist": updated_wl,
    }


def _sync_calendar_offline_safe(conn: sqlite3.Connection) -> None:
    """Refreshes local `calendar_event` rows for tracked companies without network I/O."""
    try:
        from src.monitoring.calendar import sync_calendar

        sync_calendar(conn, cutoff=date.today().isoformat(), online=False)
    except Exception:
        pass


def add_to_watchlist(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    strategy_id: Optional[str] = None,
    target_price: Optional[float] = None,
    notes: str = "",
    target_weight: Optional[float] = None,
) -> Dict[str, Any]:
    from src import state as st
    from src.deep.current import current_analysis
    from src.labels import strategy_label

    comp = resolve_us_company(conn, ticker_or_cik)
    st.ensure_company(conn, comp["cik"], comp["canonical"], comp["name"], comp["sic"], comp["industry_ff48"] or comp["industry_ff12"])
    tw = _validate_target_weight(target_weight)
    target_price = _validate_target_price(target_price)
    sid = normalize_strategy_id(strategy_id) if strategy_id else _default_strategy_for_cik(conn, comp["cik"])
    if sid in ("EXTERNAL", "UNASSIGNED", ""):
        raise ValueError("Para añadir a la Watchlist debes elegir una empresa con análisis DEEP completado.")
    already_open = conn.execute(
        "SELECT id FROM portfolio_position WHERE cik=? AND strategy_id=? AND status='open' LIMIT 1",
        (comp["cik"], sid),
    ).fetchone()
    if already_open is not None:
        raise ValueError(
            f"{comp['ticker']} ya está abierta en tu Cartera bajo {strategy_label(sid)}. "
            "No hace falta añadirla a la Watchlist con la misma estrategia."
        )
    if current_analysis(conn, comp["cik"], sid) is None:
        raise ValueError(
            f"{comp['ticker']} no tiene un análisis DEEP completado en esta estrategia. "
            "Completa primero DEEP para poder añadirla a la Watchlist."
        )

    existing = conn.execute(
        "SELECT * FROM watchlist_item WHERE cik=? AND strategy_id=?",
        (comp["cik"], sid),
    ).fetchone()
    now = _now()
    if existing:
        conn.execute(
            "UPDATE watchlist_item SET ticker=?, name=?, sic=?, industry_ff12=?, industry_ff48=?, "
            "status='active', target_price=?, target_weight=?, notes=?, archived_at=NULL, archive_reason='' WHERE id=?",
            (
                comp["ticker"], comp["name"], comp["sic"], comp["industry_ff12"], comp["industry_ff48"],
                target_price if target_price is not None else existing["target_price"],
                tw if tw is not None else existing["target_weight"],
                notes if notes else existing["notes"],
                existing["id"],
            ),
        )
        item_id = existing["id"]
    else:
        cur = conn.execute(
            "INSERT INTO watchlist_item (cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48, "
            "status, target_price, target_weight, notes, added_at) VALUES (?,?,?,?,?,?,?,'active',?,?,?,?)",
            (
                comp["cik"], comp["ticker"], comp["name"], sid, comp["sic"],
                comp["industry_ff12"], comp["industry_ff48"], target_price, tw, notes.strip(), now,
            ),
        )
        item_id = cur.lastrowid
    st.sync_pair_state(conn, comp["cik"], sid, commit=False)
    conn.commit()
    _sync_calendar_offline_safe(conn)
    return dict(conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone())


def update_watchlist_item(
    conn: sqlite3.Connection,
    item_id: int,
    target_price: Optional[float] = None,
    notes: Optional[str] = None,
    target_weight: Optional[float] = None,
) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise ValueError(f"Elemento de Watchlist {item_id} no encontrado.")
    tw = _validate_target_weight(target_weight) if target_weight is not None else row["target_weight"]
    target_price = _validate_target_price(target_price)
    conn.execute(
        "UPDATE watchlist_item SET target_price=?, target_weight=?, notes=? WHERE id=?",
        (target_price, tw, notes if notes is not None else row["notes"], item_id),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone())


def archive_watchlist_item(conn: sqlite3.Connection, item_id: int, reason: str = "") -> Dict[str, Any]:
    from src import state as st

    row = conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise ValueError(f"Elemento de Watchlist {item_id} no encontrado.")
    conn.execute(
        "UPDATE watchlist_item SET status='archived', archived_at=?, archive_reason=? WHERE id=?",
        (_now(), reason.strip(), item_id),
    )
    st.sync_pair_state(conn, row["cik"], row["strategy_id"], commit=False)
    conn.commit()
    _sync_calendar_offline_safe(conn)
    return dict(conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone())


def reactivate_watchlist_item(conn: sqlite3.Connection, item_id: int) -> Dict[str, Any]:
    from src import state as st
    from src.labels import strategy_label

    row = conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise ValueError(f"Elemento de Watchlist {item_id} no encontrado.")
    already_open = conn.execute(
        "SELECT id FROM portfolio_position WHERE cik=? AND strategy_id=? AND status='open' LIMIT 1",
        (row["cik"], row["strategy_id"]),
    ).fetchone()
    if already_open is not None:
        raise ValueError(
            f"{row['ticker']} ya está abierta en tu Cartera bajo {strategy_label(row['strategy_id'])}."
        )
    conn.execute(
        "UPDATE watchlist_item SET status='active', archived_at=NULL, archive_reason='' WHERE id=?",
        (item_id,),
    )
    st.sync_pair_state(conn, row["cik"], row["strategy_id"], commit=False)
    conn.commit()
    _sync_calendar_offline_safe(conn)
    return dict(conn.execute("SELECT * FROM watchlist_item WHERE id=?", (item_id,)).fetchone())


def list_watchlist(conn: sqlite3.Connection, status: Optional[str] = "active") -> List[Dict[str, Any]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM watchlist_item WHERE status=? ORDER BY ticker, strategy_id",
            (status,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM watchlist_item ORDER BY status, ticker, strategy_id").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Portfolio: autofill, positions, trades, splits, dividends
# ---------------------------------------------------------------------------

def _default_strategy_for_cik(conn: sqlite3.Connection, cik: str) -> str:
    """Open position strategy first, else latest finished DEEP analysis strategy, else UNASSIGNED."""
    pos = conn.execute(
        "SELECT strategy_id FROM portfolio_position WHERE cik=? AND status='open' ORDER BY id DESC LIMIT 1",
        (cik,),
    ).fetchone()
    if pos and pos["strategy_id"]:
        return pos["strategy_id"]
    from src.deep.current import current_analysis
    deep = current_analysis(conn, cik)
    if deep and deep["strategy_id"]:
        return deep["strategy_id"]
    wl = conn.execute(
        "SELECT strategy_id FROM watchlist_item WHERE cik=? AND status='active' ORDER BY id DESC LIMIT 1",
        (cik,),
    ).fetchone()
    if wl and wl["strategy_id"]:
        return wl["strategy_id"]
    return "EXTERNAL"


def lookup_autofill(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    trade_date: Optional[str] = None,
    online: bool = False,
) -> Dict[str, Any]:
    """Minimal-friction autofill for the trade form: US company check, strategy, EUR/USD and latest price."""
    tdate = (trade_date or date.today().isoformat())[:10]
    date.fromisoformat(tdate)
    comp = resolve_us_company(conn, ticker_or_cik)
    open_pos = conn.execute(
        "SELECT id, strategy_id FROM portfolio_position WHERE cik=? AND status='open' ORDER BY id DESC LIMIT 1",
        (comp["cik"],),
    ).fetchone()
    from src.deep.current import current_analyses
    deep_strategies = sorted({r["strategy_id"] for r in current_analyses(conn, only=[comp["cik"]]) if r["strategy_id"]})
    strategy_id = open_pos["strategy_id"] if open_pos else _default_strategy_for_cik(conn, comp["cik"])

    fx_df = fetch_eurusd(max(tdate, date.today().isoformat()), online=online)
    fx = fx_on_date(fx_df, tdate)
    symbol = quote_symbol(conn, comp["cik"], comp["ticker"], tdate)
    mkt = fetch_market_batch([symbol], tdate, online=online).get(symbol) if symbol else None
    px, px_date = latest_close(mkt, cutoff=tdate) if mkt is not None else (None, None)

    return {
        "cik": comp["cik"],
        "ticker": comp["ticker"],
        "name": comp["name"],
        "industry_ff12": comp["industry_ff12"],
        "industry_label": sector_label(comp["industry_ff12"]),
        "industry_ff48": comp["industry_ff48"],
        "strategy_id": strategy_id,
        "strategy_locked": bool(open_pos),
        "deep_strategies": deep_strategies,
        "has_deep": bool(deep_strategies),
        "trade_date": tdate,
        "fx_eurusd": round(fx, 4) if fx is not None else None,
        "price_usd": round(px, 2) if px is not None else None,
        "price_date": px_date,
        "commission_usd": 0.0,
    }


def check_trade_price(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    trade_date: str,
    price_usd: float,
    online: bool = False,
) -> Optional[Dict[str, Any]]:
    """A warning when the price typed for a trade departs from that day's close by more than the
    tolerance in config/portfolio.json `trades.price_tolerance_pct` (adjustable in Ajustes).
    None when it is within tolerance or there is no close to compare (no cached prices, or the newest
    close is more than a week older than the trade)."""
    from src.deep.fmt import pct, price

    tdate = str(trade_date)[:10]
    comp = resolve_us_company(conn, ticker_or_cik)
    symbol = quote_symbol(conn, comp["cik"], comp["ticker"], tdate)
    mkt = fetch_market_batch([symbol], tdate, online=online).get(symbol) if symbol else None
    close, close_date = latest_close(mkt, cutoff=tdate) if mkt is not None else (None, None)
    if close is None or (date.fromisoformat(tdate) - date.fromisoformat(close_date[:10])).days > 7:
        return None
    # Cached closes are adjusted for later splits: undo them to compare with the price paid that day.
    last_date = str(mkt["date"].iloc[-1])
    close *= split_factor_between(splits_for_cik(conn, comp["cik"]), close_date, last_date)
    tol = float(load()["trades"]["price_tolerance_pct"])
    dev = float(price_usd) / close - 1.0
    if abs(dev) <= tol:
        return None
    return {
        "ticker": comp["ticker"],
        "close": round(close, 2),
        "close_date": close_date,
        "deviation": dev,
        "tolerance": tol,
        "message": (
            f"El precio de {comp['ticker']} ({price(float(price_usd), 2)}) se aparta un {pct(abs(dev), 1)} "
            f"del cierre del {close_date} ({price(close, 2)}); el margen de aviso es ±{pct(tol, 0)}. "
            "Revisa que no falte o sobre un decimal."
        ),
    }


def splits_for_cik(conn: sqlite3.Connection, cik: str, symbol: Optional[str] = None) -> List[Tuple[str, float]]:
    """Same-class splits for one CIK: unified registry merged with SQLite corporate_split (manual rows win).
    When `symbol` is given, symbol-scoped registry events for other share classes are ignored."""
    syms = {str(cik): symbol} if symbol else None
    return splits_for_ciks(conn, [cik], symbols=syms).get(str(cik), [])


def splits_for_ciks(
    conn: sqlite3.Connection,
    ciks: Iterable[str],
    *,
    symbols: Optional[Dict[str, str]] = None,
) -> Dict[str, List[Tuple[str, float]]]:
    """Batch version of `splits_for_cik`: one SQLite query for all requested CIKs."""
    from src.financials import splits as splits_reg

    uniq = sorted({str(c) for c in ciks if c})
    if not uniq:
        return {}
    by_cik: Dict[str, Dict[str, float]] = {}
    for c in uniq:
        want = str((symbols or {}).get(c) or "").strip().upper()
        date_ratios: Dict[str, List[float]] = {}
        for ev in splits_reg.portfolio_events(c):
            ev_sym = str(ev.get("symbol") or ev.get("ticker") or "").strip().upper()
            if want and ev_sym and ev_sym != want:
                continue
            dt = str(ev["effective_date"])[:10]
            date_ratios.setdefault(dt, []).append(float(ev["ratio"]))
        bucket: Dict[str, float] = {}
        for dt, rats in date_ratios.items():
            # If multiple share classes had different splits on the same date and no symbol was specified,
            # abstain instead of silently overwriting one class's factor with another's.
            if not want and len(rats) > 1 and (max(rats) / min(rats)) > 1.0 + 1e-6:
                continue
            bucket[dt] = rats[-1]
        by_cik[c] = bucket
    marks = ",".join("?" for _ in uniq)
    rows = conn.execute(
        f"SELECT cik, split_date, ratio, source FROM corporate_split WHERE cik IN ({marks}) ORDER BY split_date ASC",
        tuple(uniq),
    ).fetchall()
    for r in rows:
        c = str(r["cik"])
        dt = str(r["split_date"])[:10]
        bucket = by_cik.setdefault(c, {})
        if r["source"] == "manual" or dt not in bucket:
            bucket[dt] = float(r["ratio"])
    return {c: sorted(m.items()) for c, m in by_cik.items()}


def position_shares_as_of(
    conn: sqlite3.Connection,
    position_id: int,
    as_of: str,
    strict_before: bool = False,
) -> float:
    """Split-adjusted share count of a position on `as_of` (or strictly before `as_of` for ex-dividend date)."""
    pos = conn.execute("SELECT cik, ticker FROM portfolio_position WHERE id=?", (position_id,)).fetchone()
    if not pos:
        return 0.0
    op = "<" if strict_before else "<="
    trades = conn.execute(
        f"SELECT trade_type, trade_date, shares FROM portfolio_trade "
        f"WHERE position_id=? AND voided_at IS NULL AND trade_date {op} ? ORDER BY trade_date ASC, id ASC",
        (position_id, as_of),
    ).fetchall()
    splits = splits_for_cik(conn, pos["cik"], pos["ticker"])
    total = 0.0
    for tr in trades:
        fac = split_factor_between(splits, tr["trade_date"], as_of)
        qty = float(tr["shares"]) * fac
        total += qty if tr["trade_type"] == "BUY" else -qty
    return max(0.0, total) if abs(total) < 1e-6 else total


def _first_shortfall(
    conn: sqlite3.Connection,
    position_id: int,
    cik: str,
    *,
    extra: Optional[Dict[str, Any]] = None,
    exclude_trade_id: Optional[int] = None,
) -> Optional[Tuple[str, float]]:
    """First day whose closing share count would be negative, with that count on the day's share basis.
    `extra` adds a trade not yet stored and `exclude_trade_id` leaves one out, so a retroactive sale or a
    void can be checked against every later movement before anything is written."""
    rows = [
        dict(r) for r in conn.execute(
            "SELECT id, trade_type, trade_date, shares FROM portfolio_trade WHERE position_id=? AND voided_at IS NULL",
            (position_id,),
        ).fetchall()
        if r["id"] != exclude_trade_id
    ]
    if extra is not None:
        rows.append(extra)
    splits = splits_for_cik(conn, cik)
    by_day: Dict[str, float] = {}
    for r in rows:
        qty = float(r["shares"]) * split_factor_between(splits, r["trade_date"], "9999-12-31")
        by_day[r["trade_date"]] = by_day.get(r["trade_date"], 0.0) + (qty if r["trade_type"] == "BUY" else -qty)
    held = 0.0
    for day in sorted(by_day):
        held += by_day[day]
        if held < -1e-6:
            return day, held / split_factor_between(splits, day, "9999-12-31")
    return None


def _reconcile_position_dates(conn: sqlite3.Connection, position_id: int, close_reason: Optional[str] = None) -> None:
    """Status, opening and closing dates of a position from its active trades: open while shares remain,
    otherwise closed on its last active trade (a position left without trades keeps its opening date)."""
    pos = conn.execute("SELECT opened_at FROM portfolio_position WHERE id=?", (position_id,)).fetchone()
    first, last, count = conn.execute(
        "SELECT MIN(trade_date), MAX(trade_date), COUNT(*) FROM portfolio_trade WHERE position_id=? AND voided_at IS NULL",
        (position_id,),
    ).fetchone()
    opened = first or pos["opened_at"]
    if count and position_shares_as_of(conn, position_id, "9999-12-31") > 1e-6:
        conn.execute(
            "UPDATE portfolio_position SET status='open', opened_at=?, closed_at=NULL, close_reason='' WHERE id=?",
            (opened, position_id),
        )
        return
    reason_sql = ", close_reason=?" if close_reason is not None else ""
    params: Tuple[Any, ...] = (opened, last or opened) + ((close_reason,) if close_reason is not None else ()) + (position_id,)
    conn.execute(
        f"UPDATE portfolio_position SET status='closed', opened_at=?, closed_at=?{reason_sql} WHERE id=?",
        params,
    )


def _declared_cash_eur(conn: sqlite3.Connection) -> float:
    import json
    from src import user_settings

    row = conn.execute("SELECT value FROM user_setting WHERE key='cash_eur'").fetchone()
    return float(json.loads(row["value"])) if row and row["value"] else float(user_settings.value("cash_eur") or 0.0)


def _move_declared_cash(conn: sqlite3.Connection, delta_eur: float) -> Optional[float]:
    """Adds `delta_eur` to the declared cash (never below zero) and saves it, committing with the caller's
    changes. None when there is nothing to move."""
    if abs(delta_eur) < 0.005:
        return None
    from src import user_settings

    new_cash = round(max(0.0, _declared_cash_eur(conn) + delta_eur), 2)
    user_settings.save(conn, {"cash_eur": new_cash})
    return new_cash


def _fx_recorded_for(conn: sqlite3.Connection, cik: str, on_or_before: str) -> Optional[float]:
    """EUR/USD the user recorded with their latest trade of the company on or before a date."""
    row = conn.execute(
        "SELECT fx_eurusd FROM portfolio_trade WHERE cik=? AND voided_at IS NULL AND trade_date<=? "
        "AND fx_eurusd > 0 ORDER BY trade_date DESC, id DESC LIMIT 1",
        (cik, on_or_before),
    ).fetchone()
    return float(row["fx_eurusd"]) if row else None


def _check_fx(fx: Any) -> float:
    val = float(fx)
    if not (math.isfinite(val) and 0.2 < val < 5.0):
        raise ValueError("El tipo de cambio EUR/USD debe ser un número razonable (ej. 1,08).")
    return val


def record_trade(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    trade_type: str,
    trade_date: str,
    shares: float,
    price_usd: float,
    strategy_id: Optional[str] = None,
    fx_eurusd: Optional[float] = None,
    commission_usd: Optional[float] = None,
    notes: str = "",
    close_reason: str = "",
    exit_reason: str = "",
    target_weight: Optional[float] = None,
    require_exit_reason: bool = False,
    online: bool = False,
    cash_source: str = "new_money",
    submission_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Records a BUY or SELL trade for a US stock (creating/closing its single-strategy position cleanly).
    On BUY, automatically freezes a snapshot of the active DEEP thesis into `journal_trade_snapshot`.
    On SELL, records the structured `exit_reason` tag (required when `require_exit_reason=True`)."""
    from src import state as st
    from src.portfolio import journal as pf_journal

    ttype = str(trade_type or "").strip().upper()
    if ttype not in ("BUY", "SELL"):
        raise ValueError("El tipo de operación debe ser BUY (Compra) o SELL (Venta).")
    tdate = str(trade_date or date.today().isoformat()).strip()[:10]
    date.fromisoformat(tdate)
    if tdate > date.today().isoformat():
        raise ValueError(f"La fecha de la operación ({tdate}) es posterior a hoy. Registra solo operaciones ya ejecutadas.")
    qty = float(shares)
    px = float(price_usd)
    trades_cfg = load().get("trades") or {}
    default_comm_eur = trades_cfg.get("default_commission_eur")
    default_comm_usd_fallback = float(trades_cfg.get("default_commission_usd", 0.0))
    if not (math.isfinite(qty) and qty > 0):
        raise ValueError("El número de acciones debe ser mayor que 0.")
    if not (math.isfinite(px) and px > 0):
        raise ValueError("El precio en USD debe ser mayor que 0.")
    if commission_usd is not None and not (math.isfinite(float(commission_usd)) and float(commission_usd) >= 0):
        raise ValueError("La comisión no puede ser negativa.")

    tw = _validate_target_weight(target_weight)
    clean_exit = ""
    if ttype == "SELL":
        raw_exit = (exit_reason or close_reason or "").strip()
        if require_exit_reason:
            clean_exit = pf_journal.validate_exit_reason(raw_exit)
        elif raw_exit:
            clean_exit = raw_exit

    comp = resolve_us_company(conn, ticker_or_cik)
    resolved_sid = normalize_strategy_id(strategy_id) if strategy_id else _default_strategy_for_cik(conn, comp["cik"])
    st.ensure_company(
        conn, comp["cik"], comp["canonical"], comp["name"], comp["sic"],
        comp["industry_ff48"] or comp["industry_ff12"],
        is_external=(resolved_sid == "EXTERNAL"),
    )

    if fx_eurusd is None or fx_eurusd <= 0:
        fx_df = fetch_eurusd(max(tdate, date.today().isoformat()), online=online)
        fx = fx_on_date(fx_df, tdate)
        if fx is None:
            raise ValueError(
                f"No hay tipo de cambio EUR/USD disponible para {tdate}. Introdúcelo manualmente o pulsa Actualizar."
            )
    else:
        fx = _check_fx(fx_eurusd)

    from src import user_settings

    legacy_usd = user_settings.legacy_commission_usd()
    if commission_usd is not None:
        comm = float(commission_usd)                   # typed for this trade (an explicit 0 wins)
    elif legacy_usd is not None:
        comm = legacy_usd                              # unconfirmed default of an earlier version: still USD
    elif default_comm_eur is not None:
        comm = round(float(default_comm_eur) * fx, 4)  # EUR default converted once, at the trade's rate
    else:
        comm = default_comm_usd_fallback
    if not (math.isfinite(comm) and comm >= 0):
        raise ValueError("La comisión no puede ser negativa.")

    open_pos = conn.execute(
        "SELECT * FROM portfolio_position WHERE cik=? AND status='open' ORDER BY id DESC LIMIT 1",
        (comp["cik"],),
    ).fetchone()

    if open_pos is not None and comp["ticker"] != open_pos["ticker"]:
        if quote_symbol(conn, comp["cik"], open_pos["ticker"], tdate) != comp["ticker"]:
            raise ValueError("La clase de acciones no coincide con la posición abierta.")
    now = _now()
    if ttype == "BUY":
        if open_pos is not None:
            pos_id = int(open_pos["id"])
            if tdate < open_pos["opened_at"]:
                conn.execute("UPDATE portfolio_position SET opened_at=? WHERE id=?", (tdate, pos_id))
            if tw is not None:
                conn.execute("UPDATE portfolio_position SET target_weight=? WHERE id=?", (tw, pos_id))
        else:
            sid = normalize_strategy_id(strategy_id) if strategy_id else _default_strategy_for_cik(conn, comp["cik"])
            # Inherit user's target_weight from Watchlist if not passed explicitly
            if tw is None:
                wl_tw = conn.execute(
                    "SELECT target_weight FROM watchlist_item WHERE cik=? AND strategy_id=? AND target_weight IS NOT NULL LIMIT 1",
                    (comp["cik"], sid),
                ).fetchone()
                if wl_tw:
                    tw = wl_tw["target_weight"]
            cur = conn.execute(
                "INSERT INTO portfolio_position (cik, ticker, name, strategy_id, sic, industry_ff12, industry_ff48, "
                "status, opened_at, notes, target_weight) VALUES (?,?,?,?,?,?,?,'open',?,?,?)",
                (
                    comp["cik"], comp["ticker"], comp["name"], sid, comp["sic"],
                    comp["industry_ff12"], comp["industry_ff48"], tdate, notes.strip(), tw,
                ),
            )
            pos_id = int(cur.lastrowid)
    else:
        if open_pos is None:
            raise ValueError(f"No tienes una posición abierta en {comp['ticker']} para registrar una venta.")
        pos_id = int(open_pos["id"])
        held = position_shares_as_of(conn, pos_id, tdate)
        if qty > held + 1e-6:
            raise ValueError(
                f"Intentas vender {qty:g} acciones de {comp['ticker']}, pero a fecha {tdate} solo constan {held:g}."
            )
        short = _first_shortfall(conn, pos_id, comp["cik"], extra={"trade_type": "SELL", "trade_date": tdate, "shares": qty})
        if short is not None:
            raise ValueError(
                f"Con esta venta del {tdate}, las ventas posteriores de {comp['ticker']} superarían las acciones "
                f"disponibles (quedarían {short[1]:g} el {short[0]}). Revisa la fecha o la cantidad."
            )

    # Declared cash moves with the trade; it is saved last, together with the trade (atomic).
    cash_delta_eur = 0.0
    new_cash_eur: Optional[float] = None
    cash_shortfall_eur = 0.0
    if str(cash_source or "").strip().lower() == "liquidity":
        cur_cash = _declared_cash_eur(conn)
        gross_usd = qty * px
        if ttype == "BUY":
            delta_eur = (gross_usd + comm) / fx
            cash_shortfall_eur = round(max(0.0, delta_eur - cur_cash), 2)
            new_cash_eur = round(max(0.0, cur_cash - delta_eur), 2)
        else:
            delta_eur = max(0.0, gross_usd - comm) / fx
            new_cash_eur = round(cur_cash + delta_eur, 2)
        cash_delta_eur = round(new_cash_eur - cur_cash, 2)

    later = conn.execute(
        "SELECT COUNT(*), MAX(trade_date) FROM portfolio_trade WHERE position_id=? AND voided_at IS NULL "
        "AND trade_date > ?", (pos_id, tdate),
    ).fetchone()
    cur = conn.execute(
        "INSERT INTO portfolio_trade (position_id, cik, ticker, trade_type, trade_date, shares, price_usd, "
        "fx_eurusd, commission_usd, notes, exit_reason, cash_delta_eur, created_at, submission_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pos_id, comp["cik"], comp["ticker"], ttype, tdate, qty, px, fx, comm, notes.strip(), clean_exit,
         cash_delta_eur, now, submission_id),
    )
    trade_id = int(cur.lastrowid)

    # Check whether the position is now completely closed
    rem = position_shares_as_of(conn, pos_id, "9999-12-31")
    if rem <= 1e-6:
        _reconcile_position_dates(conn, pos_id, close_reason=clean_exit or close_reason.strip())

    trade_dict = dict(conn.execute("SELECT * FROM portfolio_trade WHERE id=?", (trade_id,)).fetchone())
    pos_dict = dict(conn.execute("SELECT * FROM portfolio_position WHERE id=?", (pos_id,)).fetchone())

    snapshot = None
    if ttype == "BUY":
        snapshot = pf_journal.freeze_buy_snapshot(conn, trade_dict, pos_dict)

    if pos_dict["strategy_id"] != "EXTERNAL":
        st.sync_pair_state(conn, comp["cik"], pos_dict["strategy_id"], commit=False)
    if new_cash_eur is not None:
        from src import user_settings

        user_settings.save(conn, {"cash_eur": new_cash_eur})       # commits the trade with it
    conn.commit()
    return {
        "trade": trade_dict,
        "position": pos_dict,
        "snapshot": snapshot,
        "proceeds_eur": round(max(0.0, qty * px - comm) / fx, 2) if ttype == "SELL" else None,
        "retroactive": {"later_trades": int(later[0]), "latest": later[1]} if later[0] else None,
        "cash_delta_eur": cash_delta_eur,
        "new_cash_eur": new_cash_eur,
        "cash_shortfall_eur": cash_shortfall_eur,
    }


def void_trade(conn: sqlite3.Connection, trade_id: int) -> Dict[str, Any]:
    """Logically voids a trade (no physical delete), reconciles position status and restores liquidity if applied.
    Refused, with nothing written, when a later sale would then exceed the shares held or when it would reopen
    a closed position while another one of the same company is open."""
    from src import state as st, user_settings

    row = conn.execute("SELECT * FROM portfolio_trade WHERE id=?", (trade_id,)).fetchone()
    if not row:
        raise ValueError(f"Operación {trade_id} no encontrada.")
    if row["voided_at"]:
        raise ValueError(f"La operación {trade_id} ya estaba anulada.")
    pos_id = int(row["position_id"])
    pos = conn.execute("SELECT * FROM portfolio_position WHERE id=?", (pos_id,)).fetchone()

    short = _first_shortfall(conn, pos_id, row["cik"], exclude_trade_id=trade_id)
    if short is not None:
        raise ValueError(
            f"Sin esta compra, las ventas de {row['ticker']} superarían las acciones disponibles "
            f"(quedarían {short[1]:g} el {short[0]}). Anula antes la venta posterior."
        )
    if pos["status"] == "closed" and row["trade_type"] == "SELL":
        other = conn.execute(
            "SELECT opened_at FROM portfolio_position WHERE cik=? AND status='open' AND id<>?",
            (row["cik"], pos_id),
        ).fetchone()
        if other is not None:
            raise ValueError(
                f"Anular esta venta reabriría la posición cerrada de {row['ticker']}, pero ya tienes otra abierta "
                f"desde el {other['opened_at']}. Solo puede haber una posición abierta por empresa: "
                "anula antes las operaciones de la posición actual."
            )

    conn.execute("UPDATE portfolio_trade SET voided_at=? WHERE id=?", (_now(), trade_id))
    _reconcile_position_dates(conn, pos_id)

    cash_delta = float(row["cash_delta_eur"] or 0.0) if "cash_delta_eur" in row.keys() else 0.0
    new_cash_eur: Optional[float] = None
    if abs(cash_delta) > 1e-6:
        new_cash_eur = round(max(0.0, _declared_cash_eur(conn) - cash_delta), 2)

    pos_out = dict(conn.execute("SELECT * FROM portfolio_position WHERE id=?", (pos_id,)).fetchone())
    pos_out["cash_restored_eur"] = round(-cash_delta, 2) if abs(cash_delta) > 1e-6 else 0.0
    pos_out["new_cash_eur"] = new_cash_eur
    if pos_out["strategy_id"] != "EXTERNAL":
        st.sync_pair_state(conn, pos_out["cik"], pos_out["strategy_id"], commit=False)
    if new_cash_eur is not None:
        user_settings.save(conn, {"cash_eur": new_cash_eur})       # commits the void with it
    conn.commit()
    return pos_out


def assign_position_strategy(conn: sqlite3.Connection, position_id: int, strategy_id: str) -> Dict[str, Any]:
    """Assigns a strategy to an EXTERNAL position (never silently overwrites an assigned thesis)."""
    from src import state as st

    pos = conn.execute("SELECT * FROM portfolio_position WHERE id=?", (position_id,)).fetchone()
    if not pos:
        raise ValueError(f"Posición {position_id} no encontrada.")
    sid = normalize_strategy_id(strategy_id)
    if sid in ("EXTERNAL", "UNASSIGNED", ""):
        raise ValueError("Debes elegir una estrategia válida.")
    if pos["strategy_id"] not in ("", "UNASSIGNED", "EXTERNAL") and pos["strategy_id"] != sid:
        raise ValueError(
            f"La posición de {pos['ticker']} ya tiene asignada la estrategia {pos['strategy_id']}. "
            "No se cambia la tesis de una posición en curso."
        )
    conn.execute("UPDATE portfolio_position SET strategy_id=? WHERE id=?", (sid, position_id))
    st.sync_pair_state(conn, pos["cik"], sid, commit=False)
    conn.commit()
    return dict(conn.execute("SELECT * FROM portfolio_position WHERE id=?", (position_id,)).fetchone())


def record_split(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    split_date: str,
    ratio: float,
    source: str = "manual",
) -> Dict[str, Any]:
    sdate = str(split_date).strip()[:10]
    date.fromisoformat(sdate)
    r = float(ratio)
    if not (math.isfinite(r) and r > 0 and r != 1.0):
        raise ValueError("La relación de split debe ser un número positivo distinto de 1 (ej. 4 para 4:1).")
    comp = resolve_us_company(conn, ticker_or_cik)
    conn.execute(
        "INSERT INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(cik, split_date) DO UPDATE SET ratio=excluded.ratio, source=excluded.source "
        "WHERE ratio<>excluded.ratio OR source<>excluded.source",
        (comp["cik"], comp["ticker"], sdate, r, source, _now()),
    )
    conn.commit()
    return dict(
        conn.execute(
            "SELECT * FROM corporate_split WHERE cik=? AND split_date=?",
            (comp["cik"], sdate),
        ).fetchone()
    )


def sync_splits_and_propose_dividends(
    conn: sqlite3.Connection,
    market_data: Dict[str, pd.DataFrame],
    fx_df: pd.DataFrame,
    cutoff: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """Ingests Yahoo splits and creates 1-click dividend proposals for eligible ex-dates."""
    c = cfg or load()
    default_wh = float(c["dividends"]["default_withholding_rate"])
    positions = conn.execute("SELECT * FROM portfolio_position ORDER BY id").fetchall()
    splits_added = 0
    divs_proposed = 0
    now = _now()

    for pos in positions:
        df = market_data.get(pos["ticker"].upper())
        if df is None or df.empty:
            continue
        sub = df[df["date"] <= cutoff]
        if sub.empty:
            continue

        # 1. Sync same-class splits from the unified registry (excludes spin-offs and other-class dividends);
        #    falls back to exact Yahoo ratios only when the CIK is not yet in the registry.
        from src.financials import splits as splits_reg

        end_bound = pos["closed_at"] if pos["status"] == "closed" and pos["closed_at"] else cutoff
        if splits_reg.entry_for(pos["cik"]) is not None:
            for ev in splits_reg.portfolio_events(pos["cik"], after=pos["opened_at"], up_to=end_bound):
                cur = conn.execute(
                    "INSERT OR IGNORE INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (pos["cik"], pos["ticker"], str(ev["effective_date"])[:10], float(ev["ratio"]),
                     str(ev.get("source") or "registry"), now),
                )
                splits_added += cur.rowcount
        else:
            split_rows = sub[(sub["splits"] > 0) & (sub["splits"] != 1.0) & (sub["date"] > pos["opened_at"]) & (sub["date"] <= end_bound)]
            for _, srow in split_rows.iterrows():
                kind, clean_r = splits_reg.classify_ratio(float(srow["splits"]))
                if kind == "non_exact":
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO corporate_split (cik, ticker, split_date, ratio, source, created_at) "
                    "VALUES (?,?,?,?, 'yahoo', ?)",
                    (pos["cik"], pos["ticker"], str(srow["date"]), float(clean_r), now),
                )
                splits_added += cur.rowcount

        # 2. Propose dividends for ex-dates while position held shares strictly before ex-date
        div_rows = sub[(sub["dividends"] > 0) & (sub["date"] > pos["opened_at"]) & (sub["date"] <= end_bound)]
        for _, drow in div_rows.iterrows():
            ex_dt = str(drow["date"])
            amt_ps = float(drow["dividends"])
            if conn.execute(
                "SELECT 1 FROM portfolio_dividend WHERE position_id=? AND ex_date=? AND source<>'yahoo'",
                (int(pos["id"]), ex_dt),
            ).fetchone():
                continue                                   # already recorded by hand: never count it twice
            shares_ex = position_shares_as_of(conn, int(pos["id"]), ex_dt, strict_before=True)
            if shares_ex <= 1e-6:
                continue
            # Yahoo dividends are already split-adjusted to today; convert to shares-at-ex basis if splits happened after ex_dt
            post_split = split_factor_between(splits_for_cik(conn, pos["cik"]), ex_dt, cutoff)
            # shares_ex is already adjusted to ex_dt; total cash = shares_ex * (amt_ps * post_split)
            eff_amt_ps = amt_ps * post_split
            gross = round(shares_ex * eff_amt_ps, 4)
            wh = round(gross * default_wh, 4)
            net = round(gross - wh, 4)
            fx = fx_on_date(fx_df, ex_dt) or _fx_recorded_for(conn, pos["cik"], ex_dt)
            if fx is None:
                continue                                   # proposed once an EUR/USD rate is available, never at parity
            cur = conn.execute(
                "INSERT OR IGNORE INTO portfolio_dividend "
                "(position_id, cik, ticker, ex_date, pay_date, shares_at_ex, amount_per_share_usd, "
                "gross_usd, withholding_rate, withholding_usd, net_usd, fx_eurusd, status, source, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'proposed','yahoo',?)",
                (
                    int(pos["id"]), pos["cik"], pos["ticker"], ex_dt, None, round(shares_ex, 6),
                    round(eff_amt_ps, 6), gross, default_wh, wh, net, fx, now,
                ),
            )
            divs_proposed += cur.rowcount

    conn.commit()
    return {"splits_added": splits_added, "dividends_proposed": divs_proposed}


def decide_dividend(
    conn: sqlite3.Connection,
    div_id: int,
    action: str,
    withholding_rate: Optional[float] = None,
    amount_per_share_usd: Optional[float] = None,
    fx_eurusd: Optional[float] = None,
    add_to_cash: bool = False,
) -> Dict[str, Any]:
    """Confirms (with optional edited withholding/amount/FX) or dismisses a proposed dividend.

    The declared cash moves only when the user ticks `add_to_cash`, by the net amount in EUR at the
    dividend's rate. The movement is recorded with the dividend (`cash_delta_eur`): confirming again or
    correcting replaces it, dismissing reverses it, so each dividend affects the cash once."""
    row = conn.execute("SELECT * FROM portfolio_dividend WHERE id=?", (div_id,)).fetchone()
    if not row:
        raise ValueError(f"Dividendo {div_id} no encontrado.")
    act = str(action).strip().lower()
    if act not in ("confirm", "confirmed", "dismiss", "dismissed"):
        raise ValueError("Acción inválida (usa confirm o dismiss).")
    new_status = "confirmed" if act.startswith("confirm") else "dismissed"
    amt = float(amount_per_share_usd) if amount_per_share_usd is not None else float(row["amount_per_share_usd"])
    wh_rate = float(withholding_rate) if withholding_rate is not None else float(row["withholding_rate"])
    fx = _check_fx(fx_eurusd if fx_eurusd is not None else row["fx_eurusd"])
    if not (math.isfinite(amt) and amt > 0):
        raise ValueError("El dividendo por acción debe ser mayor que 0.")
    if not (0.0 <= wh_rate <= 0.60):
        raise ValueError("La retención debe estar entre 0 % y 60 %.")
    if new_status == "confirmed" and conn.execute(
        "SELECT 1 FROM portfolio_dividend WHERE position_id=? AND ex_date=? AND status='confirmed' AND id<>?",
        (row["position_id"], row["ex_date"], div_id),
    ).fetchone():
        raise ValueError(
            f"Ya hay un dividendo confirmado de {row['ticker']} con fecha ex-dividendo {row['ex_date']}. "
            "Descarta esta propuesta para no contarlo dos veces."
        )
    gross = round(float(row["shares_at_ex"]) * amt, 4)
    wh = round(gross * wh_rate, 4)
    net = round(gross - wh, 4)
    old_cash = float(row["cash_delta_eur"] or 0.0)
    new_cash_delta = round(net / fx, 2) if (new_status == "confirmed" and add_to_cash) else 0.0
    conn.execute(
        "UPDATE portfolio_dividend SET amount_per_share_usd=?, gross_usd=?, withholding_rate=?, "
        "withholding_usd=?, net_usd=?, fx_eurusd=?, status=?, decided_at=?, cash_delta_eur=? WHERE id=?",
        (amt, gross, wh_rate, wh, net, fx, new_status, _now(), new_cash_delta, div_id),
    )
    new_cash = _move_declared_cash(conn, new_cash_delta - old_cash)
    conn.commit()
    out = dict(conn.execute("SELECT * FROM portfolio_dividend WHERE id=?", (div_id,)).fetchone())
    out["new_cash_eur"] = new_cash
    return out


def record_manual_dividend(
    conn: sqlite3.Connection,
    ticker_or_cik: str,
    ex_date: str,
    amount_per_share_usd: float,
    shares_at_ex: Optional[float] = None,
    withholding_rate: Optional[float] = None,
    fx_eurusd: Optional[float] = None,
    pay_date: Optional[str] = None,
    online: bool = False,
    add_to_cash: bool = False,
) -> Dict[str, Any]:
    """Records a dividend by hand; it replaces any automatic one of the same ex-date. Cash as in
    `decide_dividend`: only with `add_to_cash`, and a replaced dividend gives back what it had added."""
    ex_dt = str(ex_date).strip()[:10]
    date.fromisoformat(ex_dt)
    amt = float(amount_per_share_usd)
    if not (math.isfinite(amt) and amt > 0):
        raise ValueError("El dividendo por acción debe ser mayor que 0.")
    comp = resolve_us_company(conn, ticker_or_cik)
    pos = conn.execute(
        "SELECT * FROM portfolio_position WHERE cik=? AND opened_at<=? AND (closed_at IS NULL OR closed_at>=?) "
        "ORDER BY (opened_at<?) DESC, opened_at DESC, id DESC LIMIT 1",
        (comp["cik"], ex_dt, ex_dt, ex_dt),
    ).fetchone()
    if pos is None:
        raise ValueError(f"No hay posición registrada en {comp['ticker']} para asociar el dividendo.")
    qty = float(shares_at_ex) if shares_at_ex is not None else position_shares_as_of(conn, int(pos["id"]), ex_dt, strict_before=True)
    if qty <= 0:
        qty = position_shares_as_of(conn, int(pos["id"]), ex_dt, strict_before=False)
    if qty <= 0:
        raise ValueError(f"No constan acciones de {comp['ticker']} en {ex_dt}; indícalas manualmente si corresponde.")

    wh_rate = float(load()["dividends"]["default_withholding_rate"]) if withholding_rate is None else float(withholding_rate)
    if not (0.0 <= wh_rate <= 0.60):
        raise ValueError("La retención debe estar entre 0 % y 60 %.")

    if fx_eurusd is None or fx_eurusd <= 0:
        fx_df = fetch_eurusd(max(ex_dt, date.today().isoformat()), online=online)
        fx = fx_on_date(fx_df, ex_dt) or _fx_recorded_for(conn, comp["cik"], ex_dt)
        if fx is None:
            raise ValueError(
                f"No hay tipo de cambio EUR/USD disponible para {ex_dt}. Introdúcelo manualmente o pulsa Actualizar."
            )
    else:
        fx = _check_fx(fx_eurusd)

    existing = conn.execute(
        "SELECT * FROM portfolio_dividend WHERE position_id=? AND ex_date=? AND source='manual'",
        (pos["id"], ex_dt),
    ).fetchone()
    if (existing and existing["status"] == "confirmed" and existing["pay_date"] == (pay_date or ex_dt)
            and existing["shares_at_ex"] == round(qty, 6) and existing["amount_per_share_usd"] == round(amt, 6)
            and existing["withholding_rate"] == wh_rate and existing["fx_eurusd"] == fx
            and bool(existing["cash_delta_eur"]) == add_to_cash):
        return {**dict(existing), "new_cash_eur": None}

    # The hand-recorded dividend replaces the automatic one of the same ex-date (proposed or already
    # confirmed: this is how a confirmed amount is corrected), which stays as dismissed: never counted twice.
    pid = int(pos["id"])
    replaced_cash = conn.execute(
        "SELECT COALESCE(SUM(cash_delta_eur), 0) FROM portfolio_dividend WHERE position_id=? AND ex_date=?",
        (pid, ex_dt),
    ).fetchone()[0]
    conn.execute(
        "UPDATE portfolio_dividend SET status='dismissed', decided_at=?, cash_delta_eur=0 "
        "WHERE position_id=? AND ex_date=? AND source<>'manual' AND status<>'dismissed'",
        (_now(), pid, ex_dt),
    )

    gross = round(qty * amt, 4)
    wh = round(gross * wh_rate, 4)
    net = round(gross - wh, 4)
    now = _now()
    upsert(
        conn,
        "portfolio_dividend",
        {
            "position_id": int(pos["id"]),
            "cik": comp["cik"],
            "ticker": comp["ticker"],
            "ex_date": ex_dt,
            "pay_date": pay_date or ex_dt,
            "shares_at_ex": round(qty, 6),
            "amount_per_share_usd": round(amt, 6),
            "gross_usd": gross,
            "withholding_rate": wh_rate,
            "withholding_usd": wh,
            "net_usd": net,
            "fx_eurusd": fx,
            "status": "confirmed",
            "source": "manual",
            "created_at": existing["created_at"] if existing else now,
            "decided_at": now,
            "cash_delta_eur": round(net / fx, 2) if add_to_cash else 0.0,
        },
        ["position_id", "ex_date", "source"],
    )
    new_cash = _move_declared_cash(conn, (round(net / fx, 2) if add_to_cash else 0.0) - float(replaced_cash or 0.0))
    conn.commit()
    out = dict(
        conn.execute(
            "SELECT * FROM portfolio_dividend WHERE position_id=? AND ex_date=? AND source='manual'",
            (int(pos["id"]), ex_dt),
        ).fetchone()
    )
    out["new_cash_eur"] = new_cash
    return out
