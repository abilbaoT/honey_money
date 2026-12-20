"""Behavior tests for the local FastAPI + Tabler + HTMX web UI (Phases 2 & 3)."""
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from src.db import connect
from src.screening.config.settings import settings
from src.ui.app import create_app
from src.ui.registry import BLOCK_ORDER, MODULES, get_module, nav_blocks


def _client() -> TestClient:
    return TestClient(create_app())


def test_registry_blocks_and_planned_modules():
    blocks = nav_blocks()
    assert [b["name"] for b in blocks] == list(BLOCK_ORDER)
    assert len(MODULES) == 11
    assert any(m.slug == "lab" and m.block == "Análisis" for m in MODULES)
    ready = [m for m in MODULES if m.status == "ready"]
    planned = [m for m in MODULES if m.status == "planned"]
    assert {m.slug for m in ready} == {
        "dashboard", "macro", "fast", "deep", "lab", "technical",
        "watchlist", "portfolio", "journal", "track-record", "settings",
    }
    assert planned == []
    assert get_module("watchlist") is not None
    assert get_module("portfolio") is not None
    assert get_module("journal") is not None
    assert get_module("news") is None
    assert get_module("settings") is not None
    assert get_module("nonexistent") is None


def test_empty_data_dir_renders_all_pages_cleanly(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    client = _client()
    for url in (
        "/",
        "/macro",
        "/fast",
        "/deep",
        "/technical",
        "/watchlist",
        "/portfolio",
        "/allocate",
        "/journal",
        "/news",
        "/track-record",
        "/track-record?tab=forward",
        "/track-record?tab=calibration",
        "/settings",
        "/jobs",
        "/jobs/panel",
        "/jobs/badge",
    ):
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} failed with {resp.status_code}"

    # Legacy /upcoming/* routes redirect cleanly once modules are ready
    for old_u, new_u in (
        ("/upcoming/news", "/news"),
        ("/upcoming/journal", "/journal"),
        ("/upcoming/track-record", "/track-record"),
    ):
        redir = client.get(old_u, follow_redirects=False)
        assert redir.status_code == 303
        assert redir.headers["location"] == new_u

    # FullCalendar API returns JSON list cleanly in empty DB
    cal_api = client.get("/api/calendar/events")
    assert cal_api.status_code == 200
    assert cal_api.json() == []

    # Verify minimalist 4-block homepage & non-advice disclaimer
    home = client.get("/").text
    assert "No es asesoramiento financiero" in home
    assert "Requiere tu atención" in home
    assert "Tu Cartera" in home
    assert "Próximos 15 días" in home
    assert "Honey Money" in home


def test_static_vendor_assets_are_served_locally():
    client = _client()
    for asset in (
        "/static/app.css",
        "/static/vendor/tabler.min.css",
        "/static/vendor/tabler.min.js",
        "/static/vendor/htmx.min.js",
        "/static/vendor/echarts.min.js",
        "/static/vendor/tabulator.min.js",
        "/static/vendor/tabulator_bootstrap5.min.css",
        "/static/vendor/lightweight-charts.standalone.production.js",
    ):
        resp = client.get(asset)
        assert resp.status_code == 200, f"Missing static asset {asset}"
        assert len(resp.content) > 100


def test_fast_gate_and_watchlist_portfolio_settings_end_to_end(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    # Seed DB with US companies, DEEP analysis and a pending health proposal
    from src import state as st

    conn = connect(tmp_path / "federales.db")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521','DECK','Deckers Outdoor','3140','NoDur')")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0001018840','ANF','Abercrombie & Fitch','5651','Shops')")
    conn.execute("INSERT INTO fast_run (id, run_dir, run_name, strategy_id, strategy_version, data_cutoff) VALUES (1,'r','2026-11-22_value-investing','VALUE_INVESTING','2.2.0','2026-11-22')")
    conn.execute(
        "INSERT INTO fast_company_result (fast_run_id, cik, ticker, name, passed_filter, covered, rank, selected, gate, quality, valuation, combined, ten_k_check, reason, industry) "
        "VALUES (1,'0000910521','DECK','Deckers Outdoor',1,1,1,1,'auto',92.0,95.0,93.0,'MATCH','auto','NoDur'),"
        "(1,'0001018840','ANF','Abercrombie & Fitch',1,1,2,0,'manual',87.0,90.0,88.0,'','manual','Shops')"
    )
    conn.execute("INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) VALUES (1,'0000910521','VALUE_INVESTING',1,'2026-11-22','done','3.0.0','k1',100.0)")
    conn.execute("INSERT INTO deep_selection VALUES (1,'0000910521',1,92.0,95.0,93.0,'auto')")
    conn.execute("INSERT INTO signal VALUES (1,'net_debt',-100.0,'2026-11-22','nd',NULL)")
    conn.execute("INSERT INTO scenario VALUES (1,'bear',0.25,'fixed',80.0,85.0,90.0,0.08)")
    conn.execute("INSERT INTO scenario VALUES (1,'base',0.50,'fixed',115.0,125.0,135.0,0.12)")
    conn.execute("INSERT INTO scenario VALUES (1,'bull',0.25,'fixed',145.0,155.0,165.0,0.16)")
    conn.execute("INSERT INTO result VALUES (1,'numbers',?)", (json.dumps({
        "base": {"revenue": 1000.0, "margin": 0.15, "shares": 10.0, "as_of": "2025-12-31", "price": 100.0},
        "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
        "scenarios": {
            "bear": {"revenue_growth": 0.02, "fcf_margin": 0.13},
            "base": {"revenue_growth": 0.08, "fcf_margin": 0.16},
            "bull": {"revenue_growth": 0.14, "fcf_margin": 0.19},
        },
        "comparison": {"weighted_value": 122.5},
        "weighted_return": 0.125,
    }),))
    conn.execute(
        "INSERT INTO data_quality_proposal (run_dir, strategy_id, cutoff, ticker, cik, category, cause, type, concept, tag, how, status, created_at) "
        "VALUES ('r','VALUE_INVESTING','2026-11-22','ANF','0001018840','missing_capex','Uses own tag','leave_out','capex','','Review only','pending','2026-11-22T10:00:00')"
    )
    st.sync_all_states(conn, as_of="2026-11-22")
    conn.commit()
    conn.close()

    # Seed portfolio caches
    cdir = tmp_path / "cache" / "portfolio"
    cdir.mkdir(parents=True)
    pd.DataFrame([("2026-11-20", 98.0, 98.0, 0.0, 0.0), ("2026-11-22", 102.0, 102.0, 0.0, 0.0)],
                 columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(cdir / "DECK_market.csv", index=False)
    pd.DataFrame([("2026-11-20", 500.0, 500.0, 0.0, 0.0), ("2026-11-22", 505.0, 505.0, 0.0, 0.0)],
                 columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(cdir / "SPY_market.csv", index=False)
    pd.DataFrame([("2026-11-20", 1.08), ("2026-11-22", 1.10)], columns=["date", "rate"]).to_csv(cdir / "fx_EURUSD.csv", index=False)

    client = _client()
    # 1. FAST gate API
    api_resp = client.get("/api/fast/2026-11-22_value-investing/companies")
    assert api_resp.status_code == 200
    comps = {c["ticker"]: c for c in api_resp.json()["companies"]}
    assert comps["DECK"]["gate"] == "auto" and comps["DECK"]["deep_id"] == 1
    assert comps["ANF"]["gate"] == "manual" and comps["ANF"]["can_send_deep"] is True

    # 2. Watchlist add -> visible -> archive -> archived section
    r_add = client.post("/watchlist/add", data={"ticker": "DECK", "strategy_id": "VALUE_INVESTING"}, follow_redirects=False)
    assert r_add.status_code == 303
    wl_html = client.get("/watchlist").text
    assert "DECK" in wl_html and "En rango atractivo" in wl_html or "Bajo precio máximo" in wl_html

    # 3. Portfolio autofill API & minimal trade entry
    af = client.get("/api/portfolio/autofill?ticker=DECK&trade_date=2026-11-22")
    assert af.status_code == 200
    af_json = af.json()
    assert af_json["strategy_id"] == "VALUE_INVESTING" and af_json["fx_eurusd"] == pytest.approx(1.10)

    r_buy = client.post("/portfolio/trade", data={
        "ticker": "DECK", "trade_type": "BUY", "trade_date": "2026-11-20",
        "shares": "10", "price_usd": "98.0", "strategy_id": "VALUE_INVESTING", "fx_eurusd": "1.08",
    }, follow_redirects=False)
    assert r_buy.status_code == 303
    pf_html = client.get("/portfolio").text
    assert "DECK" in pf_html
    pf_perf = client.get("/portfolio?tab=rentabilidad").text
    assert "chart-opportunity" in pf_perf and "Desglose EUR" in pf_perf and "Empresa" in pf_perf

    # 4. Settings Data Quality tab shows pending proposal & accepts leave_out cleanly
    st_html = client.get("/settings?tab=datos").text
    assert "ANF" in st_html and "Uses own tag" in st_html
    r_dec = client.post("/settings/health/proposal/1/decide", data={"action": "accept", "prop_type": "leave_out"}, follow_redirects=False)
    assert r_dec.status_code == 303
    conn2 = connect(tmp_path / "federales.db")
    assert conn2.execute("SELECT status FROM data_quality_proposal WHERE id=1").fetchone()[0] == "accepted"
    conn2.close()


def test_jobs_validation_rejects_bad_inputs(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    client = _client()

    # Unknown action
    r1 = client.post("/jobs/run", data={"action": "rm_rf"})
    assert r1.status_code == 400

    # Invalid date
    r2 = client.post("/jobs/run", data={"action": "macro", "cutoff": "not-a-date"})
    assert r2.status_code == 400

    # Invalid ticker injection
    r3 = client.post("/jobs/run", data={"action": "technical", "ticker": "DECK;whoami"})
    assert r3.status_code == 400


def test_cli_ui_requires_both_ssl_args():
    from src.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["ui", "--ssl-certfile", "cert.pem", "--no-open"])
    assert exc.value.code != 0


@pytest.mark.local_data
def test_real_local_data_screens_render_completely(tmp_path, monkeypatch):
    real_db = settings.DATA_DIR / "federales.db"
    if not real_db.is_file():
        pytest.skip("Local data/federales.db not present")

    # Work on a copy: opening pages may write (e.g. a DEEP opened is marked as read).
    import sqlite3

    from src import db as db_mod
    from src.ui import jobs as jobs_mod

    copy = tmp_path / "federales.db"
    src_conn = sqlite3.connect(f"file:{real_db.as_posix()}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(copy)
    src_conn.backup(dst_conn)
    dst_conn.close()
    src_conn.close()
    monkeypatch.setattr(db_mod, "db_path", lambda: copy)
    monkeypatch.setattr(jobs_mod, "db_path", lambda: copy)

    client = _client()

    for url, expected in (
        ("/", "Requiere tu atención"),
        ("/macro", "chart-rates"),
        ("/fast", "fast-table"),
        ("/deep", "deep-table"),
        ("/watchlist", "Watchlist"),
        ("/portfolio", "Registrar operación"),
        ("/settings", "Tus ajustes"),
        ("/settings?tab=datos", "Calidad de datos SEC"),
    ):
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"
        assert expected in resp.text

    # Open a real DEEP detail page (find first analysis_id from DB)
    conn = connect()
    row = conn.execute("SELECT id, cik FROM analysis WHERE stage='done' ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row is not None
    r_detail = client.get(f"/deep/{row['id']}")
    assert r_detail.status_code == 200
    assert "Abrir pestaña Escenarios" in r_detail.text
    assert "No es asesoramiento financiero" in r_detail.text

    r_tech = client.get("/technical?ticker=DECK")
    assert r_tech.status_code == 200
    assert "tv-chart" in r_tech.text
    assert "Máx. aceptable DEEP" in r_tech.text

    # Verify non-empty chart series payloads directly through data loaders
    from src.ui import data as D
    macro_view = D.load_macro_view(years=3)
    assert macro_view["available"] is True
    assert len(macro_view["charts"]["rates"]["us10y"]) > 100
    assert len(macro_view["charts"]["spy"]["spy"]) > 100

    deep_detail = D.load_deep_company_view(row["id"])
    assert deep_detail is not None
    assert len(deep_detail["questions"]) == 10
    assert len(deep_detail["charts"]["scenarios"]["items"]) >= 3
    assert len(deep_detail["charts"]["projection"]["years"]) >= 5

    # The chart reads the cache folder the technical engine writes: here, the real one (read only).
    monkeypatch.setattr(settings, "CACHE_DIR", real_db.parent / "cache")
    tech_view = D.load_technical_view("DECK")
    assert tech_view["available"] is True
    assert len(tech_view["chart"]["candles"]) > 200
    assert len(tech_view["chart"]["sma200"]) > 50
    assert any(pl["title"] == "Máx. aceptable DEEP" for pl in tech_view["chart"]["price_lines"])

    # Phase 4 routes on real DB (Noticias & Calendario are separate tabs)
    r_news = client.get("/news")
    assert r_news.status_code == 200
    r_cal = client.get("/news?tab=calendario")
    assert r_cal.status_code == 200
    assert "federales-calendar" in r_cal.text
    assert "fullcalendar.min.js" in r_cal.text

    r_diff = client.get(f"/deep/{row['id']}/diff")
    assert r_diff.status_code == 200

    # Phase 5 routes on real DB
    deck_tech_strat = tech_view["selected"].get("strategy_id") or ""
    deck_tech_q = f"&strategy={deck_tech_strat}" if deck_tech_strat else ""
    for u5, tok5 in (
        ("/journal", "Noticias, calendario y diario"),
        ("/journal?tab=noticias", "Noticias recientes"),
        ("/journal?tab=calendario", "Calendario de empresas seguidas"),
        ("/journal?tab=diario", "Evaluación de posiciones cerradas"),
        ("/allocate?amount=2500&currency=EUR", "porcentaje óptimo de liquidez"),
        ("/company/DECK", "Vista 360°"),
        ("/company/DECK?tab=deep", "Abrir pestaña Escenarios"),
        ("/company/DECK?tab=escenarios", "chart-deep-scenarios"),
        ("/company/DECK?tab=escenarios", "chart-deep-fcf-margin"),
        ("/company/DECK?tab=escenarios", "Curva anual proyectada"),
        (f"/company/DECK?tab=tecnico{deck_tech_q}", "tv-chart"),
        ("/company/DECK?tab=seguimiento", "Semáforo de hitos"),
        ("/company/DECK?tab=novedades", "Solo contexto · nunca disparan revisión"),
        ("/company/DECK?tab=diario", "Línea temporal completa"),
    ):
        r5 = client.get(u5)
        assert r5.status_code == 200, f"{u5} failed with {r5.status_code}"
        assert tok5 in r5.text
        assert "No es asesoramiento financiero" in r5.text


def test_replaying_a_partial_sale_form_moves_cash_only_once(tmp_path, monkeypatch):
    import re
    from src import user_settings
    from src.portfolio import store

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: tmp_path / "federales.db")
    conn = connect()
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000910521','DECK','Deckers')")
    store.record_trade(conn, "DECK", "BUY", "2026-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1)
    user_settings.save(conn, {"cash_eur": 0.0})
    client = TestClient(create_app(auto_update=False))
    data = {"ticker": "DECK", "entry_mode": "external", "trade_type": "SELL", "trade_date": "2026-02-02",
            "shares": "2", "price_usd": "110", "fx_eurusd": "1.1", "commission_usd": "0",
            "exit_reason": "precio_sobre_valor", "cash_source": "liquidity"}
    for i in (1, 2):
        tokens = re.findall(r'name="submission_id" value="([^"]+)"', client.get("/portfolio").text)
        data["submission_id"] = tokens[-1] if tokens else str(i)
        for _ in range(2):
            response = client.post("/portfolio/trade", data=data, follow_redirects=False)
            assert "msg=" in response.headers["location"], response.headers["location"]
        assert conn.execute("SELECT COUNT(*) FROM portfolio_trade WHERE trade_type='SELL'").fetchone()[0] == i
        assert store._declared_cash_eur(conn) == 200 * i
        assert tokens
    conn.close()


def test_phase5_journal_allocate_and_company_360_ui_flows(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    conn = connect(tmp_path / "federales.db")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521','DECK','Deckers Outdoor','3140','NoDur')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1,'r1','VALUE_INVESTING','2.2.0','2026-01-10')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (2,'r2','MID_LARGE_COMPOUNDER','3.2.0','2026-01-10')")
    for aid, frid, sid, wval in ((1, 1, "VALUE_INVESTING", 125.0), (2, 2, "MID_LARGE_COMPOUNDER", 132.0)):
        conn.execute(
            "INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) "
            "VALUES (?,'0000910521',?,?,'2026-01-10','done','3.0.0',?,95.0)",
            (aid, sid, frid, f"k{aid}"),
        )
        conn.execute("INSERT INTO signal VALUES (?,'net_debt',-100.0,'2026-01-10','nd',NULL)", (aid,))
        conn.execute("INSERT INTO scenario VALUES (?,'bear',0.25,'fixed',78.0,84.0,90.0,0.08)", (aid,))
        conn.execute("INSERT INTO scenario VALUES (?,'base',0.50,'fixed',118.0,128.0,138.0,0.14)", (aid,))
        conn.execute("INSERT INTO scenario VALUES (?,'bull',0.25,'fixed',150.0,160.0,170.0,0.18)", (aid,))
        conn.execute("INSERT INTO narrative VALUES (?,'headline','Tesis DECK congelada','Tesis DECK congelada','positivo','k',1)", (aid,))
        conn.execute(
            "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, deadline, source) "
            "VALUES (?,'0000910521','confirm','revenue_ttm','>=',5e9,1,'Hito ventas DECK','2026-01-10','2027-06-30','python')",
            (aid,),
        )
        conn.execute("INSERT INTO result VALUES (?,'numbers',?)", (aid, json.dumps({
            "base": {"revenue": 1000.0, "margin": 0.15, "shares": 10.0, "as_of": "2025-12-31", "price": 95.0},
            "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
            "scenarios": {
                "bear": {"probability": 0.25, "revenue_growth": 0.02, "fcf_margin": 0.13},
                "base": {"probability": 0.50, "revenue_growth": 0.08, "fcf_margin": 0.16},
                "bull": {"probability": 0.25, "revenue_growth": 0.14, "fcf_margin": 0.19},
            },
            "comparison": {"weighted_value": wval},
            "weighted_return": 0.14,
        })))
    conn.commit()
    conn.close()

    cdir = tmp_path / "cache" / "portfolio"
    cdir.mkdir(parents=True)
    pd.DataFrame([
        ("2026-01-10", 95.0, 95.0, 0.0, 0.0),
        ("2026-02-01", 102.0, 102.0, 0.0, 0.0),
        ("2026-11-30", 98.0, 98.0, 0.0, 0.0),
    ], columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(cdir / "DECK_market.csv", index=False)
    pd.DataFrame([
        ("2026-01-10", 500.0, 500.0, 0.0, 0.0),
        ("2026-02-01", 510.0, 510.0, 0.0, 0.0),
        ("2026-11-30", 540.0, 540.0, 0.0, 0.0),
    ], columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(cdir / "SPY_market.csv", index=False)
    pd.DataFrame([("2026-01-10", 1.08), ("2026-11-30", 1.10)], columns=["date", "rate"]).to_csv(cdir / "fx_EURUSD.csv", index=False)

    client = _client()
    # 1. Watchlist + Allocate evaluates DECK in BOTH strategies before opening
    client.post("/watchlist/add", data={"ticker": "DECK", "strategy_id": "VALUE_INVESTING"})
    client.post("/watchlist/add", data={"ticker": "DECK", "strategy_id": "MID_LARGE_COMPOUNDER"})
    alloc_html = client.get("/allocate?amount=3000&currency=EUR").text
    assert "DECK" in alloc_html
    assert "porcentaje óptimo de liquidez" in alloc_html

    # 2. Buy DECK -> freezes snapshot & opens position
    r_buy = client.post("/portfolio/trade", data={
        "ticker": "DECK", "trade_type": "BUY", "trade_date": "2026-01-15",
        "shares": "10", "price_usd": "95.0", "strategy_id": "VALUE_INVESTING",
        "fx_eurusd": "1.08", "target_weight_pct": "18",
        "return_to": "/company/DECK?tab=diario",
    }, follow_redirects=False)
    assert r_buy.status_code == 303
    assert "Compra%20registrada" in r_buy.headers["location"]

    # 3. 360° view shows strategy selector (2 strategies, VALUE marked as Tu posición), prominent Active DEEP thesis & full timeline
    c360 = client.get("/company/DECK?tab=resumen").text.replace("\u00a0", " ")
    assert "Tu posición" in c360
    assert "Tesis DEEP activa" in c360
    assert "Tesis DECK congelada" in c360
    assert "Línea temporal completa" in c360
    assert "Peso objetivo en posición" not in c360
    c360_sc = client.get("/company/DECK?tab=escenarios").text
    assert "Lo que descuenta el precio" not in c360_sc
    assert "Probabilidades:" not in c360_sc
    c360_seg = client.get("/company/DECK?tab=seguimiento").text
    assert "Hito ventas DECK" in c360_seg

    # 4. Update target weight endpoint still works (used from Watchlist/Portfolio)
    r_tw = client.post("/company/DECK/target-weight", data={"target_weight_pct": "20", "strategy_id": "VALUE_INVESTING"}, follow_redirects=False)
    assert r_tw.status_code == 303

    # 5. SELL without exit_reason rejected with error redirect; with exit_reason succeeds and appears in /journal
    r_bad_sell = client.post("/portfolio/trade", data={
        "ticker": "DECK", "trade_type": "SELL", "trade_date": "2026-02-01",
        "shares": "10", "price_usd": "102.0", "fx_eurusd": "1.08", "exit_reason": "",
    }, follow_redirects=False)
    assert r_bad_sell.status_code == 303
    assert "err=" in r_bad_sell.headers["location"]

    r_sell = client.post("/portfolio/trade", data={
        "ticker": "DECK", "trade_type": "SELL", "trade_date": "2026-02-01",
        "shares": "10", "price_usd": "102.0", "fx_eurusd": "1.08", "exit_reason": "precio_sobre_valor",
    }, follow_redirects=False)
    assert r_sell.status_code == 303
    assert "msg=" in r_sell.headers["location"]

    j_html = client.get("/journal?tab=diario").text
    assert "Precio por encima de valor" in j_html
    assert "Fotos congeladas al entrar" not in j_html



def test_phase4_monitoring_calendar_and_diff_ui_flows(tmp_path: Path, monkeypatch):
    from datetime import date, timedelta

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    conn = connect(tmp_path / "federales.db")
    today = date.today().isoformat()
    in_5d = (date.today() + timedelta(days=5)).isoformat()
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521', 'DECK', 'Deckers Outdoor', '3140', 'NoDur')")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0001056288', 'FHI', 'Federated Hermes', '6282', 'Money')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1, 'r1', 'VALUE_INVESTING', '2.2.0', '2026-01-15')")
    conn.execute("INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) VALUES (1, '0000910521', 'VALUE_INVESTING', 1, '2026-01-15', 'done', '3.0.0', 'k1', 100.0)")
    conn.execute("INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, stage, deep_config_version, inputs_key, price) VALUES (2, '0001056288', 'VALUE_INVESTING', 1, '2026-01-15', 'done', '3.0.0', 'k2', 40.0)")
    conn.execute("INSERT INTO portfolio_position (cik, ticker, name, strategy_id, status, opened_at) VALUES ('0000910521', 'DECK', 'Deckers Outdoor', 'VALUE_INVESTING', 'open', '2026-01-15')")
    conn.execute("INSERT INTO watchlist_item (cik, ticker, name, strategy_id, status, added_at) VALUES ('0001056288', 'FHI', 'Federated Hermes', 'VALUE_INVESTING', 'active', '2026-01-15')")

    # Insert one trigger event, one positive insider buy context, one news item and one upcoming calendar event
    conn.execute(
        "INSERT INTO monitoring_event (cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, detail, recommends_deep, status) "
        "VALUES ('0000910521', 'VALUE_INVESTING', 'DECK', 'new_10k', 'trigger', 'sec', ?, ?, 'k1', 'DECK: nuevo 10-K', 'Detalle 10-K', 1, 'unread')",
        (today, today),
    )
    ev_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO monitoring_event (cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, detail, recommends_deep, status) "
        "VALUES ('0000910521', '', 'DECK', 'insider_buy', 'positive', 'insiders', ?, ?, 'k2', 'DECK: compra insider', 'Detalle compra', 0, 'unread')",
        (today, today),
    )
    conn.execute(
        "INSERT INTO company_news (cik, ticker, published_at, source, headline, summary, url, dedup_key, fetched_at) "
        "VALUES ('0000910521', 'DECK', ?, 'Reuters', 'Deckers launches new Hoka line', 'Resumen', 'https://ex.com', 'nk1', ?)",
        (today, today),
    )
    conn.execute(
        "INSERT INTO calendar_event (cik, ticker, strategy_id, event_type, event_date, time_hint, status, source, title, detail, dedup_key, updated_at) "
        "VALUES ('0000910521', 'DECK', '', 'earnings', ?, 'amc', 'confirmed', 'finnhub', 'DECK: resultados T3', 'Confirmada', 'ck1', ?)",
        (in_5d, today),
    )
    conn.commit()
    conn.close()

    client = _client()
    home = client.get("/").text
    assert "DECK: resultados T3" in home
    home_rev = client.get("/?tab=revision").text
    assert "DECK: nuevo 10-K" in home_rev
    assert "Revisar DEEP" in home_rev
    assert "DECK: compra insider" in home_rev
    assert "Sin cambios:" in home_rev and "FHI" in home_rev  # FHI has no events

    news = client.get("/news").text
    assert "Deckers launches new Hoka line" in news
    assert "Ver avisos y cambios en Inicio" in news

    cal_json = client.get("/api/calendar/events").json()
    assert len(cal_json) == 1
    assert cal_json[0]["extendedProps"]["status_es"] == "Confirmada"

    # Dismiss trigger event + mark weekly reviewed
    r_dis = client.post(f"/monitoring/events/{ev_id}/status", data={"status": "dismissed", "return_to": "/"}, follow_redirects=False)
    assert r_dis.status_code == 303


def test_track_record_tabs_and_calibration_math(tmp_path: Path, monkeypatch):
    import json
    import pandas as pd
    from src.db import connect
    from src.financials.facts import CompanyFacts, Fact
    from src.financials import store as fstore
    from src.study import track_record as TR

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    # Seed minimal results.json + report.html
    sdir = tmp_path / "studies" / "strategy_comparison"
    sdir.mkdir(parents=True)
    (sdir / "report.html").write_text("<html><script src='echarts.min.js'></script><body>Informe de prueba</body></html>", encoding="utf-8")
    (sdir / "results.json").write_text(json.dumps({
        "meta": {
            "study_id": "strategy_comparison", "study_version": "1.2.0",
            "start_date": "2020-01-03", "end_date": "2026-11-20", "weeks": 2, "years": 6.88,
            "calibration_note": "Nota in-sample", "counts": {"listed_with_snaps": 100, "delisted_with_snaps": 20},
            "parameters": {"thresholds": [90, 85, 80]},
            "excluded_signals": [{"signal": "risk_factors_change_percentile", "severity": "warning", "strategies": ["VALUE_INVESTING"], "reason": "Requiere texto 10-K."}],
        },
        "fridays": ["2020-01-03", "2020-01-10"],
        "benchmarks": {
            "SPY": {"label": "S&P 500", "metrics": {"cagr": 0.13, "max_drawdown": -0.31, "sharpe": 0.80, "calendar_years": {"2020": 0.18}}},
            "QQQ": {"label": "QQQ", "metrics": {"cagr": 0.18}},
            "IWM": {"label": "IWM", "metrics": {"cagr": 0.10}},
            "BIL": {"label": "BIL", "metrics": {"cagr": 0.02}},
        },
        "benchmark_series": {"SPY": [1.0, 1.01]},
        "strategies": {
            "value-investing": {
                "meta": {"label": "Value Investing", "cost_bps": 15, "primary_benchmark": "IEF"},
                "strategy_id": "VALUE_INVESTING", "strategy_version": "2.2.0", "deep_version": "1.5.0",
                "exit_policy": {"threshold": 85, "exit_mode": "fast_combined", "note": "ok"},
                "exit_matrix": {}, "thresholds": {},
            },
        },
        "combined": {},
        "recommended_combined": {
            "policy_small80": {
                "thresholds": {"value-investing": 85, "mid-large": 80, "small": 80},
                "modes": {
                    "a1": {
                        "fixed_40_40_20": {"label": "Fija 40/40/20", "metrics": {"cagr": 0.17, "max_drawdown": -0.23, "sharpe": 0.95, "alpha": {"SPY": 0.04}, "rolling": {"SPY": {"5y": {"beat_rate": 0.92}}}, "calendar_years": {"2020": 0.22}}, "alpha_12_18": 0.03, "alpha_19_26": 0.04, "series": {"nav": [1.0, 1.02], "dd": [0.0, 0.0]}},
                        "macro_bands": {"label": "Bandas Macro", "metrics": {"cagr": 0.18, "max_drawdown": -0.22, "sharpe": 0.96, "alpha": {"SPY": 0.05}, "rolling": {"SPY": {"5y": {"beat_rate": 0.91}}}, "calendar_years": {"2020": 0.24}}, "alpha_12_18": 0.04, "alpha_19_26": 0.05, "series": {"nav": [1.0, 1.03], "dd": [0.0, 0.0]}},
                    },
                    "a2": {
                        "fixed_40_40_20": {"label": "Fija 40/40/20", "metrics": {"cagr": 0.19, "max_drawdown": -0.27, "sharpe": 0.96, "alpha": {"SPY": 0.06}, "rolling": {"SPY": {"5y": {"beat_rate": 1.0}}}}},
                        "macro_bands": {"label": "Bandas Macro", "metrics": {"cagr": 0.20, "max_drawdown": -0.26, "sharpe": 0.97, "alpha": {"SPY": 0.07}, "rolling": {"SPY": {"5y": {"beat_rate": 1.0}}}}},
                    },
                },
            }
        },
        "macro": {"version": "1.0", "months_evaluated": 2, "months_with_oas": 1, "monthly_log": [{"date": "2020-01-03", "weights": {"value-investing": 0.4, "mid-large": 0.4, "small": 0.2}}]},
    }), encoding="utf-8")

    # Seed DB with 1 real selection, 1 finished analysis, 1 closed projection (2025-12-31) + 1 future projection (2027-12-31)
    conn = connect()
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000001234', 'ACME', 'ACME CORP')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff, imported_at) VALUES (1, 'data/runs/2024-12-31_mid-large', 'MID_LARGE_COMPOUNDER', '4.1.0', '2024-12-31', '2024-12-31')")
    conn.execute("INSERT INTO deep_selection (fast_run_id, cik, rank, quality, valuation, combined, reason) VALUES (1, '0000001234', 1, 86.0, 79.0, 84.2, 'auto')")
    conn.execute("INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, stage, deep_config_version, inputs_key, code_commit, price, created_at, updated_at) VALUES (1, '0000001234', 'MID_LARGE_COMPOUNDER', 1, '2024-12-31', 'done', '3.3.0', 'k1', 'abc', 100.0, '2024-12-31', '2024-12-31')")
    conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) VALUES (1,'bear',0.25,70,80,90,0.04),(1,'base',0.5,120,130,140,0.14),(1,'bull',0.25,160,180,200,0.22)")
    conn.execute("INSERT INTO projection (analysis_id, scenario, year, period_end, growth, revenue, fcf_margin) VALUES (1,'bear',1,'2025-12-31',0.02,1020,0.14),(1,'base',1,'2025-12-31',0.10,1100,0.18),(1,'bull',1,'2025-12-31',0.18,1180,0.22)")
    conn.execute("INSERT INTO projection (analysis_id, scenario, year, period_end, growth, revenue, fcf_margin) VALUES (1,'bear',2,'2027-12-31',0.02,1040,0.14),(1,'base',2,'2027-12-31',0.10,1210,0.18),(1,'bull',2,'2027-12-31',0.18,1390,0.22)")
    conn.commit()
    conn.close()

    # Mock actual 2025 TTM revenue = 1040 (vs 1100 base -> -5.45% error, optimistic, inside [1020, 1180] band)
    q_rev = [Fact(260.0, f"2025-{qm}", start=f"2025-{qs}", filed=f"2025-{qm}") for qs, qm in (("10-01","12-31"),("07-01","09-30"),("04-01","06-30"),("01-01","03-31"))]
    q_ocf = [Fact(52.0, f"2025-{qm}", start=f"2025-{qs}", filed=f"2025-{qm}") for qs, qm in (("10-01","12-31"),("07-01","09-30"),("04-01","06-30"),("01-01","03-31"))]
    q_cap = [Fact(10.4, f"2025-{qm}", start=f"2025-{qs}", filed=f"2025-{qm}") for qs, qm in (("10-01","12-31"),("07-01","09-30"),("04-01","06-30"),("01-01","03-31"))]
    q_sbc = [Fact(0.0, f"2025-{qm}", start=f"2025-{qs}", filed=f"2025-{qm}") for qs, qm in (("10-01","12-31"),("07-01","09-30"),("04-01","06-30"),("01-01","03-31"))]
    fake_cf = CompanyFacts(cik="0000001234", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
                           latest_period_end="2025-12-31", fiscal_years=[],
                           quarters={"revenue": q_rev, "operating_cash_flow": q_ocf, "capex": q_cap, "stock_based_compensation": q_sbc},
                           annual={}, instants={})
    monkeypatch.setattr(fstore, "load", lambda cik, cutoff: fake_cf)
    monkeypatch.setattr(TR, "_lookup_prices_local", lambda tks, ref: {
        "ACME": pd.DataFrame({"date": ["2024-12-31", "2026-11-20"], "close": [100.0, 125.0]}),
        "SPY": pd.DataFrame({"date": ["2024-12-31", "2026-11-20"], "close": [500.0, 550.0]}),
    })

    client = _client()
    h = client.get("/track-record?tab=history")
    assert h.status_code == 200 and "Estudio v1.2.0" in h.text
    hm = client.get("/track-record?tab=methodology")
    assert hm.status_code == 200 and "risk_factors_change_percentile" in hm.text and "Qué no cuadra" in hm.text
    html_resp = client.get("/track-record/report.html")
    assert html_resp.status_code == 200 and "Informe de prueba" in html_resp.text
    ech_resp = client.get("/track-record/echarts.min.js")
    assert ech_resp.status_code == 200 and len(ech_resp.content) > 1000

    f = client.get("/track-record?tab=forward")
    assert f.status_code == 200 and "ACME" in f.text and "+25,0" in f.text and "+15,0" in f.text

    c = client.get("/track-record?tab=calibration")
    assert c.status_code == 200 and "ACME" in c.text and "optimista" in c.text and "2025-12-31" in c.text

    r_wk = client.post("/monitoring/weekly-reviewed", data={"return_to": "/news"}, follow_redirects=False)
    assert r_wk.status_code == 303

    home2 = client.get("/").text
    assert "DECK: nuevo 10-K" not in home2


def test_company_360_escenarios_tab_renders_charts_curve_and_growth_ways(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")

    conn = connect(tmp_path / "federales.db")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521','DECK','Deckers Outdoor','3140','NoDur')")
    conn.execute("INSERT INTO fast_run (id, run_dir, strategy_id, strategy_version, data_cutoff) VALUES (1,'r1','VALUE_INVESTING','2.2.1','2026-06-01')")
    conn.execute(
        "INSERT INTO analysis (id, cik, strategy_id, fast_run_id, cutoff, facts_as_of, stage, mode, deep_config_version, inputs_key, price) "
        "VALUES (1,'0000910521','VALUE_INVESTING',1,'2026-06-01','2026-03-31','done','llm','3.6.3','k1',100.0)"
    )
    conn.execute(
        "INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high, implied_return) VALUES "
        "(1,'bear',0.25,85.0,95.0,105.0,0.08),"
        "(1,'base',0.50,120.0,135.0,150.0,0.16),"
        "(1,'bull',0.25,160.0,180.0,200.0,0.23)"
    )
    for yr in range(1, 6):
        conn.execute(
            "INSERT INTO projection (analysis_id, scenario, year, period_end, growth, revenue, fcf_margin, cash_flow, eps) VALUES "
            "(1,'bear',?, ?,0.04, ?,0.14, ?,4.0),"
            "(1,'base',?, ?,0.10, ?,0.18, ?,6.0),"
            "(1,'bull',?, ?,0.16, ?,0.22, ?,8.0)",
            (
                yr, f"{2026+yr}-03-31", 4000e6 * (1.04 ** yr), 560e6 * (1.04 ** yr),
                yr, f"{2026+yr}-03-31", 4000e6 * (1.10 ** yr), 720e6 * (1.10 ** yr),
                yr, f"{2026+yr}-03-31", 4000e6 * (1.16 ** yr), 880e6 * (1.16 ** yr),
            ),
        )
    numbers_payload = {
        "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
        "base": {"revenue": 4000e6, "margin": 0.175, "as_of": "2026-03-31", "no_growth_value": 112.0},
        "comparison": {"weighted_value": 136.25, "weighted_change": 0.3625},
        "weighted_return": 0.158,
        "margin_of_safety": {"weighted": 0.266, "no_growth": 0.107},
        "probability_basis": "por empresa desde 25/50/25: sin alertas",
        "reverse_by_rate": {"0.08": 0.03, "0.09": 0.045, "0.10": 0.06},
        "scenarios": {
            "price": {"fcf_margin": 0.175},
            "bear": {"probability": 0.25, "revenue_growth": 0.04, "year1_growth": 0.05, "fcf_margin": 0.14, "margin_terminal": 0.13, "terminal_growth": 0.02, "implied_return": 0.08, "pe_today": 18.0, "pe_justified": 16.0},
            "base": {"probability": 0.50, "revenue_growth": 0.10, "year1_growth": 0.12, "fcf_margin": 0.18, "margin_terminal": 0.17, "terminal_growth": 0.025, "half_life_years": 4.5, "implied_return": 0.16, "pe_today": 18.0, "pe_justified": 22.0},
            "bull": {"probability": 0.25, "revenue_growth": 0.16, "year1_growth": 0.18, "fcf_margin": 0.22, "margin_terminal": 0.20, "terminal_growth": 0.03, "implied_return": 0.23, "pe_today": 18.0, "pe_justified": 27.0},
        },
        "sensitivity": [
            {"variable": "revenue_growth", "mid": 135.0, "down": 115.0, "up": 158.0, "effect": 0.16, "step": 0.02},
            {"variable": "fcf_margin", "mid": 135.0, "down": 122.0, "up": 148.0, "effect": 0.10, "step": 0.02},
        ],
    }
    gt_payload = {
        "bottom_up": {"y1": 0.12, "y2": 0.11, "cagr_2y": 0.115, "python": {}, "llm": {"confidence": "alta"}},
        "calibrated_model": {
            "archetype_label": "Consumo / Marca",
            "cagr_2y": 0.105,
            "cagr_5y_p25": 0.05, "cagr_5y_p50": 0.095, "cagr_5y_p75": 0.14,
            "path_a1_a5": [0.11, 0.10, 0.095, 0.09, 0.08],
            "half_life_years": 4.2,
            "margin_5y_p25": 0.14, "margin_5y_p50": 0.18, "margin_5y_p75": 0.21,
        },
        "historical": {"k": 40, "y1_p50": 0.10, "y2_p50": 0.09, "cagr_5y_p25": 0.04, "cagr_5y_p50": 0.09, "cagr_5y_p75": 0.15},
        "discrepancy_2y_pts": 2.5,
        "discrepancy_5y_pts": 0.5,
        "high_discrepancy": False,
    }
    conn.execute("INSERT INTO result VALUES (1,'numbers',?), (1,'growth_triangulation',?)",
                 (json.dumps(numbers_payload), json.dumps(gt_payload)))
    conn.commit()
    conn.close()

    client = _client()
    r_sc = client.get("/company/DECK?strategy=VALUE_INVESTING&tab=escenarios")
    assert r_sc.status_code == 200
    body = r_sc.text
    assert 'aria-current="page"' in body
    assert "chart-deep-scenarios" in body
    assert "chart-deep-sensitivity" in body
    assert "chart-deep-projection" in body
    assert "chart-deep-fcf-margin" in body
    assert "Curva anual proyectada (Año 1 a Año 5)" in body
    assert "Contraste de vías de crecimiento y margen" in body
    assert "Vía 2 · Modelo general calibrado" in body
    assert "Tramo terminal (Años 6–10)" in body

    # Vista 360° DEEP tab shows compact link to Escenarios instead of duplicating charts
    r_dp = client.get("/company/DECK?strategy=VALUE_INVESTING&tab=deep")
    assert r_dp.status_code == 200
    assert "Abrir pestaña Escenarios" in r_dp.text
    assert 'id="chart-deep-scenarios"' not in r_dp.text

    # /deep/1 renders inside Vista 360° DEEP tab (with link to Escenarios)
    r_st = client.get("/deep/1")
    assert r_st.status_code == 200
    assert "Abrir pestaña Escenarios" in r_st.text




def test_fast_reasons_of_a_10k_hold_are_localized(monkeypatch):
    from src.ui.data import fast_reason_es

    reason = "10-K contrast: revenue differs from the 10-K, fcf differs from the 10-K (to review)"
    monkeypatch.setenv("HONEY_MONEY_LANG", "es")
    assert fast_reason_es(reason) == ("Contraste 10-K: ingresos no coincide con el 10-K, flujo de caja libre no coincide "
                                      "con el 10-K (a revisar)")
    monkeypatch.setenv("HONEY_MONEY_LANG", "en")
    assert fast_reason_es(reason) == "10-K check: revenue differs from the 10-K, fcf differs from the 10-K (to review)"


def test_home_lists_a_deep_analysis_in_progress(tmp_path: Path, monkeypatch):
    """Home used to fail (500) whenever a DEEP analysis was half done."""
    from src import db

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    conn = db.connect(tmp_path / "federales.db")
    conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000000001', 'T1', 'Test 1')")
    for run, stage, facts in (("r1", "done", "2026-06-30"), ("r2", "reading", "2026-09-30")):
        db.upsert(conn, "fast_run", {"run_dir": str(tmp_path / "runs" / run), "strategy_id": "VALUE_INVESTING",
                                     "strategy_version": "1", "data_cutoff": "2026-12-01", "code_commit": "x",
                                     "companyfacts_modified": "", "imported_at": "2026-12-01"}, ["run_dir"])
        rid = conn.execute("SELECT max(id) FROM fast_run").fetchone()[0]
        conn.execute("INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, "
                     "deep_config_version, inputs_key, code_commit, created_at, updated_at) VALUES "
                     "('0000000001', ?, 'VALUE_INVESTING', '2026-12-01', ?, ?, 'llm', '3', ?, 'x', 'n', 'n')",
                     (rid, facts, stage, run))
    conn.commit()
    conn.close()
    r = _client().get("/")
    assert r.status_code == 200
    assert "T1" in r.text
