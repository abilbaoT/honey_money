"""Point-in-time market data snapshot (incremental yfinance cache + SEC shares outstanding).

For every issuer of data/universe/universe_snapshot_<cutoff>.json: 3 years of daily
prices and corporate actions from yfinance (auto_adjust=False), post-cutoff splits
reversed, prices sliced at the cutoff, point-in-time shares outstanding from
companyfacts.zip. Writes data/market_data/preliminary_market_data_snapshot_<cutoff>.parquet.

Incremental cache (`data/market_data/yahoo_daily_cache.parquet` + `.meta.json`):
- Keeps normalized daily Close / Volume / Stock Splits per ticker in local Parquet.
- On subsequent runs, checks SPY first; if no new trading day has closed (or for past
  cutoffs already covered by cache), builds the snapshot with zero bulk Yahoo requests.
- When new trading days exist, fetches only the short delta window since the last cached
  date (with a 5-day safety overlap) and automatically falls back to a full 3-year refresh
  for any ticker with a newly detected stock split, overlap price revision (>1%), or new listing.
- Pass `refresh=True` (`federales fetch market --cutoff D --refresh`) to rebuild from scratch.
Needs network access.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import requests
import yfinance as yf

from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

# Set by run() for the requested cutoff.
DATA_CUTOFF = ""
POST_CUTOFF_START = ""
HISTORY_START = ""
BENCHMARK_SYMBOL = "SPY"

CACHE_PARQUET_NAME = "yahoo_daily_cache.parquet"
CACHE_META_NAME = "yahoo_daily_cache.meta.json"
CACHE_OVERLAP_DAYS = 5
CACHE_MAX_DELTA_DAYS = 45
CACHE_NO_HISTORY_COOLDOWN_DAYS = 7
CACHE_RETENTION_YEARS = 4
SPLIT_OVERLAP_TOLERANCE = 0.01

MASSIVE_BASE_URL = "https://api.massive.com"
MASSIVE_MAX_TRADING_DAYS = 10
MASSIVE_MIN_CALL_INTERVAL_S = 12.5  # Free tier: 5 requests / minute

CACHE_SCHEMA = pa.schema(
    [
        ("symbol", pa.string()),
        ("date", pa.string()),
        ("close", pa.float64()),
        ("volume", pa.float64()),
        ("stock_splits", pa.float64()),
    ]
)

PARQUET_SCHEMA = pa.schema(
    [
        ("cik", pa.string()),
        ("canonical_ticker", pa.string()),
        ("data_cutoff", pa.string()),
        ("field_id", pa.string()),
        ("value", pa.float64()),
        ("status", pa.string()),
        ("terminal_market_status", pa.string()),
        ("currency", pa.string()),
        ("exchange", pa.string()),
        ("share_class", pa.string()),
        ("effective_at", pa.string()),
        ("retrieved_at", pa.string()),
        ("provider", pa.string()),
        ("source", pa.string()),
        ("source_identifier", pa.string()),
        ("point_in_time_verified", pa.bool_()),
    ]
)


def _derive_share_class(symbol: str) -> str:
    sym = (symbol or "").strip().upper()
    if "-" in sym:
        suffix = sym.split("-", 1)[1].strip()
        if suffix:
            return f"CLASS_{suffix}"
    return "COMMON"


def _extract_pit_shares_from_zip(
    zip_path: str,
    cik_norm: str,
    cutoff: str,
) -> Tuple[Optional[float], Optional[str]]:
    from src.screening.facts_cache import read_company_facts

    try:
        payload = read_company_facts(zip_path, cik_norm)
    except Exception:
        return None, None
    if payload is None:
        return None, None

    facts = payload.get("facts", {})
    candidates: List[Tuple[str, str, float]] = []

    for taxonomy, concept in (
        ("dei", "EntityCommonStockSharesOutstanding"),
        ("us-gaap", "CommonStockSharesOutstanding"),
    ):
        node = facts.get(taxonomy, {}).get(concept, {})
        units = node.get("units", {})
        for rec in units.get("shares", []):
            filed = str(rec.get("filed", "") or "")[:10]
            end = str(rec.get("end", "") or "")[:10]
            val = rec.get("val")
            if not filed or filed > cutoff:
                continue
            if end and end > cutoff:
                continue
            if val is None:
                continue
            try:
                fval = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fval) and fval > 0:
                candidates.append((filed, end or filed, fval))

    if not candidates:
        return None, None
    candidates.sort(key=lambda x: (x[0], x[1]))
    best_filed, best_end, best_val = candidates[-1]
    return best_val, best_filed


def _shares_chunk(args) -> List[Tuple[Optional[float], Optional[str]]]:
    zip_path, ciks, cutoff = args
    return [_extract_pit_shares_from_zip(zip_path, c, cutoff) for c in ciks]


def _pit_shares(zip_path: str, ciks: List[str], cutoff: str) -> List[Tuple[Optional[float], Optional[str]]]:
    """Point-in-time shares outstanding per CIK, read from companyfacts.zip in parallel."""
    from src.screening.parallel import chunked, parallel_map

    out: List[Tuple[Optional[float], Optional[str]]] = []
    for res in parallel_map(_shares_chunk, [(zip_path, c, cutoff) for c in chunked(ciks)]):
        out.extend(res)
    return out


def _extract_ticker_frame(download_df: pd.DataFrame, symbol: str, chunk_len: int) -> Optional[pd.DataFrame]:
    if download_df is None or download_df.empty:
        return None
    if isinstance(download_df.columns, pd.MultiIndex):
        lvl0 = download_df.columns.get_level_values(0)
        if symbol in lvl0:
            sub = download_df[symbol]
            if isinstance(sub, pd.DataFrame) and not sub.empty:
                return sub
        return None
    if chunk_len == 1:
        return download_df
    return None


def _normalize_frame(sub: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """Keep only Close, Volume and Stock Splits with tz-naive sorted unique DatetimeIndex."""
    if sub is None or sub.empty:
        return None
    df = sub.copy()
    if isinstance(df.columns, pd.MultiIndex):
        # Single-symbol yf.download can return a 2-level MultiIndex (Price, Ticker)
        df.columns = df.columns.get_level_values(0)
    if "Close" not in df.columns:
        return None
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    vol = df["Volume"] if "Volume" in df.columns else pd.Series(np.nan, index=df.index, dtype="float64")
    if isinstance(vol, pd.DataFrame):
        vol = vol.iloc[:, 0]
    splits = df["Stock Splits"] if "Stock Splits" in df.columns else pd.Series(0.0, index=df.index, dtype="float64")
    if isinstance(splits, pd.DataFrame):
        splits = splits.iloc[:, 0]
    out = pd.DataFrame(
        {
            "Close": pd.to_numeric(close, errors="coerce").astype("float64"),
            "Volume": pd.to_numeric(vol, errors="coerce").astype("float64"),
            "Stock Splits": pd.to_numeric(splits, errors="coerce").fillna(0.0).astype("float64"),
        },
        index=pd.to_datetime(df.index).tz_localize(None).normalize(),
    )
    out = out[out["Close"].notna()]
    unclosed = _unclosed_session()
    if unclosed is not None:
        # Yahoo serves the session in progress as a bar of today: it is not a close, and once cached it would be
        # taken as the close of the day (the cache marks the day as fetched and the day's snapshot is frozen).
        out = out[out.index < unclosed]
    if out.empty:
        return None
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out


MARKET_CLOSE_NY = (16, 30)   # US close (16:00 New York) plus a margin for the final print


def _now_new_york() -> pd.Timestamp:
    return pd.Timestamp.now(tz="America/New_York")


def _unclosed_session() -> Optional[pd.Timestamp]:
    """Today's date (New York) while its session has not closed yet; None after the close."""
    now = _now_new_york()
    if (now.hour, now.minute) >= MARKET_CLOSE_NY:
        return None
    return pd.Timestamp(now.date())


def closed_cutoff(cutoff: str) -> str:
    """Upper bound for daily bars, including data read from a warm cache."""
    pending = _unclosed_session()
    if pending is None:
        return cutoff
    return min(cutoff, (pending - pd.Timedelta(days=1)).date().isoformat())


def _download_chunks(
    symbols: List[str],
    chunk_size: int = 100,
    pause_s: float = 0.15,
    start: Optional[str] = None,
    threads: int = 8,
) -> Dict[str, pd.DataFrame]:
    frames: Dict[str, pd.DataFrame] = {}
    dl_start = start or HISTORY_START
    total_chunks = (len(symbols) + chunk_size - 1) // chunk_size
    for idx in range(0, len(symbols), chunk_size):
        chunk = symbols[idx : idx + chunk_size]
        chunk_num = idx // chunk_size + 1
        try:
            df = yf.download(
                chunk if len(chunk) > 1 else chunk[0],
                start=dl_start,
                interval="1d",
                auto_adjust=False,
                actions=True,
                group_by="ticker",
                progress=False,
                threads=min(threads, len(chunk)),
            )
            for sym in chunk:
                sub = _extract_ticker_frame(df, sym, len(chunk))
                norm = _normalize_frame(sub)
                if norm is not None:
                    frames[sym] = norm
        except Exception as exc:
            logger.warning(f"Chunk {chunk_num}/{total_chunks} download warning: {exc}")
        if chunk_num % 10 == 0 or chunk_num == total_chunks:
            logger.info(
                f"Chunk {chunk_num}/{total_chunks} complete (acquired non-empty frames: {len(frames)}/{min(idx + len(chunk), len(symbols))})"
            )
        if pause_s > 0 and chunk_num < total_chunks:
            time.sleep(pause_s)
    return frames


def _load_daily_cache(out_dir: Path) -> Tuple[Dict[str, pd.DataFrame], Dict[str, Any]]:
    """Load local incremental Yahoo OHLCV+splits cache. Returns ({symbol: DataFrame}, meta)."""
    pq_path = out_dir / CACHE_PARQUET_NAME
    meta_path = out_dir / CACHE_META_NAME
    empty_meta: Dict[str, Any] = {"version": 1, "symbols": {}, "no_history": {}}
    if not pq_path.is_file() or not meta_path.is_file():
        return {}, empty_meta
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("version") != 1:
            return {}, empty_meta
        meta.setdefault("symbols", {})
        meta.setdefault("no_history", {})
        df = pq.read_table(pq_path).to_pandas()
        if df.empty:
            return {}, meta
        dt_idx = pd.to_datetime(df["date"])
        syms = df["symbol"].to_numpy()
        closes = df["close"].to_numpy(dtype="float64", copy=False)
        vols = df["volume"].to_numpy(dtype="float64", copy=False)
        splits = df["stock_splits"].to_numpy(dtype="float64", copy=False)
        # Fast contiguous slicing (cache is saved sorted by symbol, date)
        frames: Dict[str, pd.DataFrame] = {}
        n = len(syms)
        if n > 0:
            change_pts = np.flatnonzero(syms[1:] != syms[:-1]) + 1
            starts = np.concatenate(([0], change_pts))
            ends = np.concatenate((change_pts, [n]))
            for s_i, e_i in zip(starts, ends):
                sym = str(syms[s_i])
                sub = pd.DataFrame(
                    {
                        "Close": closes[s_i:e_i],
                        "Volume": vols[s_i:e_i],
                        "Stock Splits": splits[s_i:e_i],
                    },
                    index=dt_idx[s_i:e_i],
                )
                if sym in frames:
                    sub = pd.concat([frames[sym], sub])
                    sub = sub[~sub.index.duplicated(keep="last")].sort_index()
                frames[sym] = sub
        return frames, meta
    except Exception as exc:
        logger.warning(f"Ignoring unreadable Yahoo daily cache ({exc}); will rebuild.")
        return {}, empty_meta


def _save_daily_cache(
    out_dir: Path,
    frames: Dict[str, pd.DataFrame],
    meta: Dict[str, Any],
    keep_from: str,
) -> None:
    """Persist incremental Yahoo cache atomically, pruning bars older than `keep_from`."""
    if not frames:
        return
    keep_ts = pd.Timestamp(keep_from)
    sym_parts: List[np.ndarray] = []
    date_parts: List[np.ndarray] = []
    close_parts: List[np.ndarray] = []
    vol_parts: List[np.ndarray] = []
    split_parts: List[np.ndarray] = []
    for sym in sorted(frames):
        df = frames[sym]
        if df is None or df.empty:
            continue
        if df.index[0] < keep_ts:
            df = df.loc[keep_ts:]
            if df.empty:
                continue
        n = len(df)
        sym_parts.append(np.full(n, sym, dtype=object))
        date_parts.append(df.index.strftime("%Y-%m-%d").to_numpy(dtype=object))
        close_parts.append(df["Close"].to_numpy(dtype="float64", copy=False))
        vol_parts.append(df["Volume"].to_numpy(dtype="float64", copy=False))
        split_parts.append(df["Stock Splits"].to_numpy(dtype="float64", copy=False))
        if sym in meta.get("symbols", {}):
            cur_hs = meta["symbols"][sym].get("history_start") or keep_from
            if cur_hs < keep_from:
                meta["symbols"][sym]["history_start"] = keep_from
    if not sym_parts:
        return
    table = pa.table(
        {
            "symbol": pa.array(np.concatenate(sym_parts), type=pa.string()),
            "date": pa.array(np.concatenate(date_parts), type=pa.string()),
            "close": pa.array(np.concatenate(close_parts), type=pa.float64()),
            "volume": pa.array(np.concatenate(vol_parts), type=pa.float64()),
            "stock_splits": pa.array(np.concatenate(split_parts), type=pa.float64()),
        },
        schema=CACHE_SCHEMA,
    )
    pq_path = out_dir / CACHE_PARQUET_NAME
    pq_tmp = out_dir / f"{CACHE_PARQUET_NAME}.tmp"
    pq.write_table(table, pq_tmp, compression="snappy")
    os.replace(pq_tmp, pq_path)

    meta["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta_path = out_dir / CACHE_META_NAME
    meta_tmp = out_dir / f"{CACHE_META_NAME}.tmp"
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    os.replace(meta_tmp, meta_path)


def _merge_incremental_frame(
    cached: pd.DataFrame,
    delta: pd.DataFrame,
) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
    """Merge a short incremental Yahoo slice into `cached`.

    Returns (merged_df, None) when clean, or (None, reason) when a new stock split
    or retroactive price adjustment (> SPLIT_OVERLAP_TOLERANCE) requires a full 3y refresh.
    """
    old_last = cached.index[-1]
    new_splits = delta.loc[delta.index > old_last, "Stock Splits"]
    if not new_splits.empty and bool((new_splits.fillna(0.0) != 0.0).any()):
        return None, "new_split"

    overlap_idx = cached.index.intersection(delta.index)
    if len(overlap_idx) > 0:
        old_c = cached.loc[overlap_idx, "Close"].to_numpy(dtype="float64")
        new_c = delta.loc[overlap_idx, "Close"].to_numpy(dtype="float64")
        valid = np.isfinite(old_c) & np.isfinite(new_c) & (old_c > 0) & (new_c > 0)
        if np.any(valid):
            rel_diff = np.abs(new_c[valid] / old_c[valid] - 1.0)
            if float(np.max(rel_diff)) > SPLIT_OVERLAP_TOLERANCE:
                return None, "overlap_price_revision"

    merged = pd.concat([cached, delta])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    return merged, None


def _massive_api_key() -> str:
    """Optional free Massive (formerly Polygon.io) API key from environment / .env."""
    key = os.getenv("MASSIVE_API_KEY", "").strip()
    if key:
        return key
    try:
        from dotenv import load_dotenv
        from src.paths import env_file

        env_path = env_file()
        if env_path.is_file():
            load_dotenv(env_path, override=False)
            key = os.getenv("MASSIVE_API_KEY", "").strip()
    except Exception:
        pass
    return key


def _massive_key_aliases(ticker: str) -> List[str]:
    """Map Massive dot-class tickers (BRK.B) to Yahoo dash-class tickers (BRK-B) and vice versa."""
    t = str(ticker or "").strip().upper()
    if not t:
        return []
    out = [t]
    if "." in t:
        out.append(t.replace(".", "-"))
    if "-" in t:
        out.append(t.replace("-", "."))
    return out


def _massive_get(
    url: str,
    params: Dict[str, Any],
    session: Optional[requests.Session] = None,
    label: str = "Massive",
) -> Optional[Dict[str, Any]]:
    """GET a Massive endpoint with retry on transient timeout/connection error or HTTP 429."""
    client = session or requests
    for attempt in range(3):
        try:
            r = client.get(url, params=params, timeout=25)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429 and attempt < 2:
                wait_s = 22.0 if attempt == 0 else 45.0
                logger.info(f"{label} HTTP 429 (free-tier rate limit); waiting {wait_s:.0f}s before retry...")
                time.sleep(wait_s)
                continue
            logger.warning(f"{label} HTTP {r.status_code}; falling back to Yahoo.")
            return None
        except requests.RequestException as exc:
            if attempt < 2:
                logger.info(f"{label} transient error ({exc}); retrying in 2s...")
                time.sleep(2.0)
                continue
            logger.warning(f"{label} failed ({exc}); falling back to Yahoo.")
            return None
        except Exception as exc:
            logger.warning(f"{label} unexpected error ({exc}); falling back to Yahoo.")
            return None
    return None


def _fetch_massive_splits(
    start_iso: str,
    end_iso: str,
    api_key: str,
    session: Optional[requests.Session] = None,
) -> Optional[set[str]]:
    """Fetch all US stock splits executed in [start_iso, end_iso] in a single Massive API request."""
    payload = _massive_get(
        f"{MASSIVE_BASE_URL}/v3/reference/splits",
        params={
            "execution_date.gte": start_iso,
            "execution_date.lte": end_iso,
            "limit": 1000,
            "apiKey": api_key,
        },
        session=session,
        label="Massive splits",
    )
    if payload is None:
        return None
    out: set[str] = set()
    for rec in payload.get("results") or []:
        for alias in _massive_key_aliases(rec.get("ticker", "")):
            out.add(alias)
    return out


def _fetch_massive_grouped_day(
    day_iso: str,
    api_key: str,
    session: Optional[requests.Session] = None,
) -> Optional[Dict[str, Tuple[float, float]]]:
    """Fetch end-of-day unadjusted Close & Volume for all US stocks on `day_iso` in ONE HTTP request."""
    payload = _massive_get(
        f"{MASSIVE_BASE_URL}/v2/aggs/grouped/locale/us/market/stocks/{day_iso}",
        params={"adjusted": "false", "apiKey": api_key},
        session=session,
        label=f"Massive grouped daily {day_iso}",
    )
    if payload is None:
        return None
    out: Dict[str, Tuple[float, float]] = {}
    for rec in payload.get("results") or []:
        c = rec.get("c")
        if c is None:
            continue
        try:
            fc = float(c)
            fv = float(rec.get("v")) if rec.get("v") is not None else float("nan")
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fc) or fc <= 0:
            continue
        for alias in _massive_key_aliases(rec.get("T", "")):
            out[alias] = (fc, fv)
    return out


def _apply_massive_incremental(
    incremental_syms: List[str],
    cached_frames: Dict[str, pd.DataFrame],
    sym_meta: Dict[str, Dict[str, Any]],
    no_hist: Dict[str, str],
    spy_df: pd.DataFrame,
    spy_latest_overall: str,
    api_key: str,
) -> Tuple[List[str], List[str], bool]:
    """Accelerate incremental daily updates via Massive Grouped Daily (1 HTTP call per new trading day).

    Returns (remaining_for_yahoo, split_refresh_syms, cache_dirty).
    Falls back cleanly to Yahoo for any symbol outside the MASSIVE_MAX_TRADING_DAYS window,
    absent from Massive's grouped payload, or if Massive is unreachable.
    """
    all_spy_dates = [ts.strftime("%Y-%m-%d") for ts in spy_df.index]
    if not all_spy_dates:
        return incremental_syms, [], False

    # Floor date: symbols verified at or after this session are at most MASSIVE_MAX_TRADING_DAYS behind.
    if len(all_spy_dates) > MASSIVE_MAX_TRADING_DAYS:
        window_floor = all_spy_dates[-(MASSIVE_MAX_TRADING_DAYS + 1)]
    else:
        window_floor = "0000-00-00"

    verified_map: Dict[str, str] = {}
    eligible: List[str] = []
    too_old: List[str] = []
    for s in incremental_syms:
        # Use fetched_through (last verified market session) so illiquid tickers that did not trade
        # on recent sessions do not artificially inflate the number of trading days to fetch.
        v_dt = (
            sym_meta[s].get("fetched_through")
            or sym_meta[s].get("last_date")
            or cached_frames[s].index[-1].strftime("%Y-%m-%d")
        )
        verified_map[s] = v_dt
        if v_dt >= window_floor:
            eligible.append(s)
        else:
            too_old.append(s)

    if not eligible:
        return incremental_syms, [], False

    min_verified = min(verified_map[s] for s in eligible)
    spy_new_dates = [d for d in all_spy_dates if d > min_verified]
    if not spy_new_dates or len(spy_new_dates) > MASSIVE_MAX_TRADING_DAYS:
        return incremental_syms, [], False

    logger.info(
        f"Massive Grouped Daily fast-path: fetching {len(spy_new_dates)} session(s) "
        f"({spy_new_dates[0]}..{spy_new_dates[-1]}) + splits for {len(eligible)} symbols"
        + (f" ({len(too_old)} older -> Yahoo)" if too_old else "")
        + "..."
    )
    call_times: List[float] = []

    def _pace() -> None:
        # Free tier allows 5 requests per rolling 60s window.
        # Calls 1..5 run at full speed (0s sleep); call 6+ waits for the rolling window to clear.
        now = time.perf_counter()
        if len(call_times) >= 5:
            wait = 61.0 - (now - call_times[-5])
            if wait > 0:
                logger.info(f"Massive free-tier rate limit pacing: sleeping {wait:.1f}s...")
                time.sleep(wait)
        call_times.append(time.perf_counter())

    with requests.Session() as sess:
        _pace()
        split_tickers = _fetch_massive_splits(spy_new_dates[0], spy_new_dates[-1], api_key, session=sess)
        if split_tickers is None:
            return incremental_syms, [], False

        day_maps: Dict[str, Dict[str, Tuple[float, float]]] = {}
        for day_iso in spy_new_dates:
            _pace()
            dmap = _fetch_massive_grouped_day(day_iso, api_key, session=sess)
            if dmap is None:
                return incremental_syms, [], False
            day_maps[day_iso] = dmap

    split_refresh: List[str] = []
    remaining: List[str] = list(too_old)
    updated_count = 0
    for sym in eligible:
        if sym.upper() in split_tickers:
            logger.info(f"  {sym}: Massive reported split in {spy_new_dates[0]}..{spy_new_dates[-1]}; scheduling full 3y Yahoo refresh.")
            split_refresh.append(sym)
            continue
        cur_df = cached_frames[sym]
        cur_verified = verified_map[sym]
        prev_c = float(cur_df["Close"].iloc[-1]) if not cur_df.empty else 0.0
        new_rows_dates: List[pd.Timestamp] = []
        new_closes: List[float] = []
        new_vols: List[float] = []
        needed_days = [d for d in spy_new_dates if d > cur_verified]
        suspect_jump = False
        for d in needed_days:
            bar = day_maps[d].get(sym.upper())
            if bar is not None:
                c_val = bar[0]
                if prev_c > 0 and abs(c_val / prev_c - 1.0) >= 0.35:
                    suspect_jump = True
                    break
                prev_c = c_val
                new_rows_dates.append(pd.Timestamp(d))
                new_closes.append(c_val)
                new_vols.append(bar[1])
        if suspect_jump:
            # Large single-session jump (>=35%) could be an unreported split or bad print -> verify via Yahoo
            remaining.append(sym)
            continue
        if needed_days and not new_rows_dates:
            # Ticker absent from Massive grouped payload (e.g. OTC/unusual symbol or zero trades): let Yahoo verify
            remaining.append(sym)
            continue
        if new_rows_dates:
            add_df = pd.DataFrame(
                {
                    "Close": np.array(new_closes, dtype="float64"),
                    "Volume": np.array(new_vols, dtype="float64"),
                    "Stock Splits": np.zeros(len(new_rows_dates), dtype="float64"),
                },
                index=pd.DatetimeIndex(new_rows_dates),
            )
            merged = pd.concat([cur_df, add_df])
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
            cached_frames[sym] = merged
            sym_meta[sym]["last_date"] = merged.index[-1].strftime("%Y-%m-%d")
            updated_count += 1
        sym_meta[sym]["fetched_through"] = spy_latest_overall
        no_hist.pop(sym, None)

    logger.info(
        f"Massive fast-path complete: updated={updated_count}, split_refresh={len(split_refresh)}, "
        f"yahoo_fallback={len(remaining)}"
    )
    return remaining, split_refresh, (updated_count > 0 or len(split_refresh) > 0)


def _update_spy(
    cached_frames: Dict[str, pd.DataFrame],
    meta: Dict[str, Any],
    refresh: bool,
) -> Tuple[pd.DataFrame, str]:
    """Fetch SPY (incrementally when cached and valid, else full) and return (spy_df, latest_bar_le_cutoff)."""
    spy_meta = (meta.get("symbols") or {}).get(BENCHMARK_SYMBOL)
    spy_cached = cached_frames.get(BENCHMARK_SYMBOL)
    spy_df: Optional[pd.DataFrame] = None

    if (
        not refresh
        and spy_cached is not None
        and not spy_cached.empty
        and spy_meta
        and (spy_meta.get("history_start") or "9999-12-31") <= HISTORY_START
    ):
        last_dt = spy_cached.index[-1].date()
        inc_start = max(HISTORY_START, (last_dt - timedelta(days=CACHE_OVERLAP_DAYS)).isoformat())
        logger.info(f"Checking SPY incrementally from {inc_start} (cached through {last_dt.isoformat()})...")
        delta_map = _download_chunks([BENCHMARK_SYMBOL], chunk_size=1, pause_s=0.0, start=inc_start)
        delta = delta_map.get(BENCHMARK_SYMBOL)
        if delta is not None:
            merged, reason = _merge_incremental_frame(spy_cached, delta)
            if merged is not None:
                spy_df = merged
            else:
                logger.info(f"SPY incremental triggered full refresh ({reason}).")
        else:
            spy_df = spy_cached

    if spy_df is None:
        logger.info(f"Downloading SPY benchmark OHLCV from {HISTORY_START}...")
        full_map = _download_chunks([BENCHMARK_SYMBOL], chunk_size=1, pause_s=0.0, start=HISTORY_START)
        spy_df = full_map.get(BENCHMARK_SYMBOL)
        if spy_df is None or spy_df.empty:
            raise RuntimeError(f"Failed to download SPY benchmark OHLCV from {HISTORY_START}")

    cached_frames[BENCHMARK_SYMBOL] = spy_df
    spy_pre = spy_df.loc[:DATA_CUTOFF]
    if spy_pre.empty:
        raise RuntimeError(f"No SPY bars on or before {DATA_CUTOFF}")
    latest_le_cutoff = spy_pre.index[-1].strftime("%Y-%m-%d")
    latest_overall = spy_df.index[-1].strftime("%Y-%m-%d")
    prev_hs = (spy_meta or {}).get("history_start") if (not refresh and spy_meta) else None
    meta["symbols"][BENCHMARK_SYMBOL] = {
        "history_start": min(prev_hs, HISTORY_START) if prev_hs else HISTORY_START,
        "last_date": latest_overall,
        "fetched_through": latest_overall,
    }
    meta["spy_last_date"] = latest_overall
    return spy_df, latest_le_cutoff


def _compute_spy_benchmark(spy_df: pd.DataFrame) -> Tuple[Optional[pd.Series], Optional[float]]:
    if spy_df is None or spy_df.empty:
        return None, None
    work_df = spy_df.copy()
    if isinstance(work_df.columns, pd.MultiIndex):
        lvl0 = work_df.columns.get_level_values(0)
        lvl1 = work_df.columns.get_level_values(1)
        if BENCHMARK_SYMBOL in lvl0:
            work_df = work_df[BENCHMARK_SYMBOL]
        elif BENCHMARK_SYMBOL in lvl1:
            work_df = work_df.xs(BENCHMARK_SYMBOL, axis=1, level=1)
    if "Close" not in work_df:
        return None, None
    spy_close = work_df["Close"].dropna()
    if isinstance(spy_close, pd.DataFrame):
        spy_close = spy_close.iloc[:, 0]
    spy_close.index = pd.to_datetime(spy_close.index).tz_localize(None)
    spy_close = spy_close.loc[:DATA_CUTOFF]
    if "Stock Splits" in work_df:
        splits_col = work_df["Stock Splits"]
        if isinstance(splits_col, pd.DataFrame):
            splits_col = splits_col.iloc[:, 0]
        splits_col.index = pd.to_datetime(splits_col.index).tz_localize(None)
        post = splits_col.loc[POST_CUTOFF_START:].dropna()
        post = post[post != 0]
        if not post.empty:
            spy_close = spy_close * float(post.prod())
    spy_weekly = spy_close.resample("W").last()
    spy_ret = spy_weekly.pct_change().dropna()
    if isinstance(spy_ret, pd.DataFrame):
        spy_ret = spy_ret.iloc[:, 0]
    try:
        spy_var = float(spy_ret.var())
        if not math.isfinite(spy_var) or spy_var <= 0:
            return None, None
        return spy_ret, spy_var
    except Exception:
        return None, None


def _compute_ticker_market_metrics(
    sub: Optional[pd.DataFrame],
    spy_ret: Optional[pd.Series],
    spy_var: Optional[float],
) -> Dict[str, Any]:
    if sub is None or sub.empty or "Close" not in sub:
        return {"terminal_market_status": "DELISTED_OR_NO_YFINANCE_HISTORY"}

    close_all = sub["Close"].dropna()
    if isinstance(close_all, pd.DataFrame):
        close_all = close_all.iloc[:, 0]
    if close_all.empty:
        return {"terminal_market_status": "DELISTED_OR_NO_YFINANCE_HISTORY"}

    if isinstance(sub.index, pd.DatetimeIndex) and sub.index.tz is None:
        df_norm = sub
    else:
        df_norm = sub.copy()
        df_norm.index = pd.to_datetime(df_norm.index).tz_localize(None)

    close_pre = df_norm.loc[:DATA_CUTOFF, "Close"].dropna()
    if isinstance(close_pre, pd.DataFrame):
        close_pre = close_pre.iloc[:, 0]
    if close_pre.empty:
        return {"terminal_market_status": f"NO_PRE_CUTOFF_BARS_BEFORE_{DATA_CUTOFF.replace('-', '_')}"}

    post_split_factor = 1.0
    post_split_events: List[Dict[str, Any]] = []
    if "Stock Splits" in df_norm:
        post_splits = df_norm.loc[POST_CUTOFF_START:, "Stock Splits"].dropna()
        post_splits = post_splits[post_splits != 0]
        if not post_splits.empty:
            for dt, ratio in post_splits.items():
                fratio = float(ratio)
                if math.isfinite(fratio) and fratio > 0:
                    post_split_factor *= fratio
                    post_split_events.append({"date": dt.strftime("%Y-%m-%d"), "ratio": fratio})

    raw_close = float(close_pre.iloc[-1])
    current_price = raw_close * post_split_factor
    if not math.isfinite(current_price) or current_price <= 0:
        return {"terminal_market_status": "DELISTED_OR_NO_YFINANCE_HISTORY"}

    effective_at = close_pre.index[-1].strftime("%Y-%m-%d")

    adv_20d: Optional[float] = None
    if "Volume" in df_norm:
        vol_pre = df_norm.loc[:DATA_CUTOFF, "Volume"].dropna()
        if isinstance(vol_pre, pd.DataFrame):
            vol_pre = vol_pre.iloc[:, 0]
        dollar_vol = (close_pre * vol_pre).dropna()
        if not dollar_vol.empty:
            window = dollar_vol.tail(20) if len(dollar_vol) >= 20 else dollar_vol
            adv_val = float(window.mean())
            if math.isfinite(adv_val) and adv_val >= 0:
                adv_20d = adv_val

    beta: Optional[float] = None
    if spy_ret is not None and spy_var is not None and spy_var > 0:
        try:
            weekly = close_pre.resample("W").last()
            ret = weekly.pct_change().dropna()
            if isinstance(ret, pd.DataFrame):
                ret = ret.iloc[:, 0]
            aligned = pd.concat([ret, spy_ret], axis=1, sort=False).dropna()
            if not aligned.empty and len(aligned) > 50:
                cov = float(aligned.iloc[:, 0].cov(aligned.iloc[:, 1]))
                bval = float(cov / spy_var)
                if math.isfinite(bval):
                    beta = bval
        except Exception:
            beta = None

    return {
        "terminal_market_status": "AVAILABLE",
        "current_price": current_price,
        "adv_20d": adv_20d,
        "beta": beta,
        "effective_at": effective_at,
        "post_split_factor": post_split_factor,
        "post_split_events": post_split_events,
    }


def run(cutoff: str, refresh: bool = False) -> Path:
    """Build the market data snapshot for `cutoff` (YYYY-MM-DD); returns the parquet path.

    Uses the local incremental Yahoo cache (`yahoo_daily_cache.parquet`) unless `refresh=True`.
    """
    global DATA_CUTOFF, POST_CUTOFF_START, HISTORY_START

    cut = date.fromisoformat(cutoff)
    DATA_CUTOFF = cut.isoformat()
    POST_CUTOFF_START = (cut + timedelta(days=1)).isoformat()
    HISTORY_START = date(cut.year - 3, cut.month, 1).isoformat()  # first day of the month, 3 years back

    universe_path = settings.DATA_DIR / "universe" / f"universe_snapshot_{DATA_CUTOFF}.json"
    zip_path = settings.FACTS_ZIP_PATH
    out_dir = settings.DATA_DIR / "market_data"
    out_dir.mkdir(parents=True, exist_ok=True)
    parquet_path = out_dir / f"preliminary_market_data_snapshot_{DATA_CUTOFF}.parquet"

    with open(universe_path, "r", encoding="utf-8") as f:
        universe_payload = json.load(f)
    issuers = universe_payload["canonical_issuers"]
    logger.info(f"Loaded {len(issuers)} canonical issuers from {universe_path.name}")

    retrieved_at = datetime.now(timezone.utc).isoformat()
    cached_frames, meta = ({}, {"version": 1, "symbols": {}, "no_history": {}}) if refresh else _load_daily_cache(out_dir)

    spy_df, spy_latest_le_cutoff = _update_spy(cached_frames, meta, refresh=refresh)
    spy_latest_overall = meta["spy_last_date"]
    spy_ret, spy_var = _compute_spy_benchmark(spy_df)
    if spy_ret is None:
        raise RuntimeError(f"Failed to compute SPY benchmark weekly returns prior to {DATA_CUTOFF}")

    valid_symbols: List[str] = []
    invalid_ciks = set()
    for iss in issuers:
        cik_norm = str(iss.get("cik", "")).strip().zfill(10)
        sym = str(iss.get("symbol") or "").strip()
        if not sym or any(ch.isspace() for ch in sym):
            invalid_ciks.add(cik_norm)
        else:
            valid_symbols.append(sym)

    # the other listed classes of each issuer (LEN-B, FWONK, GOOG): their price values their shares
    other_classes = {str(iss.get("cik", "")).strip().zfill(10): [s for s in (iss.get("classes_included") or [])
                                                                  if s and s != iss.get("symbol") and not any(ch.isspace() for ch in s)]
                     for iss in issuers}
    unique_symbols = list(dict.fromkeys(valid_symbols + [s for v in other_classes.values() for s in v]))

    sym_meta = meta.setdefault("symbols", {})
    no_hist = meta.setdefault("no_history", {})

    # Partition universe into: already up-to-date in cache, incremental delta, or full 3y download
    up_to_date: List[str] = []
    incremental_syms: List[str] = []
    full_syms: List[str] = []
    max_delta_floor = (cut - timedelta(days=CACHE_MAX_DELTA_DAYS)).isoformat()

    for sym in unique_symbols:
        if refresh:
            full_syms.append(sym)
            continue
        sm = sym_meta.get(sym)
        df_c = cached_frames.get(sym)
        if df_c is not None and not df_c.empty and sm and (sm.get("history_start") or "9999-12-31") <= HISTORY_START:
            fetched_through = sm.get("fetched_through") or sm.get("last_date") or ""
            last_dt = sm.get("last_date") or df_c.index[-1].strftime("%Y-%m-%d")
            if fetched_through >= spy_latest_le_cutoff:
                up_to_date.append(sym)
            elif last_dt >= max_delta_floor:
                incremental_syms.append(sym)
            else:
                full_syms.append(sym)
        else:
            full_syms.append(sym)

    logger.info(
        f"Yahoo cache plan for {len(unique_symbols)} symbols (cutoff {DATA_CUTOFF}, SPY latest {spy_latest_le_cutoff}): "
        f"up-to-date={len(up_to_date)}, incremental={len(incremental_syms)}, full={len(full_syms)}"
    )

    cache_dirty = False
    split_refresh_syms: List[str] = []

    if incremental_syms:
        massive_key = _massive_api_key()
        if massive_key:
            incremental_syms, m_splits, m_dirty = _apply_massive_incremental(
                incremental_syms, cached_frames, sym_meta, no_hist, spy_df, spy_latest_overall, massive_key
            )
            split_refresh_syms.extend(m_splits)
            cache_dirty = cache_dirty or m_dirty

    if incremental_syms:
        min_last = min(
            (sym_meta[s].get("last_date") or cached_frames[s].index[-1].strftime("%Y-%m-%d"))
            for s in incremental_syms
        )
        inc_start = max(HISTORY_START, (date.fromisoformat(min_last) - timedelta(days=CACHE_OVERLAP_DAYS)).isoformat())
        logger.info(f"Incremental Pass 1 yfinance download for {len(incremental_syms)} symbols from {inc_start}...")
        delta_frames = _download_chunks(incremental_syms, chunk_size=100, pause_s=0.1, start=inc_start, threads=8)

        inc_missing_p1 = [s for s in incremental_syms if s not in delta_frames]
        if inc_missing_p1:
            logger.info(f"Incremental Pass 2 retry for {len(inc_missing_p1)} symbols...")
            delta_frames.update(_download_chunks(inc_missing_p1, chunk_size=40, pause_s=0.2, start=inc_start, threads=8))

        # One-by-one retry only for recently active tickers still missing after Pass 2
        recent_cutoff = (date.fromisoformat(spy_latest_le_cutoff) - timedelta(days=14)).isoformat()
        inc_missing_p2 = [
            s for s in incremental_syms
            if s not in delta_frames and (sym_meta[s].get("last_date") or "") >= recent_cutoff
        ]
        if inc_missing_p2:
            logger.info(f"Incremental Pass 3 one-by-one retry for {len(inc_missing_p2)} recently active symbols...")
            delta_frames.update(_download_chunks(inc_missing_p2, chunk_size=1, pause_s=0.3, start=inc_start))

        for sym in incremental_syms:
            delta = delta_frames.get(sym)
            if delta is None:
                # No new bar in the short window (e.g. halted/illiquid); keep cached history and mark verified
                sym_meta[sym]["fetched_through"] = spy_latest_overall
                cache_dirty = True
                continue
            merged, reason = _merge_incremental_frame(cached_frames[sym], delta)
            if merged is None:
                logger.info(f"  {sym}: incremental flagged {reason}; scheduling full 3y refresh.")
                split_refresh_syms.append(sym)
            else:
                cached_frames[sym] = merged
                sym_meta[sym]["last_date"] = merged.index[-1].strftime("%Y-%m-%d")
                sym_meta[sym]["fetched_through"] = spy_latest_overall
                no_hist.pop(sym, None)
                cache_dirty = True

    if split_refresh_syms:
        full_syms = list(dict.fromkeys(full_syms + split_refresh_syms))
        logger.info(f"Scheduled {len(split_refresh_syms)} symbol(s) for full refresh after split/price revision.")

    if full_syms:
        logger.info(f"Full Pass 1 yfinance download for {len(full_syms)} symbols from {HISTORY_START}...")
        full_frames = _download_chunks(full_syms, chunk_size=100, pause_s=0.15, start=HISTORY_START, threads=8)

        missing_after_p1 = [s for s in full_syms if s not in full_frames]
        if missing_after_p1:
            logger.info(f"Full Pass 2 smaller-batch retry for {len(missing_after_p1)} symbols without Pass 1 frames...")
            full_frames.update(_download_chunks(missing_after_p1, chunk_size=30, pause_s=0.35, start=HISTORY_START, threads=6))

        # Skip expensive 1-by-1 retries for symbols confirmed empty within the last week (unless --refresh)
        cooldown_floor = (cut - timedelta(days=CACHE_NO_HISTORY_COOLDOWN_DAYS)).isoformat()
        for attempt in (1, 2):
            still_missing = [
                s for s in full_syms
                if s not in full_frames and (refresh or (no_hist.get(s) or "") < cooldown_floor)
            ]
            if not still_missing:
                break
            logger.info(f"Full Pass {2 + attempt} one-by-one retry for {len(still_missing)} symbols...")
            full_frames.update(_download_chunks(still_missing, chunk_size=1, pause_s=0.5, start=HISTORY_START))

        for sym in full_syms:
            df_new = full_frames.get(sym)
            if df_new is not None and not df_new.empty:
                prev_hs = (sym_meta.get(sym) or {}).get("history_start") if (not refresh and sym not in split_refresh_syms) else None
                cached_frames[sym] = df_new
                sym_meta[sym] = {
                    "history_start": min(prev_hs, HISTORY_START) if prev_hs else HISTORY_START,
                    "last_date": df_new.index[-1].strftime("%Y-%m-%d"),
                    "fetched_through": spy_latest_overall,
                }
                no_hist.pop(sym, None)
            else:
                no_hist[sym] = DATA_CUTOFF
            cache_dirty = True

    if cache_dirty or not (out_dir / CACHE_PARQUET_NAME).is_file():
        keep_from = date(cut.year - CACHE_RETENTION_YEARS, cut.month, 1).isoformat()
        _save_daily_cache(out_dir, cached_frames, meta, keep_from=keep_from)
        logger.info(f"Saved incremental Yahoo cache ({len(cached_frames)} symbols) to {out_dir / CACHE_PARQUET_NAME}")

    market_frames = {s: cached_frames[s] for s in unique_symbols if s in cached_frames}

    rows: List[Dict[str, Any]] = []
    status_counter: Counter = Counter()
    post_cutoff_splits_reversed: List[Dict[str, Any]] = []
    shares_available_count = 0
    market_cap_available_count = 0

    all_ciks = [str(iss.get("cik", "")).strip().zfill(10) for iss in issuers]
    pit_shares = dict(zip(all_ciks, _pit_shares(str(zip_path), all_ciks, DATA_CUTOFF)))
    for idx, iss in enumerate(issuers, 1):
        cik_norm = str(iss.get("cik", "")).strip().zfill(10)
        sym = str(iss.get("symbol") or "").strip()
        exchange = str(iss.get("exchange") or "")
        share_class = _derive_share_class(sym)

        if cik_norm in invalid_ciks:
            mres = {"terminal_market_status": "INVALID_OR_UNMAPPED_SYMBOL"}
        else:
            mres = _compute_ticker_market_metrics(market_frames.get(sym), spy_ret, spy_var)

        term_status = mres["terminal_market_status"]
        status_counter[term_status] += 1

        if mres.get("post_split_events"):
            post_cutoff_splits_reversed.append(
                {
                    "cik": cik_norm,
                    "symbol": sym,
                    "post_split_factor": mres["post_split_factor"],
                    "events": mres["post_split_events"],
                }
            )

        price_val = mres.get("current_price")
        adv_val = mres.get("adv_20d")
        beta_val = mres.get("beta")
        price_eff = mres.get("effective_at") or ""

        shares_val, shares_eff = pit_shares[cik_norm]
        if shares_val is not None:
            shares_available_count += 1

        mcap_val: Optional[float] = None
        mcap_eff = ""
        if price_val is not None and shares_val is not None:
            cand_mcap = float(price_val) * float(shares_val)
            if math.isfinite(cand_mcap) and cand_mcap > 0:
                mcap_val = cand_mcap
                mcap_eff = price_eff
                market_cap_available_count += 1

        field_specs = [
            (
                "current_price",
                price_val,
                "POINT_IN_TIME_VERIFIED" if price_val is not None else term_status,
                "USD",
                price_eff,
                "YFINANCE",
                "YFINANCE_HISTORICAL_DAILY_CLOSE_AUTO_ADJUST_FALSE",
                price_val is not None,
            ),
            (
                "adv_20d",
                adv_val,
                "POINT_IN_TIME_VERIFIED" if adv_val is not None else ("MISSING" if term_status == "AVAILABLE" else term_status),
                "USD",
                price_eff if adv_val is not None else "",
                "YFINANCE",
                "YFINANCE_HISTORICAL_DAILY_CLOSE_AUTO_ADJUST_FALSE",
                adv_val is not None,
            ),
            (
                "beta",
                beta_val,
                "POINT_IN_TIME_VERIFIED" if beta_val is not None else ("MISSING" if term_status == "AVAILABLE" else term_status),
                "RATIO",
                price_eff if beta_val is not None else "",
                "YFINANCE",
                f"YFINANCE_WEEKLY_RETURNS_VS_SPY_CUTOFF_{DATA_CUTOFF.replace('-', '_')}",
                beta_val is not None,
            ),
            (
                "shares_outstanding",
                shares_val,
                "POINT_IN_TIME_VERIFIED" if shares_val is not None else "MISSING",
                "SHARES",
                shares_eff or "",
                "SEC_EDGAR",
                f"SEC_COMPANYFACTS_ZIP_FILED_LE_{DATA_CUTOFF.replace('-', '_')}",
                shares_val is not None,
            ),
            (
                "market_cap",
                mcap_val,
                "POINT_IN_TIME_VERIFIED" if mcap_val is not None else "NOT_POINT_IN_TIME_VERIFIED",
                "USD",
                mcap_eff,
                "DERIVED_FROM_POINT_IN_TIME_INPUTS",
                "PRICE_X_POINT_IN_TIME_SHARES",
                mcap_val is not None,
            ),
        ]

        for cls in other_classes.get(cik_norm, []):
            cres = _compute_ticker_market_metrics(market_frames.get(cls), spy_ret, spy_var)
            cp = cres.get("current_price")
            field_specs.append(("class_price", cp, "POINT_IN_TIME_VERIFIED" if cp is not None else cres["terminal_market_status"],
                                "USD", cres.get("effective_at") or "", "YFINANCE",
                                f"YFINANCE_HISTORICAL_DAILY_CLOSE_AUTO_ADJUST_FALSE|{cls}", cp is not None))
        for field_id, val, fstatus, curr, eff_at, prov, src, pit_ok in field_specs:
            rows.append(
                {
                    "cik": cik_norm,
                    "canonical_ticker": sym,
                    "data_cutoff": DATA_CUTOFF,
                    "field_id": field_id,
                    "value": float(val) if val is not None else None,
                    "status": fstatus,
                    "terminal_market_status": term_status,
                    "currency": curr,
                    "exchange": exchange,
                    "share_class": src.split("|", 1)[1] if field_id == "class_price" else share_class,
                    "effective_at": eff_at,
                    "retrieved_at": retrieved_at,
                    "provider": prov,
                    "source": src,
                    "source_identifier": f"{sym}|{cik_norm}",
                    "point_in_time_verified": bool(pit_ok),
                }
            )

        if idx % 1000 == 0 or idx == len(issuers):
            logger.info(f"Processed SEC shares + market assembly: {idx}/{len(issuers)}")

    df_out = pd.DataFrame(rows)
    table = pa.Table.from_pandas(df_out, schema=PARQUET_SCHEMA, preserve_index=False)
    pq.write_table(table, parquet_path, compression="snappy")

    max_eff = str(df_out.loc[df_out["effective_at"] != "", "effective_at"].max() or "")
    total_reconciled = sum(status_counter.values())
    if total_reconciled != len(issuers):
        raise RuntimeError(f"Terminal market status reconciliation failed: {total_reconciled} != {len(issuers)}")
    if max_eff > DATA_CUTOFF:
        raise RuntimeError(f"Point-in-time violation: max effective_at {max_eff} > {DATA_CUTOFF}")
    logger.info(
        f"Market data snapshot written: {parquet_path} (rows={len(df_out)}, "
        f"status_counts={dict(status_counter)}, post-cutoff splits reversed={len(post_cutoff_splits_reversed)})"
    )
    return parquet_path
