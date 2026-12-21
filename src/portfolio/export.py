"""CSV export for Portfolio trades and confirmed dividends (Excel Spanish & Portfolio Performance formats)."""
from __future__ import annotations

import csv
from datetime import date
import io
import sqlite3
from typing import Any, Dict, List, Tuple

from src.labels import strategy_label


def _safe_text(val: Any) -> str:
    txt = str(val or "").replace("\r", " ").replace("\n", " ").strip()
    if txt and txt[0] in ("=", "+", "-", "@"):
        return "'" + txt
    return txt


def _fmt_es(val: Any, dec: int = 2) -> str:
    if val is None or val == "":
        return ""
    return f"{float(val):.{dec}f}".replace(".", ",")


def _fmt_en(val: Any, dec: int = 2) -> str:
    if val is None or val == "":
        return ""
    return f"{float(val):.{dec}f}"


def collect_portfolio_movements(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Returns chronological non-voided trades and confirmed dividends from SQLite."""
    rows: List[Dict[str, Any]] = []

    trades = conn.execute(
        "SELECT t.id, t.trade_date, t.trade_type, t.cik, t.ticker, t.shares, t.price_usd, "
        "t.fx_eurusd, t.commission_usd, t.notes, p.name AS company_name, p.strategy_id "
        "FROM portfolio_trade t JOIN portfolio_position p ON p.id = t.position_id "
        "WHERE t.voided_at IS NULL "
        "ORDER BY t.trade_date ASC, t.id ASC"
    ).fetchall()
    for t in trades:
        ttype = str(t["trade_type"] or "").upper()
        shares = float(t["shares"] or 0.0)
        price = float(t["price_usd"] or 0.0)
        fx = float(t["fx_eurusd"] or 1.0)
        comm = float(t["commission_usd"] or 0.0)
        gross_usd = shares * price
        if ttype == "BUY":
            net_usd = -(gross_usd + comm)
            kind_es, kind_pp = "COMPRA", "Buy"
        else:
            net_usd = gross_usd - comm
            kind_es, kind_pp = "VENTA", "Sell"
        net_eur = (net_usd / fx) if fx > 0 else 0.0
        rows.append({
            "date": str(t["trade_date"])[:10],
            "sort_ord": 0 if ttype == "BUY" else 1,
            "id": int(t["id"]),
            "kind_es": kind_es,
            "kind_pp": kind_pp,
            "ticker": str(t["ticker"] or "").upper(),
            "company": str(t["company_name"] or t["ticker"] or ""),
            "cik": str(t["cik"] or ""),
            "strategy": strategy_label(t["strategy_id"], conn=conn),
            "shares": shares,
            "price_usd": price,
            "gross_usd": gross_usd,
            "commission_usd": comm,
            "withholding_pct": None,
            "withholding_usd": 0.0,
            "net_usd": net_usd,
            "fx_eurusd": fx,
            "net_eur": net_eur,
            "notes": str(t["notes"] or ""),
        })

    divs = conn.execute(
        "SELECT d.id, d.ex_date, d.pay_date, d.cik, d.ticker, d.shares_at_ex, d.amount_per_share_usd, "
        "d.gross_usd, d.withholding_rate, d.withholding_usd, d.net_usd, d.fx_eurusd, "
        "p.name AS company_name, p.strategy_id "
        "FROM portfolio_dividend d JOIN portfolio_position p ON p.id = d.position_id "
        "WHERE d.status = 'confirmed' "
        "ORDER BY COALESCE(NULLIF(d.pay_date, ''), d.ex_date) ASC, d.id ASC"
    ).fetchall()
    for d in divs:
        dt = str(d["pay_date"] or d["ex_date"])[:10]
        fx = float(d["fx_eurusd"] or 1.0)
        net_usd = float(d["net_usd"] or 0.0)
        net_eur = (net_usd / fx) if fx > 0 else 0.0
        rows.append({
            "date": dt,
            "sort_ord": 2,
            "id": int(d["id"]),
            "kind_es": "DIVIDENDO",
            "kind_pp": "Dividend",
            "ticker": str(d["ticker"] or "").upper(),
            "company": str(d["company_name"] or d["ticker"] or ""),
            "cik": str(d["cik"] or ""),
            "strategy": strategy_label(d["strategy_id"], conn=conn),
            "shares": float(d["shares_at_ex"] or 0.0),
            "price_usd": float(d["amount_per_share_usd"] or 0.0),
            "gross_usd": float(d["gross_usd"] or 0.0),
            "commission_usd": 0.0,
            "withholding_pct": float(d["withholding_rate"] or 0.0) * 100.0,
            "withholding_usd": float(d["withholding_usd"] or 0.0),
            "net_usd": net_usd,
            "fx_eurusd": fx,
            "net_eur": net_eur,
            "notes": f"Ex-dividendo {d['ex_date']}",
        })

    rows.sort(key=lambda r: (r["date"], r["sort_ord"], r["id"]))
    return rows


def export_portfolio_csv(
    conn: sqlite3.Connection,
    fmt: str = "excel",
    as_of: str | None = None,
) -> Tuple[str, str]:
    """Builds CSV text for Portfolio movements.

    - `fmt="excel"`: UTF-8 with BOM, `;` separator, Spanish decimal comma (opens directly in Excel ES).
    - `fmt="pp"`: Standard UTF-8, `,` separator, `.` decimal, columns matching Portfolio Performance CSV import.
    """
    day = (as_of or date.today().isoformat())[:10]
    rows = collect_portfolio_movements(conn)
    clean_fmt = "pp" if str(fmt or "").lower() in ("pp", "portfolio_performance", "standard") else "excel"

    buf = io.StringIO()
    if clean_fmt == "excel":
        buf.write("\ufeff")
        w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
        w.writerow([
            "fecha", "tipo", "ticker", "empresa", "cik", "estrategia",
            "acciones", "precio_usd", "importe_bruto_usd", "comision_usd",
            "retencion_pct", "retencion_usd", "importe_neto_usd",
            "tipo_cambio_eurusd", "importe_neto_eur", "notas",
        ])
        for r in rows:
            w.writerow([
                r["date"],
                r["kind_es"],
                r["ticker"],
                _safe_text(r["company"]),
                r["cik"],
                _safe_text(r["strategy"]),
                _fmt_es(r["shares"], 4),
                _fmt_es(r["price_usd"], 4),
                _fmt_es(r["gross_usd"], 2),
                _fmt_es(r["commission_usd"], 2),
                _fmt_es(r["withholding_pct"], 1) if r["withholding_pct"] is not None else "",
                _fmt_es(r["withholding_usd"], 2) if r["kind_es"] == "DIVIDENDO" else "",
                _fmt_es(r["net_usd"], 2),
                _fmt_es(r["fx_eurusd"], 4),
                _fmt_es(r["net_eur"], 2),
                _safe_text(r["notes"]),
            ])
        return f"honey_money_cartera_{day}.csv", buf.getvalue()

    w = csv.writer(buf, delimiter=",", lineterminator="\r\n")
    w.writerow([
        "Date", "Type", "Ticker Symbol", "Security Name", "Shares",
        "Gross Amount", "Currency Gross Amount", "Exchange Rate",
        "Fees", "Taxes", "Value", "Transaction Currency", "Note",
    ])
    for r in rows:
        fx = r["fx_eurusd"] if r["fx_eurusd"] > 0 else 1.0
        fees_eur = r["commission_usd"] / fx
        taxes_eur = r["withholding_usd"] / fx
        val_eur = abs(r["net_eur"])
        w.writerow([
            r["date"],
            r["kind_pp"],
            r["ticker"],
            _safe_text(r["company"]),
            _fmt_en(r["shares"], 4),
            _fmt_en(r["gross_usd"], 2),
            "USD",
            # PP uses EUR per USD (transaction currency per gross currency).
            _fmt_en(1.0 / fx, 10),
            _fmt_en(fees_eur, 2),
            _fmt_en(taxes_eur, 2),
            _fmt_en(val_eur, 2),
            "EUR",
            _safe_text(f"{r['strategy']}" + (f" · {r['notes']}" if r["notes"] else "")),
        ])
    return f"honey_money_portfolio_performance_{day}.csv", buf.getvalue()
