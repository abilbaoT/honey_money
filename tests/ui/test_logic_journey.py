"""Exercise the local application with reproducible data and production SQLite migrations."""

import json
from datetime import date, timedelta

import pandas as pd
from fastapi.testclient import TestClient

from src import state, user_settings
from src.db import connect
from src.deep import llm
from src.deep.config import strategy_profile
from src.deep.run import basic_sheet
from src.macro.engine import evaluate as evaluate_macro
from src.screening.config.settings import settings
from src.technical.bridge import load_deep_context
from src.technical.planner import build_position_plan
from src.technical.profile import build_technical_profile
from src.ui.app import create_app


VALUE = "VALUE_INVESTING"
MID = "MID_LARGE_COMPOUNDER"
SMALL = "SMALL_CAP_ASYMMETRY"


def seed_portfolio(data):
    """Create test data only, with a working UI and no network or private database."""
    data.mkdir(parents=True, exist_ok=True)
    today = date.today()
    dates = [(today - timedelta(days=days)).isoformat() for days in range(5, -1, -1)]
    start, _, _, _, _, cut = dates
    trading_days = pd.bdate_range(end=start, periods=300)
    with connect(data / "federales.db") as conn:
        versions = state.active_versions()
        names = {VALUE: "value-investing", MID: "mid-large", SMALL: "small"}
        for i, sid in enumerate(names, 1):
            conn.execute(
                "INSERT INTO fast_run(id,run_dir,run_name,strategy_id,strategy_version,data_cutoff,is_latest,imported_at) "
                "VALUES(?,?,?,?,?,?,1,?)",
                (i, names[sid], names[sid], sid, versions["fast"][sid], start, start + "T12:00:00"),
            )
        pairs = [
            ("ZFA", VALUE, "llm", "ENTER_INITIAL", True, False),
            ("ZFA", MID, "mechanical", None, True, False),
            ("ZFB", MID, "llm", "ENTER_INITIAL", True, False),
            ("ZFC", SMALL, "mechanical", "ENTER_INITIAL", True, False),
            ("ZFD", VALUE, "llm", "NO_VALID_ENTRY", True, False),
            ("ZFE", SMALL, "mechanical", None, False, False),
            ("ZFF", SMALL, "mechanical", "ENTER_INITIAL", True, True),
        ]
        ciks = {}
        aids = {}
        for ticker, sid, mode, plan, priced, veto in pairs:
            cik = ciks.setdefault(ticker, str(len(ciks) + 1).zfill(10))
            state.ensure_company(conn, cik, ticker, f"Empresa ficticia {ticker}", "3140", "NoDur")
            run = list(names).index(sid) + 1
            conn.execute(
                "INSERT INTO fast_company_result(fast_run_id,cik,ticker,name,passed_filter,covered,gate,quality,"
                "valuation,combined) VALUES(?,?,?,?,1,1,'auto',92,94,93)",
                (run, cik, ticker, ticker),
            )
            aid = conn.execute(
                "INSERT INTO analysis(cik,fast_run_id,strategy_id,cutoff,facts_as_of,stage,mode,inputs_key,price) "
                "VALUES(?,?,?,?,?,'done',?,?,100)",
                (cik, run, sid, start, start, mode, f"{ticker}-{sid}"),
            ).lastrowid
            aids[ticker, sid] = aid
            if priced:
                conn.execute("INSERT INTO scenario VALUES (?,'base',0.50,'fixed',115,125,135,0.12)", (aid,))
                conn.execute("INSERT INTO scenario VALUES (?,'bear',0.25,'fixed',80,85,90,0.06)", (aid,))
                conn.execute("INSERT INTO scenario VALUES (?,'bull',0.25,'fixed',145,155,165,0.16)", (aid,))
                conn.execute("INSERT INTO result VALUES (?,'numbers',?)", (aid, json.dumps({
                    "comparison": {"weighted_value": 125}, "weighted_return": 0.12,
                    "policy": {"discount_rate": 0.09},
                    "base": {"price": 100, "revenue": 1000, "shares": 10, "margin": 0.15},
                    "scenarios": {},
                })))
            if mode == "mechanical":
                sheet = basic_sheet([], strategy_profile(sid), None)
                conn.execute("INSERT INTO result VALUES (?,'basic',?)", (aid, json.dumps(sheet)))
            if plan:
                price = 140.0 if plan == "NO_VALID_ENTRY" else 100.0
                daily = pd.DataFrame({
                    "datetime": trading_days, "close": price, "open": price,
                    "high": price * 1.01, "low": price * 0.99, "volume": 100000,
                })
                profile = build_technical_profile(ticker, daily, daily, start, strategy_id=sid)
                built = build_position_plan(load_deep_context(conn, aid, start), profile, {})
                assert built["plan_status"] == plan
                technical_cache = data / "cache" / "technical"
                technical_cache.mkdir(parents=True, exist_ok=True)
                daily.to_csv(technical_cache / f"{ticker}_daily.csv", index=False)
                conn.execute(
                    "INSERT INTO technical_plan(cik,strategy_id,ticker,analysis_id,cutoff,config_version,price,"
                    "max_acceptable_price,plan_status,profile_json,plan_json) VALUES(?,?,?,?,?,?,?,115,?,?,?)",
                    (cik, sid, ticker, aid, start, versions["technical"], price, plan,
                     json.dumps(profile), json.dumps(built)),
                )
            if veto:
                conn.execute(
                    "UPDATE fast_company_result SET passed_filter=0, gate='blocked',failure_type='ENTRY_VETO',"
                    "failure_reasons='Margen bruto en rojo' WHERE fast_run_id=? AND cik=?", (run, cik),
                )
        for ticker, sid in (("ZFA", VALUE), ("ZFB", MID), ("ZFC", SMALL), ("ZFX", "EXTERNAL")):
            cik = ciks.get(ticker, "0000000009")
            state.ensure_company(conn, cik, ticker, ticker, "3140", "NoDur", is_external=sid == "EXTERNAL")
            pid = conn.execute(
                "INSERT INTO portfolio_position(cik,ticker,name,strategy_id,status,opened_at) VALUES(?,?,?,?,'open',?)",
                (cik, ticker, ticker, sid, start),
            ).lastrowid
            conn.execute(
                "INSERT INTO portfolio_trade(position_id,cik,ticker,trade_type,trade_date,shares,price_usd,fx_eurusd,created_at) "
                "VALUES(?,?,?,'BUY',?,10,100,1.1,?)", (pid, cik, ticker, start, start),
            )
        conn.execute(
            "INSERT INTO portfolio_position(cik,ticker,name,strategy_id,status,opened_at,closed_at,close_reason) "
            "VALUES('0000000009','ZFX','ZFX','EXTERNAL','closed',?,?, 'liquidez')", (start, dates[1]),
        )
        for ticker, sid in (("ZFA", MID), ("ZFD", VALUE), ("ZFF", SMALL)):
            conn.execute(
                "INSERT INTO watchlist_item(cik,ticker,name,strategy_id,status,added_at) VALUES(?,?,?,?,'active',?)",
                (ciks[ticker], ticker, ticker, sid, start),
            )
        conn.execute(
            "INSERT INTO review(analysis_id,cik,cutoff,reviewed_at,thesis_state,alert_level,alert_label,alert_cause) "
            "VALUES(?,?,?,?,'rota',3,'Alerta de salida','tesis')", (aids["ZFB", MID], ciks["ZFB"], cut, cut),
        )
        conn.execute(
            "INSERT INTO rule(analysis_id,cik,kind,metric,operator,threshold,periods,description,created_at,deadline) "
            "VALUES(?,?,'confirm','revenue_ttm','>=',1000,1,'Hito ficticio de ventas',?,?)",
            (aids["ZFA", MID], ciks["ZFA"], start, (today + timedelta(days=3)).isoformat()),
        )
        conn.execute(
            "INSERT INTO calendar_event(cik,ticker,event_type,event_date,status,title,dedup_key,updated_at) "
            "VALUES(?, 'ZFA', 'earnings', ?, 'confirmed', 'Resultados ficticios de ZFA', 'earn-zfa', ?)",
            (ciks["ZFA"], (today + timedelta(days=2)).isoformat(), cut),
        )
        conn.execute(
            "INSERT INTO company_news(cik,ticker,published_at,source,headline,summary,url,category,dedup_key,fetched_at) "
            "VALUES(?, 'ZFA', ?, 'Prueba', 'Una noticia para ZFA', '', '', '', 'news-zfa', ?)",
            (ciks["ZFA"], cut, cut),
        )
        user_settings.save(conn, {"deep_llm_mode": "skill", "cash_eur": "10000"})
        state.sync_all_states(conn, as_of=cut)
    cache = data / "cache" / "portfolio"
    cache.mkdir(parents=True, exist_ok=True)
    for ticker in (*ciks, "ZFX", "SPY"):
        price = 140 if ticker == "ZFD" else 100
        pd.DataFrame([(d, price, price, 0, 0) for d in dates],
                     columns=["date", "close", "adj_close", "dividends", "splits"]).to_csv(
            cache / f"{ticker}_market.csv", index=False,
        )
    pd.DataFrame([(d, 1.1) for d in dates], columns=["date", "rate"]).to_csv(cache / "fx_EURUSD.csv", index=False)
    return dates, aids


def insert_macro(conn, cutoff, level, weights):
    from src.fetch.sessions import add_sessions, last_closed_session, session_on_or_before

    day = session_on_or_before(min(date.fromisoformat(cutoff), last_closed_session()))
    credit_day = add_sessions(day, -1).isoformat()
    series = {key: [(day.isoformat(), price)] for key, price in {
        "vix": (18, 24, 30, 45)[level], "vix3m": 25, "spy": 500, "iwm": 210, "qqq": 450,
    }.items()}
    series.update(hy_oas=[(credit_day, 3.2)], ccc_oas=[(credit_day, 7.0)])
    payload = evaluate_macro(series, cutoff, internal={})
    assert payload["complete"]
    contract = payload["technical_contract"]
    assert contract["alert_level"] == level
    label = contract["alert_label"] or ""
    payload["allocation"]["suggested_weights"] = weights
    conn.execute(
        "INSERT INTO macro_snapshot(cutoff,alert_level,alert_label,payload_json,technical_contract_json,created_at) "
        "VALUES(?,?,?,?,?,?)", (cutoff, level, label, json.dumps(payload), json.dumps(contract), cutoff + "T13:00:00"),
    )
    conn.commit()


def test_synthetic_portfolio_logic(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    dates, aids = seed_portfolio(tmp_path)
    client = TestClient(create_app())
    portfolio = client.get("/portfolio").text
    assert all(ticker in portfolio for ticker in ("ZFA", "ZFB", "ZFC", "ZFX"))
    assert 'ZFD|VALUE_INVESTING' not in portfolio
    blocked = client.get("/company/ZFD?strategy=value_investing").text
    assert "Invertible" not in blocked and "Entrada habilitada" not in blocked
    assert "ZFA" in client.get("/watchlist").text
    assert "ZFA" in client.get("/company/ZFA?strategy=mid_large&tab=seguimiento").text
    assert "ZFA" in client.get("/technical?ticker=ZFA&strategy=value_investing").text
    assert client.get("/technical?ticker=ZFA&strategy=mid_large").status_code == 200
    broken = client.get("/technical?ticker=ZFB&strategy=mid_large").text
    assert "Promediar: NO" in broken and "Piramidar: NO" in broken
    assert "veto de entrada fast" in client.get("/deep/" + str(aids["ZFF", SMALL])).text.lower()
    allocate = client.get("/allocate?amount=1000").text
    assert "Veto de entrada FAST" in allocate and "Tesis en estado «rota»" in allocate
    assert "Revisar DEEP con LLM" in client.get(f"/deep/{aids['ZFE', SMALL]}").text
    assert "faltan escenarios de valoración utilizables" in client.get(f"/deep/{aids['ZFE', SMALL]}").text
    calendar = client.get("/api/calendar/events")
    assert calendar.text.count("Resultados ficticios de ZFA") == 1
    assert client.get("/news").text.count("Una noticia para ZFA") == 1
    with connect(tmp_path / "federales.db") as conn:
        key, answer = llm.ask(conn, "lectura:prueba", "Extrae el hecho", "Ventas: 10")
        assert answer is None and (llm.queue_dir() / f"{key}.request.json").is_file()
        (llm.queue_dir() / f"{key}.response.json").write_text('{"ventas":10}', encoding="utf-8")
        assert llm.ask(conn, "lectura:prueba", "Extrae el hecho", "Ventas: 10") == (key, {"ventas": 10})
        assert not (llm.queue_dir() / f"{key}.request.json").exists()
        user_settings.save(conn, {"deep_llm_mode": "none"})
        assert "Revisar DEEP con LLM" not in client.get(f"/deep/{aids['ZFE', SMALL]}").text

        stable = {VALUE: 0.4, MID: 0.4, SMALL: 0.2}
        tense = {VALUE: 0.5, MID: 0.35, SMALL: 0.15}
        insert_macro(conn, dates[0], 0, stable)
        insert_macro(conn, dates[1], 2, tense)
        assert "Aviso Macro «Tensión»" in client.get("/macro").text
        assert "subió su peso orientativo" in client.get("/").text
        assert "34 / 33 / 33" in client.get("/allocate?amount=1000").text
        insert_macro(conn, dates[2], 2, stable)

        def suggested():
            from src.monitoring.maintenance import fast_refresh_recommendation
            return {s["strategy_id"] for s in fast_refresh_recommendation(conn, as_of=dates[-1])["strategies"]
                    if any("subió su peso" in r for r in s["reasons"])}

        assert suggested() == {VALUE}
        conn.execute("UPDATE fast_run SET data_cutoff=?, imported_at=? WHERE strategy_id=?",
                     (dates[2], dates[2] + "T14:00:00", VALUE))
        conn.commit()
        assert suggested() == set()
        insert_macro(conn, dates[3], 0, {VALUE: 0.4, MID: 0.45, SMALL: 0.15})
        assert suggested() == {MID}
        insert_macro(conn, dates[4], 1, {VALUE: 0.4, MID: 0.45, SMALL: 0.15})
        assert suggested() == set()
