"""Deterministic behavioral tests for Phase 5: Investment Journal, post-sale vs S&P 500
and New Money Assistant (zero network, zero repo writes)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.db import connect
from src.portfolio import allocator, journal, metrics, store
from src.screening.config.settings import settings
from src.technical import config as tech_cfg, profile as tech_profile


def _seed_companies(conn):
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000910521','DECK','Deckers Outdoor','3140','NoDur')")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0001018840','ANF','Abercrombie & Fitch','5651','Shops')")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0001056288','FHI','Federated Hermes','6282','Money')")
    conn.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES ('0000789019','MSFT','Microsoft Corp','7372','BusEq')")
    conn.commit()


def _seed_deep(
    conn,
    cik="0000910521",
    ticker="DECK",
    strategy_id="VALUE_INVESTING",
    cutoff="2026-01-10",
    price=100.0,
    base_low=115.0,
    weighted_val=125.0,
    weighted_ret=0.13,
    headline="Empresa con marca sólida y caja neta.",
):
    fr_id = conn.execute(
        "INSERT INTO fast_run (run_dir, strategy_id, strategy_version, data_cutoff) VALUES (?,?,?,?)",
        (f"r_{cik}_{strategy_id}_{cutoff}", strategy_id, "2.2.0", cutoff),
    ).lastrowid
    aid = conn.execute(
        "INSERT INTO analysis (cik, fast_run_id, strategy_id, cutoff, stage, deep_config_version, inputs_key, price, created_at) "
        "VALUES (?,?,?,?,'done','3.0.0',?,?,?)",
        (cik, fr_id, strategy_id, cutoff, f"k_{cik}_{strategy_id}_{cutoff}_{price}", price, f"{cutoff}T10:00:00"),
    ).lastrowid
    conn.execute("INSERT INTO deep_selection VALUES (?,?,?,?,?,?,?)", (fr_id, cik, 1, 91.0, 90.0, 90.6, "auto"))
    conn.execute("INSERT INTO signal VALUES (?,?,?,?,?,?)", (aid, "net_debt", -100.0, cutoff, "net debt", None))
    conn.execute("INSERT INTO scenario VALUES (?,?,?,?,?,?,?,?)", (aid, "bear", 0.25, "fixed", 75.0, 82.0, 88.0, 0.08))
    conn.execute("INSERT INTO scenario VALUES (?,?,?,?,?,?,?,?)", (aid, "base", 0.50, "fixed", base_low, base_low + 15.0, base_low + 30.0, weighted_ret))
    conn.execute("INSERT INTO scenario VALUES (?,?,?,?,?,?,?,?)", (aid, "bull", 0.25, "fixed", base_low + 40.0, base_low + 55.0, base_low + 70.0, 0.18))
    conn.execute("INSERT INTO narrative VALUES (?,?,?,?,?,?,?)", (aid, "headline", headline, headline, "positivo", "k", 1))
    conn.execute(
        "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, deadline, source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (aid, cik, "confirm", "revenue_ttm", ">=", 5e9, 1, "Ingresos TTM >= 5.000 M$", cutoff, "2027-06-30", "python"),
    )
    conn.execute(
        "INSERT INTO rule (analysis_id, cik, kind, metric, operator, threshold, periods, description, created_at, source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (aid, cik, "invalidation", "fcf_after_sbc_margin_ttm", "<", 0.10, 2, "Margen FCF-SBC < 10 %", cutoff, "thesis"),
    )
    numbers = {
        "base": {"revenue": 1000.0, "margin": 0.15, "shares": 10.0, "as_of": "2025-12-31", "price": price},
        "policy": {"discount_rate": 0.09, "terminal_growth": 0.025},
        "scenarios": {
            "bear": {"revenue_growth": 0.02, "fcf_margin": 0.13},
            "base": {"revenue_growth": 0.08, "fcf_margin": 0.16},
            "bull": {"revenue_growth": 0.14, "fcf_margin": 0.19},
        },
        "comparison": {"weighted_value": weighted_val},
        "weighted_return": weighted_ret,
    }
    conn.execute("INSERT INTO result VALUES (?,?,?)", (aid, "numbers", json.dumps(numbers)))
    conn.commit()
    return aid


def _seed_tech_plan(conn, cik, ticker, strategy_id, analysis_id, price=95.0, cutoff="2026-06-01"):
    rng = np.random.default_rng(12)
    dates = pd.bdate_range(end=cutoff, periods=300)
    closes = price * np.exp(np.cumsum(0.0002 + 0.01 * rng.standard_normal(300)))
    closes = closes * (price / closes[-1])
    stock = pd.DataFrame({
        "datetime": dates, "open": closes * 0.998, "high": closes * 1.008,
        "low": closes * 0.992, "close": closes, "volume": np.full(300, 1_000_000.0),
    })
    spy = pd.DataFrame({
        "datetime": dates, "open": np.linspace(450, 520, 300), "high": np.linspace(452, 522, 300),
        "low": np.linspace(448, 518, 300), "close": np.linspace(450, 520, 300), "volume": np.full(300, 50_000_000.0),
    })
    prof = tech_profile.build_technical_profile(ticker, stock, spy, cutoff, cfg=tech_cfg.load())
    prof["extension"]["extension_status"] = "NORMAL"
    prof["regime"]["value"] = "UPTREND"
    prof["nearest_support_zones"] = [
        {"lower_bound": round(price * 0.88, 2), "upper_bound": round(price * 0.92, 2), "center": round(price * 0.90, 2), "strength": "STRONG"},
    ]
    conn.execute(
        "INSERT OR REPLACE INTO technical_plan "
        "(cik, strategy_id, ticker, analysis_id, cutoff, config_version, price, max_acceptable_price, "
        "plan_status, regime, extension, technical_reliability, allow_average_down, allow_pyramiding, "
        "thesis_state, alert_level, macro_alert_level, profile_json, plan_json, created_at) "
        "VALUES (?,?,?,?,?,'1.0.0',?,?, 'ENTER_INITIAL','UPTREND','NORMAL','HIGH',1,0,'intacta',0,0, ?, '{}', ?)",
        (cik, strategy_id, ticker, analysis_id, cutoff, price, price * 1.2, json.dumps(prof), f"{cutoff}T10:00:00"),
    )
    conn.commit()


def _mk_df(rows):
    return pd.DataFrame(rows, columns=["date", "close", "adj_close", "dividends", "splits"])


def _fx_df(rows):
    return pd.DataFrame(rows, columns=["date", "rate"])


def test_buy_freezes_immutable_deep_snapshot_and_supports_non_deep(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = connect(tmp_path / "t.db")
    _seed_companies(conn)
    aid1 = _seed_deep(
        conn, cik="0000910521", ticker="DECK", strategy_id="VALUE_INVESTING",
        cutoff="2026-01-10", price=100.0, base_low=115.0, weighted_val=125.0,
        headline="Tesis original de enero con caja neta.",
    )

    # Buy DECK -> freezes snapshot automatically
    res = store.record_trade(
        conn, "DECK", "BUY", "2026-01-15", shares=10, price_usd=95.0,
        strategy_id="VALUE_INVESTING", fx_eurusd=1.10, notes="Tramo 1 en soporte",
    )
    snap = res["snapshot"]
    assert snap is not None
    assert snap["has_deep"] == 1
    assert snap["analysis_id"] == aid1
    assert snap["thesis_headline"] == "Tesis original de enero con caja neta."
    assert snap["entry_price_usd"] == pytest.approx(95.0)
    assert snap["max_acceptable_price_usd"] == pytest.approx(115.0)
    assert snap["weighted_value_usd"] == pytest.approx(125.0)
    assert snap["expected_return_at_entry"] is not None
    assert len(snap["milestones"]) == 2  # 1 confirm + 1 invalidation

    # Months later: a brand-new DEEP analysis replaces the active one with totally different headline & value
    _seed_deep(
        conn, cik="0000910521", ticker="DECK", strategy_id="VALUE_INVESTING",
        cutoff="2026-07-10", price=140.0, base_low=160.0, weighted_val=175.0,
        headline="Tesis revisada de julio completamente distinta.",
    )
    # Original frozen snapshot MUST remain 100% immutable
    orig = conn.execute("SELECT * FROM journal_trade_snapshot WHERE trade_id=?", (res["trade"]["id"],)).fetchone()
    assert orig["analysis_id"] == aid1
    assert orig["thesis_headline"] == "Tesis original de enero con caja neta."
    assert orig["weighted_value_usd"] == pytest.approx(125.0)

    # Non-DEEP company (MSFT) also records cleanly in journal without errors
    res_nd = store.record_trade(
        conn, "MSFT", "BUY", "2026-02-01", shares=5, price_usd=400.0,
        strategy_id="UNASSIGNED", fx_eurusd=1.08,
    )
    assert res_nd["snapshot"]["has_deep"] == 0
    assert res_nd["snapshot"]["entry_price_usd"] == pytest.approx(400.0)

    # Personal notes add + timeline + archive (no physical delete)
    n = journal.add_note(conn, "DECK", "Resultados sólidos en canal directo.", note_date="2026-03-01", tag="resultados")
    tl = journal.build_company_timeline(conn, "0000910521")
    kinds = {e["kind"] for e in tl}
    assert {"deep_analysis", "trade_buy", "note"}.issubset(kinds)
    journal.archive_note(conn, n["id"])
    assert len(journal.list_notes(conn, cik="0000910521")) == 0
    assert len(journal.list_notes(conn, cik="0000910521", include_archived=True)) == 1


def test_sell_exit_reason_validation_and_post_sale_vs_sp500_lessons(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = connect(tmp_path / "t.db")
    _seed_companies(conn)

    # Open 2 positions and close them at different times
    store.record_trade(conn, "DECK", "BUY", "2025-01-02", shares=10, price_usd=100.0, strategy_id="VALUE_INVESTING", fx_eurusd=1.05)
    # Missing exit reason rejected when require_exit_reason=True
    with pytest.raises(ValueError, match="motivo de salida"):
        store.record_trade(
            conn, "DECK", "SELL", "2025-06-01", shares=10, price_usd=130.0,
            fx_eurusd=1.05, exit_reason="", require_exit_reason=True,
        )
    # Valid exit reason closes DECK on 2025-06-01 (+30% realized)
    store.record_trade(
        conn, "DECK", "SELL", "2025-06-01", shares=10, price_usd=130.0,
        fx_eurusd=1.05, exit_reason="precio_sobre_valor", require_exit_reason=True,
    )

    # ANF bought & closed on 2026-01-01 (only ~7 months elapsed by 2026-08-15 -> 6m ready, 12m pending)
    store.record_trade(conn, "ANF", "BUY", "2025-09-01", shares=10, price_usd=100.0, strategy_id="VALUE_INVESTING", fx_eurusd=1.05)
    store.record_trade(
        conn, "ANF", "SELL", "2026-01-01", shares=10, price_usd=110.0,
        fx_eurusd=1.05, exit_reason="rebalanceo_peso", require_exit_reason=True,
    )

    # After 2025-06-01: DECK drops from $130 to $104 (-20%) while SPY rises 500 -> 550 (+10%) => timely exit!
    # After 2026-01-01: ANF rises from $110 to $143 (+30%) while SPY rises 540 -> 567 (+5%) => early exit!
    mkt = {
        "DECK": _mk_df([
            ("2025-01-02", 100.0, 100.0, 0.0, 0.0),
            ("2025-06-01", 130.0, 130.0, 0.0, 0.0),
            ("2025-12-01", 110.0, 110.0, 0.0, 0.0),  # +6m: -15.4%
            ("2026-06-02", 104.0, 104.0, 0.0, 0.0),  # +12m: -20.0%
            ("2026-08-15", 100.0, 100.0, 0.0, 0.0),
        ]),
        "ANF": _mk_df([
            ("2025-09-01", 100.0, 100.0, 0.0, 0.0),
            ("2026-01-01", 110.0, 110.0, 0.0, 0.0),
            ("2026-07-03", 143.0, 143.0, 0.0, 0.0),  # +6m: +30.0%
            ("2026-08-15", 148.0, 148.0, 0.0, 0.0),
        ]),
        "SPY": _mk_df([
            ("2025-01-02", 480.0, 480.0, 0.0, 0.0),
            ("2025-06-01", 500.0, 500.0, 0.0, 0.0),
            ("2025-12-01", 530.0, 530.0, 0.0, 0.0),
            ("2026-01-01", 540.0, 540.0, 0.0, 0.0),
            ("2026-06-02", 550.0, 550.0, 0.0, 0.0),  # +10.0% vs 2025-06-01
            ("2026-07-03", 567.0, 567.0, 0.0, 0.0),  # +5.0% vs 2026-01-01
            ("2026-08-15", 570.0, 570.0, 0.0, 0.0),
        ]),
    }
    fx = _fx_df([("2025-01-02", 1.05), ("2026-08-15", 1.05)])

    pf = metrics.evaluate_portfolio(conn, mkt, fx, mkt["SPY"], "2026-08-15")
    ev = journal.evaluate_closed_positions(conn, pf, mkt, mkt["SPY"], "2026-08-15")
    by_tk = {p["ticker"]: p for p in ev["positions"]}

    assert by_tk["DECK"]["exit_reason_id"] == "precio_sobre_valor"
    assert by_tk["DECK"]["post_12m"]["ready"] is True
    assert by_tk["DECK"]["post_12m"]["stock_return"] == pytest.approx(-0.20, abs=0.005)
    assert by_tk["DECK"]["post_12m"]["spy_return"] == pytest.approx(0.10, abs=0.005)
    assert by_tk["DECK"]["post_12m"]["excess_vs_spy"] == pytest.approx(-0.30, abs=0.005)
    assert by_tk["DECK"]["outcome"]["code"] == "timely"

    assert by_tk["ANF"]["post_6m"]["ready"] is True
    assert by_tk["ANF"]["post_12m"]["ready"] is False
    assert by_tk["ANF"]["post_6m"]["excess_vs_spy"] == pytest.approx(0.25, abs=0.005)
    assert by_tk["ANF"]["outcome"]["code"] == "early"

    assert len(ev["by_reason"]) == 2
    assert len(ev["by_strategy"]) == 1
    assert ev["by_strategy"][0]["timely_count"] == 1
    assert ev["by_strategy"][0]["early_count"] == 1


def test_new_money_assistant_edge_cases_multistrategy_and_stressed_macro(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = connect(tmp_path / "t.db")
    _seed_companies(conn)

    # Seed DECK in TWO strategies + FHI in Value + ANF above ceiling
    aid_deck_v = _seed_deep(conn, "0000910521", "DECK", "VALUE_INVESTING", "2026-05-01", price=90.0, base_low=115.0, weighted_val=125.0, weighted_ret=0.14)
    aid_deck_g = _seed_deep(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", "2026-05-01", price=90.0, base_low=120.0, weighted_val=130.0, weighted_ret=0.16)
    aid_fhi = _seed_deep(conn, "0001056288", "FHI", "VALUE_INVESTING", "2026-05-01", price=55.0, base_low=70.0, weighted_val=75.0, weighted_ret=0.11)
    aid_anf = _seed_deep(conn, "0001018840", "ANF", "VALUE_INVESTING", "2026-05-01", price=140.0, base_low=120.0, weighted_val=125.0, weighted_ret=0.08)

    _seed_tech_plan(conn, "0000910521", "DECK", "VALUE_INVESTING", aid_deck_v, price=90.0, cutoff="2026-06-01")
    _seed_tech_plan(conn, "0000910521", "DECK", "MID_LARGE_COMPOUNDER", aid_deck_g, price=90.0, cutoff="2026-06-01")
    _seed_tech_plan(conn, "0001056288", "FHI", "VALUE_INVESTING", aid_fhi, price=55.0, cutoff="2026-06-01")
    _seed_tech_plan(conn, "0001018840", "ANF", "VALUE_INVESTING", aid_anf, price=140.0, cutoff="2026-06-01")

    store.add_to_watchlist(conn, "DECK", "VALUE_INVESTING")
    store.add_to_watchlist(conn, "DECK", "MID_LARGE_COMPOUNDER")
    store.add_to_watchlist(conn, "FHI", "VALUE_INVESTING")
    store.add_to_watchlist(conn, "ANF", "VALUE_INVESTING")

    mkt = {
        "DECK": _mk_df([("2026-05-01", 90.0, 90.0, 0.0, 0.0), ("2026-06-01", 90.0, 90.0, 0.0, 0.0)]),
        "FHI": _mk_df([("2026-05-01", 55.0, 55.0, 0.0, 0.0), ("2026-06-01", 55.0, 55.0, 0.0, 0.0)]),
        "ANF": _mk_df([("2026-05-01", 140.0, 140.0, 0.0, 0.0), ("2026-06-01", 140.0, 140.0, 0.0, 0.0)]),
        "SPY": _mk_df([("2026-05-01", 520.0, 520.0, 0.0, 0.0), ("2026-06-01", 510.0, 510.0, 0.0, 0.0)]),
    }
    fx = _fx_df([("2026-05-01", 1.10), ("2026-06-01", 1.10)])
    stressed_macro = {
        "cutoff": "2026-06-01",
        "rates": {"level": "altos", "us10y": {"value": 4.8}, "us10y_real": {"value": 2.4}},
        "credit": {"state": "normal", "sharp_widening": True, "hy_oas": {"value": 4.1}},
        "tactical": {"vix_state": "cautela", "vix": {"value": 25.0}, "spy_state": "correccion", "spy_drawdown_52w": -0.11, "alert_level": 2, "alert_label": "Tensión", "note": "Tensión en el mercado."},
        "allocation": {"suggested_weights": {"VALUE_INVESTING": 0.48, "MID_LARGE_COMPOUNDER": 0.35, "SMALL_CAP_ASYMMETRY": 0.17}, "reasons": []},
        "technical_contract": {"vix": 25.0, "vix_state": "cautela", "vix_backwardation": False, "spy_above_sma200": True, "spy_drawdown_52w": -0.11, "credit_state": "normal", "hy_sharp_widening": True, "alert_level": 2, "alert_label": "Tensión", "stressed_tranches": True},
    }

    # Case 1: Empty portfolio + stressed macro -> 34/33/33 tranches, ordered by expected return, ANF excluded above ceiling
    pf0 = metrics.evaluate_portfolio(conn, mkt, fx, mkt["SPY"], "2026-06-01")
    wl0 = metrics.evaluate_watchlist(conn, mkt, fx, "2026-06-01")
    res0 = allocator.evaluate_new_money(conn, 2000.0, "EUR", pf0, wl0, mkt, stressed_macro, as_of="2026-06-01")

    assert res0["portfolio_context"]["is_empty"] is True
    assert res0["macro"]["is_stressed"] is True
    assert "porcentaje óptimo de liquidez" in res0["macro"]["cash_honesty_note"]
    assert res0["macro"]["tranche_scheme_pct"] == [0.34, 0.33, 0.33]
    assert len(res0["eligible"]) == 3  # DECK (2 strats) + FHI
    # Ordered strictly by expected annual return descending
    rets = [e["expected_return"] for e in res0["eligible"]]
    assert rets == sorted(rets, reverse=True)
    # Stressed tranche 1 = 34% of 2,000 EUR = 680 EUR
    assert res0["eligible"][0]["immediate_tranche_eur"] == pytest.approx(680.0, abs=1.0)
    # ANF excluded cleanly for being above ceiling
    assert any(ex["ticker"] == "ANF" and "encima del techo" in ex["reason"] for ex in res0["excluded"])

    # Case 2: Open DECK in Portfolio under VALUE_INVESTING with custom 25% target weight,
    # and add an unresolved monitoring trigger on FHI ("A la espera de revisión DEEP")
    store.record_trade(conn, "DECK", "BUY", "2026-05-15", shares=10, price_usd=90.0, strategy_id="VALUE_INVESTING", fx_eurusd=1.10, target_weight=0.25)
    store.record_trade(conn, "MSFT", "BUY", "2026-05-15", shares=20, price_usd=400.0, strategy_id="UNASSIGNED", fx_eurusd=1.10)
    mkt["MSFT"] = _mk_df([("2026-05-15", 400.0, 400.0, 0.0, 0.0), ("2026-06-01", 400.0, 400.0, 0.0, 0.0)])

    conn.execute(
        "INSERT INTO monitoring_event (cik, strategy_id, ticker, event_type, severity, source, event_date, detected_at, dedup_key, title, detail, recommends_deep, status) "
        "VALUES ('0001056288','VALUE_INVESTING','FHI','sec_8k_leadership','trigger','sec','2026-05-29','2026-05-29','trig_fhi','FHI: relevo de CEO','8-K 5.02',1,'unread')"
    )
    conn.commit()

    pf1 = metrics.evaluate_portfolio(conn, mkt, fx, mkt["SPY"], "2026-06-01")
    wl1 = metrics.evaluate_watchlist(conn, mkt, fx, "2026-06-01")
    res1 = allocator.evaluate_new_money(conn, 1000.0, "EUR", pf1, wl1, mkt, stressed_macro, as_of="2026-06-01")

    # DECK VALUE_INVESTING is eligible as Portfolio add-on (custom 25% target weight respected!)
    elig_pairs = [(e["ticker"], e["strategy_id"], e["source"]) for e in res1["eligible"]]
    assert elig_pairs == [("DECK", "VALUE_INVESTING", "portfolio")]
    deck_e = res1["eligible"][0]
    assert deck_e["target_position_weight"] == pytest.approx(0.25)
    assert deck_e["is_custom_target_weight"] is True
    assert deck_e["current_portfolio_weight"] < 0.12
    assert deck_e["current_fill_pct"] == pytest.approx(deck_e["current_portfolio_weight"] / 0.25, abs=0.01)

    # DECK MID_LARGE_COMPOUNDER excluded due to single-strategy-per-position rule
    assert any(ex["ticker"] == "DECK" and ex["strategy_id"] == "MID_LARGE_COMPOUNDER" and "una única estrategia" in ex["reason"] for ex in res1["excluded"])
    # FHI excluded due to unresolved trigger ("A la espera de revisión DEEP")
    assert any(ex["ticker"] == "FHI" and "A la espera de revisión DEEP" in ex["reason"] for ex in res1["excluded"])
    # MSFT excluded cleanly for lacking DEEP thesis
    assert any(ex["ticker"] == "MSFT" and "Sin tesis DEEP" in ex["reason"] for ex in res1["excluded"])


def test_target_weight_room_counts_the_declared_cash():
    # 10.000 € in shares (1.000 € in the company) and 10.000 € cash: 12 % of 20.000 € = 2.400 € -> 1.400 € more
    assert allocator._max_amount_for_target_weight(1000.0, 10000.0, 10000.0, 0.12) == 1400.0
    # Without cash the new money makes the capital grow: (1.000 + x) / (10.000 + x) = 12 %
    assert allocator._max_amount_for_target_weight(1000.0, 10000.0, 0.0, 0.12) == pytest.approx(227.27, abs=0.01)
    assert allocator._capital_after(10000.0, 10000.0, 3000.0) == 20000.0      # paid from the cash
    assert allocator._capital_after(10000.0, 1000.0, 3000.0) == 13000.0       # 2.000 € of new money


def test_entry_snapshot_undoes_a_split_between_deep_and_the_purchase(tmp_path, monkeypatch):
    """A 4:1 split of the unified registry between the DEEP cutoff and the purchase: buying at 25 $ is
    buying at 100 $ on the DEEP share basis (the journal used to read only the corporate_split table)."""
    from src.financials import splits as splits_reg

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    conn = connect(tmp_path / "t.db")
    _seed_companies(conn)
    _seed_deep(conn, cik="0000910521", ticker="DECK", strategy_id="VALUE_INVESTING", cutoff="2026-01-10", price=100.0)
    plain = store.record_trade(conn, "DECK", "BUY", "2026-01-11", shares=1, price_usd=100.0,
                               strategy_id="VALUE_INVESTING", fx_eurusd=1.10)["snapshot"]["expected_return_at_entry"]
    monkeypatch.setattr(splits_reg, "portfolio_events",
                        lambda cik, after="", up_to="", path=None: [{"effective_date": "2026-01-12", "ratio": 4.0}]
                        if cik == "0000910521" else [])
    after_split = store.record_trade(conn, "DECK", "BUY", "2026-01-15", shares=4, price_usd=25.0,
                                     strategy_id="VALUE_INVESTING", fx_eurusd=1.10)["snapshot"]["expected_return_at_entry"]
    assert plain is not None
    assert after_split == pytest.approx(plain, abs=1e-6)


def test_watchlist_live_cutoff_ceiling_and_missing_plan(tmp_path):
    conn = connect(tmp_path / "wl.db")
    _seed_companies(conn)
    cik, sid = "0000910521", "VALUE_INVESTING"
    aid = _seed_deep(conn, cutoff="2026-05-01")
    _seed_tech_plan(conn, cik, "DECK", sid, aid, cutoff="2026-06-02")
    store.add_to_watchlist(conn, "DECK", sid, target_price=150)
    market = {"DECK": _mk_df([("2026-06-01", 90, 90, 0, 0)])}
    fx = _fx_df([("2026-06-01", 1.1)])
    cut = "2026-06-01"
    pf = metrics.evaluate_portfolio(conn, market, fx, None, cut)
    wl = metrics.evaluate_watchlist(conn, market, fx, cut)
    item = wl["active"][0]
    assert item["effective_ceiling"] == 115 and item["tech_status"] is None
    assert not allocator.recompute_live_technical_plan(conn, cik, sid, cut, 90)["available"]
    res = allocator.evaluate_new_money(conn, 1000, "EUR", pf, wl, market, {}, as_of=cut)
    assert res["eligible"][0]["immediate_tranche_eur"] == 0
    conn.execute("UPDATE watchlist_item SET target_price=85")
    assert metrics.evaluate_watchlist(conn, market, fx, cut)["active"][0]["zone"] == "above_ceiling"
    _seed_deep(conn, cutoff="2026-06-03", base_low=80)
    assert not allocator.recompute_live_technical_plan(conn, cik, sid, "2026-06-04", 90)["available"]
    assert allocator.recompute_live_technical_plan(conn, cik, sid, "2026-06-02", 90)["analysis_id"] == aid
    from src.technical.bridge import list_deep_targets

    conn.execute("UPDATE fast_run SET is_control=1 WHERE data_cutoff='2026-06-03'")
    assert [row["id"] for row in list_deep_targets(conn, "2026-06-04")] == [aid]


def test_new_money_uses_the_available_support_tranche_not_the_filled_initial(tmp_path):
    conn = connect(tmp_path / "pf.db")
    _seed_companies(conn)
    sid = "VALUE_INVESTING"
    aid = _seed_deep(conn, cutoff="2026-05-01")
    _seed_tech_plan(conn, "0000910521", "DECK", sid, aid, price=100)
    for symbol, shares, px, strategy in [("DECK", 10, 90, sid), ("MSFT", 20, 400, "UNASSIGNED")]:
        store.record_trade(conn, symbol, "BUY", "2026-05-15", shares=shares, price_usd=px,
                           strategy_id=strategy, fx_eurusd=1.1, target_weight=0.25)
    cut = "2026-06-01"
    mkt = {t: _mk_df([(cut, p, p, 0, 0)]) for t,p in [("DECK", 90), ("MSFT", 400)]}
    fx = _fx_df([(cut, 1.1)])
    pf = metrics.evaluate_portfolio(conn, mkt, fx, None, cut)
    opt = allocator.evaluate_new_money(conn, 5000, "EUR", pf, {}, mkt, {}, as_of=cut)["eligible"][0]
    assert opt["readiness"] == "ready"
    assert 0 < opt["immediate_tranche_eur"] <= opt["max_fit_target_eur"]


def test_live_expiry_uses_current_capacity_event_and_thesis(tmp_path):
    from src.monitoring.triggers import _check_technical_entry_levels
    conn = connect(tmp_path / "live.db")
    _seed_companies(conn)
    cik, sid = "0000910521", "MID_LARGE_COMPOUNDER"
    aid = _seed_deep(conn, strategy_id=sid, cutoff="2026-05-01")
    _seed_tech_plan(conn, cik, "DECK", sid, aid, price=95)
    store.record_trade(conn, "DECK", "BUY", "2026-06-01", shares=10, price_usd=95,
                       strategy_id=sid, fx_eurusd=1.1, target_weight=0.25)

    def plan(day, fill=0.5):
        return allocator.recompute_live_technical_plan(conn, cik, sid, day, 100, fill * .25, .25, {})["plan"]

    def alerts(day, fill=0.5):
        return _check_technical_entry_levels(conn, cik, "DECK", sid, aid, 100, day, position_pct=fill)

    cut = "2026-06-29"
    assert plan("2026-06-28")["plan_status"] == "MONITOR_ONLY"
    assert plan(cut)["plan_status"] == "ENTER_PARTIAL"
    assert alerts(cut)[0]["payload"]["allocation_pct_of_target"] == .5
    assert alerts(cut, 1) == [] and alerts("2026-07-14") == []
    conn.execute("INSERT INTO calendar_event(cik,ticker,event_type,event_date,title,dedup_key,updated_at) "
                 "VALUES ('0000910521','DECK','earnings','2026-07-01','Results','release','2026-06-25')")
    assert plan(cut)["plan_status"] == "PAUSE_FOR_EVENT" and alerts(cut) == []
    conn.execute("INSERT INTO monitoring_event (cik,strategy_id,ticker,event_type,severity,source,event_date,"
                 "detected_at,dedup_key,title,detail,recommends_deep,status) VALUES "
                 "(?,?,'DECK','sec_8k_leadership','trigger','sec','2026-06-30','2026-06-30','x','CEO','8-K',1,'unread')",
                 (cik,sid))
    assert plan(cut)["plan_status"] == "PAUSE_FOR_EVENT"
    assert plan("2026-07-02")["plan_status"] == "REQUIRE_FUNDAMENTAL_REVIEW"
    assert alerts("2026-07-02") == []


def test_panic_deadline_earnings_and_invalidation_agree_across_views(tmp_path):
    from src.monitoring.triggers import _check_technical_entry_levels

    conn = connect(tmp_path / "panic.db")
    _seed_companies(conn)
    cik, sid, cut = "0000910521", "MID_LARGE_COMPOUNDER", "2026-06-29"
    aid = _seed_deep(conn, strategy_id=sid, cutoff="2026-05-01")
    _seed_tech_plan(conn, cik, "DECK", sid, aid, price=110)
    for symbol, shares, px, strategy in [("DECK", 10, 110, sid), ("MSFT", 20, 400, "UNASSIGNED")]:
        store.record_trade(conn, symbol, "BUY", "2026-06-01", shares=shares, price_usd=px,
                           strategy_id=strategy, fx_eurusd=1.1, target_weight=.25)
    contract = {"vix": 40, "alert_level": 3, "alert_label": "Pánico", "stressed_tranches": True}
    conn.execute("INSERT INTO macro_snapshot(cutoff,payload_json,technical_contract_json,created_at) "
                 "VALUES (?, '{}', ?, ?)", (cut, json.dumps(contract), cut))
    market = {t: _mk_df([(cut, p, p, 0, 0)]) for t, p in [("DECK", 95), ("MSFT", 400)]}
    fx = _fx_df([(cut, 1.1)])

    def observe():
        pf = metrics.evaluate_portfolio(conn, market, fx, None, cut)
        weight = next(p["weight"] for p in pf["open_positions"] if p["ticker"] == "DECK")
        plan = allocator.recompute_live_technical_plan(conn, cik, sid, cut, 95, weight, .25)["plan"]
        alerts = _check_technical_entry_levels(conn, cik, "DECK", sid, aid, 95, cut, position_pct=weight/.25)
        money = allocator.evaluate_new_money(conn, 2500, "EUR", pf, {}, market, None, as_of=cut)
        assert money["macro"]["is_stressed"] and plan["stressed_regime"]
        return plan["plan_status"], alerts, money["eligible"]

    status, alerts, options = observe()
    assert status == "ENTER_PARTIAL" and alerts and options[0]["immediate_tranche_eur"] > 0
    conn.execute("INSERT INTO calendar_event(cik,ticker,event_type,event_date,title,dedup_key,updated_at) "
                 "VALUES ('0000910521','DECK','earnings','2026-07-01','Results','release','2026-06-25')")
    status, alerts, options = observe()
    assert status == "PAUSE_FOR_EVENT" and not alerts and options[0]["immediate_tranche_eur"] == 0
    conn.execute("INSERT INTO monitoring_event (cik,strategy_id,ticker,event_type,severity,source,event_date,"
                 "detected_at,dedup_key,title,detail,recommends_deep,status) VALUES "
                 "(?,?,'DECK','sec_8k_leadership','trigger','sec',?,?,'x','CEO','8-K',1,'unread')",
                 (cik, sid, cut, cut))
    assert observe() == ("REQUIRE_FUNDAMENTAL_REVIEW", [], [])


def test_new_money_never_takes_the_last_trade_price_as_a_market_price(tmp_path):
    conn = connect(tmp_path / "stale.db")
    _seed_companies(conn)
    sid = "VALUE_INVESTING"
    aid = _seed_deep(conn, cutoff="2026-05-01")
    _seed_tech_plan(conn, "0000910521", "DECK", sid, aid, price=100)
    store.record_trade(conn, "DECK", "BUY", "2026-05-15", shares=10, price_usd=90, strategy_id=sid, fx_eurusd=1.1)
    cut = "2026-06-01"
    pf = metrics.evaluate_portfolio(conn, {}, _fx_df([(cut, 1.1)]), None, cut)
    assert pf["open_positions"][0]["price_usd"] == 90 and pf["open_positions"][0]["price_date"] is None
    res = allocator.evaluate_new_money(conn, 1000, "EUR", pf, {}, {}, {}, as_of=cut)
    assert not res["eligible"]
    assert "Sin precio de mercado reciente" in res["excluded"][0]["reason"]


def test_post_sale_outcome_and_milestones_follow_the_language():
    from src.i18n import language_context

    lessons = {"timely_excess_max": -0.05, "timely_return_max": -0.10, "early_excess_min": 0.10,
               "early_return_min": 0.10, "early_return_no_benchmark_min": 0.20}
    ready = {"ready": True, "stock_return": 0.30, "excess_vs_spy": 0.20}
    with language_context("en"):
        assert journal._classify_exit_outcome(ready, {"ready": False}, ready, lessons)["label"] == "Early exit (6 mo)"
        assert journal._classify_exit_outcome({}, {}, {}, lessons)["label"] == "No post-sale data yet"
    with language_context("es"):
        assert journal._classify_exit_outcome(ready, {"ready": False}, ready, lessons)["label"] == "Salida prematura (6 m)"
