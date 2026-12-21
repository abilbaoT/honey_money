"""Behavior tests for incremental Yahoo market data cache (`src/fetch/market_data.py`)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from src.fetch import market_data as MD
from src.screening.config.settings import settings


def _make_daily_series(
    dates: pd.DatetimeIndex,
    base_price: float,
    drift: float = 0.0004,
    vol: float = 1_000_000.0,
    split_date: str | None = None,
    split_ratio: float = 1.0,
    apply_split: bool = False,
) -> pd.DataFrame:
    n = len(dates)
    rng = np.arange(n, dtype="float64")
    close = base_price * np.exp(drift * rng + 0.015 * np.sin(rng / 5.0))
    volume = np.full(n, vol, dtype="float64")
    splits = np.zeros(n, dtype="float64")
    if apply_split and split_date is not None and split_ratio != 1.0:
        sp_ts = pd.Timestamp(split_date)
        pre = dates < sp_ts
        close[pre] = close[pre] / split_ratio
        volume[pre] = volume[pre] * split_ratio
        exact = dates == sp_ts
        if np.any(exact):
            splits[exact] = split_ratio
    return pd.DataFrame({"Close": close, "Volume": volume, "Stock Splits": splits}, index=dates)


def _format_yf_response(symbols: List[str] | str, frames: Dict[str, pd.DataFrame], start: str) -> pd.DataFrame:
    sym_list = [symbols] if isinstance(symbols, str) else list(symbols)
    start_ts = pd.Timestamp(start)
    if len(sym_list) == 1:
        s = sym_list[0]
        df = frames.get(s)
        if df is None:
            return pd.DataFrame()
        sub = df.loc[df.index >= start_ts]
        return sub.copy()
    parts = {}
    for s in sym_list:
        df = frames.get(s)
        if df is not None:
            sub = df.loc[df.index >= start_ts]
            if not sub.empty:
                parts[s] = sub
    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, axis=1, sort=False)


def _write_universe(base_dir: Path, cutoff: str, tickers: List[tuple[str, str]]) -> None:
    udir = base_dir / "universe"
    udir.mkdir(parents=True, exist_ok=True)
    payload = {
        "canonical_issuers": [
            {"cik": cik, "symbol": sym, "exchange": "NASDAQ", "classes_included": [sym]}
            for cik, sym in tickers
        ]
    }
    (udir / f"universe_snapshot_{cutoff}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_incremental_equals_full_and_handles_splits_and_cache_hits(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    monkeypatch.setattr(MD, "_massive_api_key", lambda: "")
    monkeypatch.setattr(settings, "FACTS_ZIP_PATH", tmp_path / "dummy.zip")
    monkeypatch.setattr(MD, "_pit_shares", lambda zp, ciks, cutoff: [(10_000_000.0, cutoff) for _ in ciks])

    # Build 3+ years of business days through 2026-12-08
    all_dates = pd.bdate_range("2023-11-01", "2026-12-08")
    day1_dates = all_dates[all_dates <= "2026-12-04"]

    # Day 1 state (as of Friday 2026-12-04): no split yet on SPLT
    day1_world = {
        "SPY": _make_daily_series(day1_dates, 450.0, drift=0.0003),
        "AAPL": _make_daily_series(day1_dates, 180.0, drift=0.0005),
        "SPLT": _make_daily_series(day1_dates, 200.0, drift=0.0002),
        "REVX": _make_daily_series(day1_dates, 50.0, drift=0.0001),
    }

    # Day 2 state (as of Tuesday 2026-12-08):
    # - AAPL: normal incremental progression
    # - SPLT: 2-for-1 stock split on 2026-12-07 (Yahoo halves all prior closes and tags Stock Splits=2.0)
    # - REVX: silent 5% retroactive revision without Stock Splits tag
    # - NEWC: newly added IPO/symbol in universe
    revx_day2 = _make_daily_series(all_dates, 50.0, drift=0.0001)
    revx_day2["Close"] = revx_day2["Close"] * 0.95  # retroactive adjustment > 1%
    day2_world = {
        "SPY": _make_daily_series(all_dates, 450.0, drift=0.0003),
        "AAPL": _make_daily_series(all_dates, 180.0, drift=0.0005),
        "SPLT": _make_daily_series(all_dates, 200.0, drift=0.0002, split_date="2026-12-07", split_ratio=2.0, apply_split=True),
        "REVX": revx_day2,
        "NEWC": _make_daily_series(all_dates[-120:], 30.0, drift=0.0006),
    }

    current_world: Dict[str, pd.DataFrame] = {}
    download_log: List[tuple[List[str], str]] = []

    def fake_download(symbols, start=None, **kwargs):
        s_list = [symbols] if isinstance(symbols, str) else list(symbols)
        download_log.append((s_list, str(start)))
        return _format_yf_response(symbols, current_world, str(start))

    monkeypatch.setattr(MD.yf, "download", fake_download)

    # 1. Seed cache on Day 1 (2026-12-04) including one missing/delisted symbol DEAD
    _write_universe(
        tmp_path,
        "2026-12-04",
        [("0000000001", "AAPL"), ("0000000002", "SPLT"), ("0000000003", "REVX"), ("0000000099", "DEAD")],
    )
    current_world.update(day1_world)
    p1 = MD.run("2026-12-04")
    assert p1.is_file()
    snapshot = pd.read_parquet(p1)
    issuer = snapshot[snapshot.canonical_ticker == "AAPL"].set_index("field_id")
    assert issuer.at["current_price", "point_in_time_verified"]
    for field in ("market_cap", "shares_outstanding"):
        assert issuer.at[field, "value"] > 0
        assert not issuer.at[field, "point_in_time_verified"]
        assert issuer.at[field, "status"] == "NOT_POINT_IN_TIME_VERIFIED"
    assert (tmp_path / "market_data" / MD.CACHE_PARQUET_NAME).is_file()
    assert (tmp_path / "market_data" / MD.CACHE_META_NAME).is_file()

    # 2. Weekend re-run on Saturday 2026-12-05 (SPY latest bar is still 2026-12-04):
    #    ZERO bulk stock requests for cached symbols; DEAD stays in no_history cooldown (no 1-by-1 retries)
    _write_universe(
        tmp_path,
        "2026-12-05",
        [("0000000001", "AAPL"), ("0000000002", "SPLT"), ("0000000003", "REVX"), ("0000000099", "DEAD")],
    )
    download_log.clear()
    p_wknd = MD.run("2026-12-05")
    assert p_wknd.is_file()
    # SPY checked incrementally, AAPL/SPLT/REVX NOT requested at all!
    requested_syms = {s for syms, _ in download_log for s in syms}
    assert "SPY" in requested_syms
    assert "AAPL" not in requested_syms
    assert "SPLT" not in requested_syms
    assert "REVX" not in requested_syms
    # DEAD had batch Pass 1 + Pass 2 only, NOT 2 extra 1-by-1 retries during cooldown
    dead_single_calls = [1 for syms, _ in download_log if syms == ["DEAD"]]
    assert len(dead_single_calls) == 2  # Pass 1 (full_syms=['DEAD']) + Pass 2 (missing_after_p1=['DEAD']), 0 Pass 3/4 retries!

    # 3. Day 2 incremental run (2026-12-08) with new bars, split on SPLT, silent revision on REVX, and new ticker NEWC
    _write_universe(
        tmp_path,
        "2026-12-08",
        [
            ("0000000001", "AAPL"),
            ("0000000002", "SPLT"),
            ("0000000003", "REVX"),
            ("0000000004", "NEWC"),
            ("0000000099", "DEAD"),
        ],
    )
    current_world.clear()
    current_world.update(day2_world)
    download_log.clear()
    p_inc = MD.run("2026-12-08")
    df_inc = pq.read_table(p_inc).to_pandas()

    # Verify AAPL was fetched ONLY incrementally (start >= 2026-11-29), NEVER full 3y
    aapl_starts = [st for syms, st in download_log if "AAPL" in syms]
    assert aapl_starts and all(st >= "2026-11-25" for st in aapl_starts)
    # Verify SPLT and REVX were automatically promoted to full 3y refresh (start == 2023-12-01)
    splt_starts = [st for syms, st in download_log if "SPLT" in syms]
    revx_starts = [st for syms, st in download_log if "REVX" in syms]
    newc_starts = [st for syms, st in download_log if "NEWC" in syms]
    assert "2023-12-01" in splt_starts
    assert "2023-12-01" in revx_starts
    assert newc_starts == ["2023-12-01"]

    # 4. Compare incremental snapshot against full --refresh snapshot: MUST BE 100% IDENTICAL!
    p_full = MD.run("2026-12-08", refresh=True)
    df_full = pq.read_table(p_full).to_pandas()

    cols_cmp = ["cik", "canonical_ticker", "field_id", "status", "effective_at", "point_in_time_verified"]
    pd.testing.assert_frame_equal(df_inc[cols_cmp].reset_index(drop=True), df_full[cols_cmp].reset_index(drop=True))
    np.testing.assert_allclose(
        df_inc["value"].fillna(-999.0).to_numpy(),
        df_full["value"].fillna(-999.0).to_numpy(),
        rtol=1e-10,
        atol=1e-10,
    )


def test_massive_grouped_daily_fast_path_with_class_mapping_and_split_refresh(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "FACTS_ZIP_PATH", tmp_path / "dummy.zip")
    monkeypatch.setattr(MD, "_pit_shares", lambda zp, ciks, cutoff: [(10_000_000.0, cutoff) for _ in ciks])

    all_dates = pd.bdate_range("2023-11-01", "2026-12-08")
    day1_dates = all_dates[all_dates <= "2026-12-04"]

    # ILLQ is an illiquid stock whose last trade was 20 sessions before Day 1,
    # while fetched_through == Day 1; it must NOT disable Massive for BRK-B!
    # BADP simulates a bad Massive print (-80% vs previous close) that must be routed to Yahoo.
    illq_dates = day1_dates[:-20]
    day1_world = {
        "SPY": _make_daily_series(day1_dates, 450.0, drift=0.0003),
        "BRK-B": _make_daily_series(day1_dates, 500.0, drift=0.0004),
        "SPLT": _make_daily_series(day1_dates, 200.0, drift=0.0002),
        "ILLQ": _make_daily_series(illq_dates, 10.0, drift=0.0),
        "BADP": _make_daily_series(day1_dates, 100.0, drift=0.0002),
    }
    day2_world = {
        "SPY": _make_daily_series(all_dates, 450.0, drift=0.0003),
        "BRK-B": _make_daily_series(all_dates, 500.0, drift=0.0004),
        "SPLT": _make_daily_series(all_dates, 200.0, drift=0.0002, split_date="2026-12-07", split_ratio=2.0, apply_split=True),
        "ILLQ": _make_daily_series(illq_dates, 10.0, drift=0.0),
        "BADP": _make_daily_series(all_dates, 100.0, drift=0.0002),
    }

    current_world: Dict[str, pd.DataFrame] = dict(day1_world)
    yf_calls: List[tuple[List[str], str]] = []

    def fake_download(symbols, start=None, **kwargs):
        s_list = [symbols] if isinstance(symbols, str) else list(symbols)
        yf_calls.append((s_list, str(start)))
        return _format_yf_response(symbols, current_world, str(start))

    monkeypatch.setattr(MD.yf, "download", fake_download)
    monkeypatch.setattr(MD, "_massive_api_key", lambda: "")

    # Seed cache on Day 1 via Yahoo
    _write_universe(
        tmp_path,
        "2026-12-04",
        [("0000000001", "BRK-B"), ("0000000002", "SPLT"), ("0000000003", "ILLQ"), ("0000000004", "BADP")],
    )
    MD.run("2026-12-04")

    # Day 2 with Massive API key active: BRK.B updated via Massive (ZERO Yahoo stock call!),
    # SPLT flagged by Massive splits -> refreshed in full via Yahoo,
    # BADP has an anomalous -80% print on Massive -> routed to Yahoo verification!
    _write_universe(
        tmp_path,
        "2026-12-08",
        [("0000000001", "BRK-B"), ("0000000002", "SPLT"), ("0000000003", "ILLQ"), ("0000000004", "BADP")],
    )
    current_world.clear()
    current_world.update(day2_world)
    yf_calls.clear()
    monkeypatch.setattr(MD, "_massive_api_key", lambda: "fake-massive-key")
    monkeypatch.setattr(MD, "_fetch_massive_splits", lambda s, e, k, session=None: {"SPLT"})

    def fake_grouped(day_iso: str, api_key: str, session=None):
        ts = pd.Timestamp(day_iso)
        out = {}
        for ysym, msym in (("BRK-B", "BRK.B"), ("SPLT", "SPLT"), ("BADP", "BADP")):
            if ts in day2_world[ysym].index:
                r = day2_world[ysym].loc[ts]
                c_val = float(r["Close"]) * (0.2 if ysym == "BADP" else 1.0)
                for alias in MD._massive_key_aliases(msym):
                    out[alias] = (c_val, float(r["Volume"]))
        return out

    monkeypatch.setattr(MD, "_fetch_massive_grouped_day", fake_grouped)
    p_mass = MD.run("2026-12-08")
    df_mass = pq.read_table(p_mass).to_pandas()

    # BRK-B was NEVER sent to Yahoo on Day 2; SPLT got a full 3y refresh; BADP was caught & verified via Yahoo!
    assert all("BRK-B" not in syms for syms, _ in yf_calls)
    assert any("SPLT" in syms and st == "2023-12-01" for syms, st in yf_calls)
    assert any("BADP" in syms for syms, _ in yf_calls)

    # Exact match vs full Yahoo refresh!
    monkeypatch.setattr(MD, "_massive_api_key", lambda: "")
    p_full = MD.run("2026-12-08", refresh=True)
    df_full = pq.read_table(p_full).to_pandas()
    np.testing.assert_allclose(
        df_mass["value"].fillna(-999.0).to_numpy(),
        df_full["value"].fillna(-999.0).to_numpy(),
        rtol=1e-10,
        atol=1e-10,
    )



def test_a_session_in_progress_is_never_taken_as_a_close(monkeypatch):
    # Yahoo returns today's bar during the session (Spanish evening = New York trading hours). Before the close it is
    # dropped, so neither the snapshot of the day nor the cache freezes an intraday price as the close.
    idx = pd.DatetimeIndex(["2026-12-15", "2026-12-16", "2026-12-17"])
    raw = pd.DataFrame({"Close": [10.0, 11.0, 11.7], "Volume": [1.0, 1.0, 0.3], "Stock Splits": [0.0, 0.0, 0.0]}, index=idx)
    monkeypatch.setattr(MD, "_now_new_york", lambda: pd.Timestamp("2026-12-17 11:05", tz="America/New_York"))
    assert list(MD._normalize_frame(raw).index) == list(idx[:2])
    monkeypatch.setattr(MD, "_now_new_york", lambda: pd.Timestamp("2026-12-17 16:45", tz="America/New_York"))
    assert list(MD._normalize_frame(raw).index) == list(idx)
    # a day without a session (weekend) keeps everything
    monkeypatch.setattr(MD, "_now_new_york", lambda: pd.Timestamp("2026-12-19 10:00", tz="America/New_York"))
    assert list(MD._normalize_frame(raw).index) == list(idx)


def test_massive_retry_and_fallback_without_live_requests(monkeypatch):
    from unittest.mock import Mock
    from requests import Timeout
    client = Mock()
    waits = []
    monkeypatch.setattr(MD.time, "sleep", waits.append)
    success = Mock(status_code=200)
    success.json.return_value = {"results": [{"T": "TEST", "c": 12, "v": 5}]}
    client.get.side_effect = [Mock(status_code=429), Timeout(), success]
    assert MD._fetch_massive_grouped_day("2026-12-16", "", client)["TEST"] == (12, 5)
    assert len(waits) == 2
    client.get.side_effect = [Mock(status_code=429)] * 3
    assert MD._fetch_massive_grouped_day("2026-12-16", "", client) is None
