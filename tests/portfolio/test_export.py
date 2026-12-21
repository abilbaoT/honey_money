"""Tests for Portfolio CSV export (Excel Spanish & Portfolio Performance formats)."""
from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi.testclient import TestClient

from src.db import connect
from src.portfolio.export import export_portfolio_csv
from src.screening.config.settings import settings
from src.ui.app import create_app


def _seed_portfolio(conn):
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000910521','DECK','Deckers Outdoor')")
    conn.execute(
        "INSERT INTO portfolio_position (id, cik, ticker, name, strategy_id, status, opened_at) "
        "VALUES (1,'0000910521','DECK','Deckers Outdoor','VALUE_INVESTING','open','2026-01-15')"
    )
    conn.execute(
        "INSERT INTO portfolio_trade (id, position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, notes, created_at) "
        "VALUES (1,1,'0000910521','DECK','BUY','2026-01-15',10.0,100.0,1.10,2.5,'Tramo 1','2026-01-15'),"
        "(2,1,'0000910521','DECK','SELL','2026-05-10',4.0,130.0,1.08,1.5,'=formula_note','2026-05-10')"
    )
    # Voided trade must NEVER appear in export
    conn.execute(
        "INSERT INTO portfolio_trade (id, position_id, cik, ticker, trade_type, trade_date, shares, price_usd, fx_eurusd, commission_usd, notes, created_at, voided_at) "
        "VALUES (3,1,'0000910521','DECK','BUY','2026-02-01',99.0,50.0,1.10,0.0,'Error','2026-02-01','2026-02-02')"
    )
    # Confirmed dividend appears; proposed dividend does not
    conn.execute(
        "INSERT INTO portfolio_dividend (id, position_id, cik, ticker, ex_date, pay_date, shares_at_ex, amount_per_share_usd, gross_usd, withholding_rate, withholding_usd, net_usd, fx_eurusd, status, source, created_at) "
        "VALUES (1,1,'0000910521','DECK','2026-03-01','2026-03-15',10.0,1.0,10.0,0.15,1.5,8.5,1.10,'confirmed','manual','2026-03-15'),"
        "(2,1,'0000910521','DECK','2026-06-01','2026-06-15',6.0,1.0,6.0,0.15,0.9,5.1,1.10,'proposed','yahoo','2026-06-01')"
    )
    conn.commit()


def test_export_excel_and_portfolio_performance_formats(tmp_path: Path):
    conn = connect(tmp_path / "p.db")
    _seed_portfolio(conn)

    # 1. Excel Spanish format
    fname_es, text_es = export_portfolio_csv(conn, fmt="excel", as_of="2026-12-16")
    assert fname_es == "honey_money_cartera_2026-12-16.csv"
    assert text_es.startswith("\ufeff")
    rows_es = list(csv.reader(io.StringIO(text_es.lstrip("\ufeff")), delimiter=";"))
    assert len(rows_es) == 4  # header + BUY + DIV + SELL (voided & proposed excluded)
    assert [r[1] for r in rows_es[1:]] == ["COMPRA", "DIVIDENDO", "VENTA"]
    assert rows_es[1][12] == "-1002,50"  # -(10*100 + 2.5)
    assert rows_es[2][10] == "15,0"      # withholding 15%
    assert rows_es[2][12] == "8,50"      # net div USD
    assert rows_es[3][15] == "'=formula_note"  # formula injection neutralized

    # 2. Portfolio Performance format
    fname_pp, text_pp = export_portfolio_csv(conn, fmt="pp", as_of="2026-12-16")
    assert fname_pp == "honey_money_portfolio_performance_2026-12-16.csv"
    rows_pp = list(csv.reader(io.StringIO(text_pp), delimiter=","))
    assert len(rows_pp) == 4
    assert rows_pp[0][:5] == ["Date", "Type", "Ticker Symbol", "Security Name", "Shares"]
    assert [r[1] for r in rows_pp[1:]] == ["Buy", "Dividend", "Sell"]
    assert rows_pp[1][6] == "USD" and rows_pp[1][11] == "EUR"
    # Portfolio Performance stores transaction currency per unit of gross currency.
    for row in rows_pp[1:]:
        gross_eur = float(row[10]) + (-1 if row[1] == "Buy" else 1) * (float(row[8]) + float(row[9]))
        assert abs(float(row[5]) * float(row[7]) - gross_eur) < 0.01
    assert rows_es[1][13] == "1,1000"
    conn.close()


def test_portfolio_export_route_returns_csv_attachment(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = connect(tmp_path / "federales.db")
    _seed_portfolio(conn)
    conn.close()

    client = TestClient(create_app())
    r1 = client.get("/portfolio/export.csv?format=excel")
    assert r1.status_code == 200
    assert "text/csv" in r1.headers["content-type"]
    assert "attachment; filename=" in r1.headers["content-disposition"]
    assert "COMPRA" in r1.text and "DIVIDENDO" in r1.text

    r2 = client.get("/portfolio/export.csv?format=pp")
    assert r2.status_code == 200
    assert "Buy" in r2.text and "Dividend" in r2.text
