"""Currency of the commission, cash effect of dividends and sales, TWR vs post-sale dividends, wealth bridge
and the evaluation of every sale at 6 and 12 months."""
from __future__ import annotations

import pandas as pd
import pytest

from src import i18n, user_settings
from src.db import connect
from src.portfolio import journal, metrics, store
from src.screening.config.settings import settings


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    db = tmp_path / "federales.db"
    monkeypatch.setattr(user_settings, "db_path", lambda: db)
    user_settings.clear_caches()
    c = connect(db)
    for cik, tk, name in (("0000910521", "DECK", "Deckers Outdoor"), ("0001018840", "ANF", "Abercrombie & Fitch")):
        c.execute("INSERT INTO company (cik, ticker, name, sic, industry) VALUES (?,?,?,'3140','NoDur')", (cik, tk, name))
    c.commit()
    yield c
    c.close()
    user_settings.clear_caches()


def _df(rows):
    return pd.DataFrame(rows, columns=["date", "close", "adj_close", "dividends", "splits"])


def _cash(conn):
    user_settings.clear_caches()
    return float(user_settings.value("cash_eur"))


def test_old_usd_commission_keeps_its_currency_until_confirmed_in_euros(conn):
    conn.execute("INSERT INTO user_setting (key, value, updated_at) VALUES ('trades.default_commission_usd', '5.0', 'x')")
    conn.commit()
    user_settings.clear_caches()
    assert user_settings.legacy_commission_usd() == 5.0
    first = store.record_trade(conn, "DECK", "BUY", "2026-01-02", 1, 100, strategy_id="EXTERNAL", fx_eurusd=1.25)
    assert first["trade"]["commission_usd"] == 5.0                 # 5 USD, never 5 EUR × 1.25
    explicit = store.record_trade(conn, "DECK", "BUY", "2026-01-03", 1, 100, fx_eurusd=1.25, commission_usd=0.0)
    assert explicit["trade"]["commission_usd"] == 0.0              # an explicit zero wins
    # Saving the other preferences with the EUR default untouched is not a confirmation
    user_settings.save(conn, {"trades.default_commission_eur": 0.0, "cash_eur": 100.0})
    assert user_settings.legacy_commission_usd() == 5.0
    user_settings.confirm_commission_eur(conn, "4")
    assert user_settings.legacy_commission_usd() is None
    later = store.record_trade(conn, "DECK", "BUY", "2026-01-05", 1, 100, fx_eurusd=1.1)
    assert later["trade"]["commission_usd"] == pytest.approx(4.4)  # converted once, at the trade's rate
    kept = conn.execute("SELECT commission_usd FROM portfolio_trade WHERE id=?", (first["trade"]["id"],)).fetchone()[0]
    assert kept == 5.0                                             # history is never recalculated
    user_settings.confirm_commission_eur(conn, "0")
    assert store.record_trade(conn, "DECK", "BUY", "2026-01-06", 1, 100, fx_eurusd=1.1)["trade"]["commission_usd"] == 0.0


@pytest.mark.parametrize("raw, expected", [
    ("12", 12.0), ("12,5", 12.5), ("12.5", 12.5), ("1.234,56", 1234.56), ("1,234.56", 1234.56),
    ("0,125", 0.125), ("1.000.000", 1_000_000.0), ("1,2340", 1.234), (" 7 € ", 7.0),
])
def test_amounts_in_either_language(raw, expected):
    assert user_settings.parse_amount(raw, "X") == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["1,234", "12.500", "1.2.3", "abc", "", "1,23,4"])
def test_ambiguous_or_invalid_amounts_are_refused_with_both_readings(raw):
    with pytest.raises(ValueError) as err:
        user_settings.parse_amount(raw, "Precio")
    if raw in ("1,234", "12.500"):
        assert "ambiguo" in str(err.value)
    with i18n.language_context("en"), pytest.raises(ValueError, match="ambiguous|not a number"):
        user_settings.parse_amount(raw, "Price")


def test_dividend_adds_cash_only_when_ticked_and_only_once(conn):
    user_settings.save(conn, {"cash_eur": 100.0})
    store.record_trade(conn, "DECK", "BUY", "2026-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0)
    mk = _df([("2026-01-02", 100, 100, 0, 0), ("2026-02-10", 100, 99, 1.0, 0)])
    store.sync_splits_and_propose_dividends(conn, {"DECK": mk}, pd.DataFrame({"date": ["2026-02-10"], "rate": [1.25]}), "2026-03-01")
    div_id = conn.execute("SELECT id FROM portfolio_dividend").fetchone()[0]
    unticked = store.decide_dividend(conn, div_id, "confirm")
    assert unticked["new_cash_eur"] is None and _cash(conn) == 100.0
    ticked = store.decide_dividend(conn, div_id, "confirm", add_to_cash=True)   # 10 × 1 × 0.85 / 1.25 = 6.80
    assert ticked["cash_delta_eur"] == 6.8 and _cash(conn) == 106.8
    store.decide_dividend(conn, div_id, "confirm", add_to_cash=True)           # repeated: no second entry
    assert _cash(conn) == 106.8
    store.decide_dividend(conn, div_id, "confirm", amount_per_share_usd=2.0, add_to_cash=True)   # corrected
    assert _cash(conn) == pytest.approx(113.6)
    manual = store.record_manual_dividend(conn, "DECK", "2026-02-10", 1.0, withholding_rate=0.0, fx_eurusd=1.25)
    assert manual["cash_delta_eur"] == 0.0 and _cash(conn) == 100.0             # replaced: its cash goes back
    store.record_manual_dividend(conn, "DECK", "2026-02-10", 1.0, withholding_rate=0.0, fx_eurusd=1.25, add_to_cash=True)
    assert _cash(conn) == 108.0
    store.decide_dividend(conn, manual["id"], "dismiss")
    assert _cash(conn) == 100.0


def test_replaying_a_split_or_dividend_preserves_the_original_time_and_entitlement(conn, monkeypatch):
    store.record_trade(conn, "DECK", "BUY", "2026-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1)
    monkeypatch.setattr(store, "_now", lambda: "2026-04-15T00:00:00Z")
    first = store.record_split(conn, "DECK", "2026-02-02", 2)
    div = store.record_manual_dividend(conn, "DECK", "2026-03-02", 1, fx_eurusd=1, add_to_cash=True)
    monkeypatch.setattr(store, "_now", lambda: "2026-04-16T00:00:00Z")
    assert store.record_split(conn, "DECK", "2026-02-02", 2) == first
    again = store.record_manual_dividend(conn, "DECK", "2026-03-02", 1, fx_eurusd=1, add_to_cash=True)
    assert again["decided_at"] == div["decided_at"] and again["new_cash_eur"] is None
    store.record_trade(conn, "DECK", "SELL", "2026-03-03", 20, 50, fx_eurusd=1)
    store.record_trade(conn, "DECK", "BUY", "2026-03-10", 5, 50, strategy_id="EXTERNAL", fx_eurusd=1)
    late = store.record_manual_dividend(conn, "DECK", "2026-03-02", 2, pay_date="2026-03-20", fx_eurusd=1)
    assert late["id"] == div["id"] and late["shares_at_ex"] == 20
    assert _cash(conn) == 0


def test_sale_reports_its_cash_effect_and_a_void_reverts_it_once(conn):
    user_settings.save(conn, {"cash_eur": 50.0})
    store.record_trade(conn, "DECK", "BUY", "2026-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0, commission_usd=0)
    kept_out = store.record_trade(conn, "DECK", "SELL", "2026-02-02", 2, 110, fx_eurusd=1.1, commission_usd=0)
    assert kept_out["new_cash_eur"] is None and kept_out["proceeds_eur"] == 200.0 and _cash(conn) == 50.0
    added = store.record_trade(conn, "DECK", "SELL", "2026-02-03", 2, 110, fx_eurusd=1.1, commission_usd=0,
                               cash_source="liquidity")
    assert added["new_cash_eur"] == 250.0
    store.void_trade(conn, added["trade"]["id"])
    assert _cash(conn) == 50.0
    with pytest.raises(ValueError, match="ya estaba anulada"):
        store.void_trade(conn, added["trade"]["id"])
    assert _cash(conn) == 50.0


def test_dividend_paid_after_the_sale_stays_out_of_the_twr_and_in_the_bridge(conn):
    store.record_trade(conn, "DECK", "BUY", "2026-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0, commission_usd=1)
    store.record_trade(conn, "ANF", "BUY", "2026-01-02", 10, 50, strategy_id="EXTERNAL", fx_eurusd=1.0, commission_usd=1)
    store.record_trade(conn, "ANF", "SELL", "2026-01-06", 10, 55, fx_eurusd=1.1, commission_usd=1, exit_reason="valuation")
    days = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    mkt = {"DECK": _df([(d, 100 + i, 100 + i, 0, 0) for i, d in enumerate(days)]),
           "ANF": _df([(d, 50 + i, 50 + i, 0, 0) for i, d in enumerate(days)]),
           "SPY": _df([(d, 500, 500, 0, 0) for d in days])}
    fx = pd.DataFrame({"date": days, "rate": [1.0, 1.0, 1.1, 1.1, 1.2]})
    before = metrics.evaluate_portfolio(conn, mkt, fx, mkt["SPY"], "2026-01-08", fast_quality={}, cash_eur=0.0)
    store.record_manual_dividend(conn, "ANF", "2026-01-05", 1.0, shares_at_ex=10, withholding_rate=0.0,
                                 fx_eurusd=1.1, pay_date="2026-01-07")
    after = metrics.evaluate_portfolio(conn, mkt, fx, mkt["SPY"], "2026-01-08", fast_quality={}, cash_eur=0.0)
    assert after["summary"]["twr_usd"] == before["summary"]["twr_usd"]          # no capital behind it
    assert after["summary"]["total_pl_usd"] == pytest.approx(before["summary"]["total_pl_usd"] + 10.0)
    br = after["bridge"]
    assert br["post_sale_dividends_eur"] == pytest.approx(9.09, abs=0.01)
    assert abs(br["value_residual_eur"]) <= 0.02 and abs(br["result_residual_eur"]) <= 0.02
    assert br["fees_eur"] == pytest.approx(-(1 + 1 + 1 / 1.1), abs=0.01)
    assert br["market_value_eur"] == pytest.approx(10 * 104 / 1.2, abs=0.01)


def test_partial_and_final_sales_after_split_even_on_the_same_day(conn, monkeypatch):
    splits = [("2025-01-15", 2.0)]
    monkeypatch.setattr(store, "splits_for_cik", lambda *_: splits)
    monkeypatch.setattr(journal, "splits_for_cik", lambda *_: splits)
    store.record_trade(conn, "DECK", "BUY", "2025-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0)
    for _ in range(2):
        store.record_trade(conn, "DECK", "SELL", "2025-01-20", 10, 50, fx_eurusd=1.0, exit_reason="valuation")
    out = journal.evaluate_sales(conn, {}, None, "2025-01-20")
    assert [s["kind"] for s in out["sales"]] == ["final", "partial"]


def test_sale_and_close_never_compare_different_dates_or_future_quotes(conn):
    store.record_trade(conn, "DECK", "BUY", "2025-01-02", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0)
    store.record_trade(conn, "DECK", "SELL", "2025-01-20", 10, 100, fx_eurusd=1.0, exit_reason="valuation")
    def frame(day, price):
        return _df([("2025-01-20", 100, 100, 0, 0), (day, price, price, 0, 0)])
    stock, spy = frame("2025-07-21", 110), frame("2025-07-22", 150)
    for cutoff in ("2025-07-21", "2025-07-22"):
        out = journal.evaluate_sales(conn, {"DECK": stock}, spy, cutoff)
        assert out["summary"]["final"]["6m"]["without_price"] == 1
        assert out["sales"][0]["post_6m"]["excess_vs_spy"] is None
        closed = journal._post_sale_window(stock, spy, "2025-01-20", 100, cutoff, 182)
        assert closed["excess_vs_spy"] is None


def test_backdated_entry_never_freezes_a_future_thesis_or_macro_reading(conn):
    from src import state
    from tests.study.test_track_record import _seed_analysis

    _seed_analysis(conn, cik="0000910521", ticker="DECK", cutoff="2026-03-01", projections=[])
    for day in ("2026-01-02", "2026-03-01"):
        state.save_macro_snapshot(conn, {"cutoff": day, "deep_context_line": day,
                                        "tactical": {}, "technical_contract": {}}, charts={})
    store.record_trade(conn, "DECK", "BUY", "2026-02-02", 10, 100, strategy_id="VALUE_INVESTING", fx_eurusd=1.0)
    row = conn.execute("SELECT has_deep, macro_context_line FROM journal_trade_snapshot").fetchone()
    assert tuple(row) == (0, "2026-01-02")
    assert metrics._latest_macro_bands(conn, "2026-02-02") == {}


def test_each_sale_is_followed_from_its_own_date_weighted_by_euros(conn):
    store.record_trade(conn, "DECK", "BUY", "2025-01-02", 30, 100, strategy_id="EXTERNAL", fx_eurusd=1.0)
    store.record_trade(conn, "DECK", "SELL", "2025-02-03", 10, 100, fx_eurusd=1.0, exit_reason="valuation")   # partial
    voided = store.record_trade(conn, "DECK", "SELL", "2025-03-03", 5, 100, fx_eurusd=1.0, exit_reason="valuation")
    store.void_trade(conn, voided["trade"]["id"])
    store.record_trade(conn, "DECK", "SELL", "2025-06-02", 20, 100, fx_eurusd=0.5, exit_reason="valuation")   # close
    dates = pd.bdate_range("2025-01-02", "2026-03-31").strftime("%Y-%m-%d")
    # The stock pays a dividend: adj_close rises 10 % over close after the sale; SPY flat in total return
    deck = _df([(d, 100.0, 100.0 * (1.10 if d >= "2025-05-01" else 1.0), 0, 0) for d in dates])
    spy = _df([(d, 500.0, 500.0, 0, 0) for d in dates])
    out = journal.evaluate_sales(conn, {"DECK": deck}, spy, "2026-03-01")
    sales = {s["sale_date"]: s for s in out["sales"]}
    assert set(sales) == {"2025-02-03", "2025-06-02"}                           # the void is not a sale
    assert sales["2025-02-03"]["kind"] == "partial" and sales["2025-06-02"]["kind"] == "final"
    assert sales["2025-02-03"]["post_6m"]["stock_return"] == pytest.approx(0.10)   # dividends count
    assert sales["2025-06-02"]["post_6m"]["stock_return"] == pytest.approx(0.0)
    assert sales["2025-06-02"]["realized_eur"] == 4000.0                       # 20 × 100 / 0.5
    assert sales["2025-06-02"]["post_12m"]["matured"] is False
    s = out["summary"]
    assert s["partial"]["6m"]["matured"] == 1 and s["partial"]["6m"]["excess_vs_spy"] == pytest.approx(0.10)
    assert s["final"]["12m"]["pending"] == 1 and s["final"]["12m"]["excess_vs_spy"] is None
    assert s["partial"]["12m"]["matured"] == 1


def test_retroactive_trade_is_flagged_and_voids_are_listed_apart(conn):
    store.record_trade(conn, "DECK", "BUY", "2026-01-10", 10, 100, strategy_id="EXTERNAL", fx_eurusd=1.0)
    store.record_trade(conn, "DECK", "SELL", "2026-02-10", 2, 100, fx_eurusd=1.0, exit_reason="valuation")
    back = store.record_trade(conn, "DECK", "BUY", "2026-01-05", 1, 90, fx_eurusd=1.0)
    assert back["retroactive"] == {"later_trades": 2, "latest": "2026-02-10"}
    assert store.record_trade(conn, "DECK", "BUY", "2026-03-01", 1, 90, fx_eurusd=1.0)["retroactive"] is None
    store.void_trade(conn, back["trade"]["id"])
    days = ["2026-01-05", "2026-03-02"]
    mkt = {"DECK": _df([(d, 100, 100, 0, 0) for d in days])}
    pv = metrics.evaluate_portfolio(conn, mkt, pd.DataFrame({"date": days, "rate": [1.0, 1.0]}), None, "2026-03-02",
                                    fast_quality={}, cash_eur=0.0)
    assert [t["id"] for t in pv["voided_trades"]] == [back["trade"]["id"]]
    assert back["trade"]["id"] not in [t["id"] for t in pv["trades"]]
    # Little history: no beta, no correlation alert, and an IRR without a solution is shown as missing
    assert pv["open_positions"][0]["beta"] is None and pv["correlation"]["alerts"] == []
    assert metrics.xirr([("2026-01-01", 100.0), ("2026-06-01", 50.0)]) is None
