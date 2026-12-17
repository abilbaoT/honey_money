"""Producer of the unified corporate splits registry: data/corporate_actions/splits.json.

Combines:
1. Yahoo Finance daily history (`Stock Splits` + first trading date) for listed issuers,
   seeded from any local study price cache and cached compactly in data/cache/splits_yahoo.parquet.
2. SEC EDGAR XBRL split conversion ratio tags and comparative share restatements across all
   issuers in companyfacts.zip (both listed and delisted companies).

Run via `federales fetch splits [--offline] [--refresh] [--cutoff YYYY-MM-DD]`.
"""
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import zipfile

import pandas as pd

from src.financials.config import load_config, param
from src.financials.splits import (
    clear_cache,
    reconcile_company_events,
    registry_path,
)
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

PERIODIC_FORMS = frozenset({"10-K", "10-K/A", "10-KT", "10-KT/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F", "40-F/A"})
YAHOO_START = "2009-01-01"


def yahoo_cache_path() -> Path:
    p = settings.CACHE_DIR / "splits_yahoo.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------------------
# Yahoo compact splits + first-trade cache
# ---------------------------------------------------------------------------

def _extract_from_price_parquet(path: Path) -> pd.DataFrame:
    """Extracts compact (ticker, first_trade_date, last_trade_date, split_date, ratio) from a study prices parquet."""
    cols = ["date", "ticker", "close", "split"]
    try:
        df = pd.read_parquet(path, columns=cols)
    except Exception:
        return pd.DataFrame(columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])
    if df.empty:
        return pd.DataFrame(columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])

    valid = df.dropna(subset=["date", "close"])
    if valid.empty:
        return pd.DataFrame(columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])

    bounds = valid.groupby("ticker")["date"].agg(["min", "max"])
    bounds["first_trade_date"] = bounds["min"].dt.strftime("%Y-%m-%d")
    bounds["last_trade_date"] = bounds["max"].dt.strftime("%Y-%m-%d")
    meta = bounds[["first_trade_date", "last_trade_date"]].to_dict("index")

    sp = df[(df["split"].notna()) & (df["split"] != 0.0) & (df["split"] != 1.0) & (df["date"].notna())].copy()
    sp["split_date"] = pd.to_datetime(sp["date"]).dt.strftime("%Y-%m-%d")

    rows: List[Dict[str, Any]] = []
    has_split = set()
    for r in sp[["ticker", "split_date", "split"]].itertuples(index=False):
        t = str(r.ticker).upper()
        m = meta.get(r.ticker) or meta.get(t)
        if not m:
            continue
        has_split.add(t)
        rows.append({
            "ticker": t,
            "first_trade_date": m["first_trade_date"],
            "last_trade_date": m["last_trade_date"],
            "split_date": r.split_date,
            "ratio": float(r.split),
        })
    for t_raw, m in meta.items():
        t = str(t_raw).upper()
        if t not in has_split:
            rows.append({
                "ticker": t,
                "first_trade_date": m["first_trade_date"],
                "last_trade_date": m["last_trade_date"],
                "split_date": "",
                "ratio": 0.0,
            })
    return pd.DataFrame(rows)


def _download_yahoo_splits(symbols: Sequence[str], start: str, chunk: int = 100) -> pd.DataFrame:
    """Downloads Yahoo OHLC+actions in batches and returns compact split + trade-date rows."""
    import yfinance as yf

    syms = sorted({s.upper() for s in symbols if s and not any(ch.isspace() for ch in s)})
    if not syms:
        return pd.DataFrame(columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])

    rows: List[Dict[str, Any]] = []
    seen: set = set()
    for i in range(0, len(syms), chunk):
        part = syms[i:i + chunk]
        try:
            df = yf.download(
                part if len(part) > 1 else part[0],
                start=start,
                interval="1d",
                auto_adjust=False,
                actions=True,
                group_by="ticker",
                progress=False,
                threads=True,
            )
        except Exception as e:
            logger.warning(f"Yahoo splits batch {i // chunk + 1}: {e}")
            continue
        if df is None or df.empty:
            continue
        is_multi = isinstance(df.columns, pd.MultiIndex)
        lvl0 = set(df.columns.get_level_values(0)) if is_multi else set()
        for s in part:
            sub = df[s] if (is_multi and s in lvl0) else (df if (not is_multi and len(part) == 1) else None)
            if sub is None or "Close" not in sub:
                continue
            close = sub["Close"].dropna()
            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0].dropna()
            if close.empty:
                continue
            idx = pd.to_datetime(close.index).tz_localize(None)
            first_d = idx.min().strftime("%Y-%m-%d")
            last_d = idx.max().strftime("%Y-%m-%d")
            seen.add(s)
            added_split = False
            if "Stock Splits" in sub:
                sc = sub["Stock Splits"]
                if isinstance(sc, pd.DataFrame):
                    sc = sc.iloc[:, 0]
                sc = sc.dropna()
                sc = sc[(sc != 0.0) & (sc != 1.0)]
                if not sc.empty:
                    sc.index = pd.to_datetime(sc.index).tz_localize(None)
                    for dt, val in sc.items():
                        fv = float(val)
                        if math.isfinite(fv) and fv > 0 and abs(fv - 1.0) >= 1e-4:
                            rows.append({
                                "ticker": s,
                                "first_trade_date": first_d,
                                "last_trade_date": last_d,
                                "split_date": dt.strftime("%Y-%m-%d"),
                                "ratio": fv,
                            })
                            added_split = True
            if not added_split:
                rows.append({
                    "ticker": s,
                    "first_trade_date": first_d,
                    "last_trade_date": last_d,
                    "split_date": "",
                    "ratio": 0.0,
                })
        if (i // chunk + 1) % 5 == 0:
            logger.info(f"  yahoo splits: {min(i + chunk, len(syms))}/{len(syms)} symbols queried, {len(seen)} with history")
        time.sleep(0.25)

    return pd.DataFrame(rows, columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])


def _merge_yahoo_frames(base: pd.DataFrame, extra: pd.DataFrame) -> pd.DataFrame:
    """Merges two compact Yahoo split tables, preserving earliest first_trade_date, latest last_trade_date, and all splits."""
    if base.empty:
        return extra.copy()
    if extra.empty:
        return base.copy()
    comb = pd.concat([base, extra], ignore_index=True)
    comb["ticker"] = comb["ticker"].astype(str).str.upper()
    comb["split_date"] = comb["split_date"].fillna("").astype(str)
    comb["ratio"] = comb["ratio"].fillna(0.0).astype(float)

    valid_first = comb[comb["first_trade_date"].astype(str).str.len() >= 10].groupby("ticker")["first_trade_date"].min()
    valid_last = comb[comb["last_trade_date"].astype(str).str.len() >= 10].groupby("ticker")["last_trade_date"].max()

    splits = comb[comb["split_date"].str.len() >= 10].drop_duplicates(subset=["ticker", "split_date"], keep="last")
    has_split = set(splits["ticker"])

    rows: List[Dict[str, Any]] = []
    for r in splits.itertuples(index=False):
        t = r.ticker
        rows.append({
            "ticker": t,
            "first_trade_date": valid_first.get(t, r.first_trade_date),
            "last_trade_date": valid_last.get(t, r.last_trade_date),
            "split_date": r.split_date,
            "ratio": float(r.ratio),
        })
    for t in sorted(set(comb["ticker"]) - has_split):
        rows.append({
            "ticker": t,
            "first_trade_date": valid_first.get(t, ""),
            "last_trade_date": valid_last.get(t, ""),
            "split_date": "",
            "ratio": 0.0,
        })
    return pd.DataFrame(rows, columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])


STALE_AFTER_DAYS = 5          # a cached history ending this many days before the cutoff is topped up
STALE_MAX_LOOKBACK_DAYS = 400  # older histories (halted or delisted symbols) are left as they are


def _stale_tickers(df: pd.DataFrame, tickers: set, cutoff: str) -> List[Tuple[str, str]]:
    """[(ticker, last cached session)] of the cached tickers whose history ends at least STALE_AFTER_DAYS before
    the cutoff, each judged on its own date (not on the newest ticker of the cache)."""
    if df.empty or not tickers:
        return []
    d_cut = date.fromisoformat(cutoff[:10])
    last = df[df["last_trade_date"].astype(str).str.len() >= 10].groupby("ticker")["last_trade_date"].max()
    out = []
    for t, d in last.items():
        if t not in tickers:
            continue
        age = (d_cut - date.fromisoformat(str(d)[:10])).days
        if STALE_AFTER_DAYS <= age <= STALE_MAX_LOOKBACK_DAYS:
            out.append((str(t), str(d)[:10]))
    return sorted(out)


def load_yahoo_map(
    symbols: Sequence[str],
    cutoff: str = "",
    online: bool = True,
    refresh: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Returns {TICKER: {'first_trade_date': str|None, 'last_trade_date': str|None, 'splits': [(date, ratio)]}}."""
    cache_p = yahoo_cache_path()
    df = pd.read_parquet(cache_p) if cache_p.is_file() else pd.DataFrame(
        columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"]
    )
    changed = False

    # Seed from any local study price parquet caches (free, already on disk)
    study_dir = settings.CACHE_DIR / "study"
    if study_dir.is_dir():
        cached_syms = set(df["ticker"].astype(str).str.upper()) if not df.empty else set()
        for p in sorted(study_dir.glob("prices_*.parquet")):
            part = _extract_from_price_parquet(p)
            if not part.empty:
                new_syms = set(part["ticker"]) - cached_syms
                if new_syms or df.empty:
                    df = _merge_yahoo_frames(df, part)
                    cached_syms = set(df["ticker"])
                    changed = True

    if online and symbols:
        want = sorted({s.upper() for s in symbols if s})
        cached_syms = set(df["ticker"].astype(str).str.upper()) if not df.empty else set()
        missing = want if refresh else [s for s in want if s not in cached_syms]
        if missing:
            logger.info(f"Downloading Yahoo split history since {YAHOO_START} for {len(missing)} tickers...")
            dl = _download_yahoo_splits(missing, start=YAHOO_START, chunk=100)
            if not dl.empty:
                df = _merge_yahoo_frames(df, dl)
                changed = True
            # Mark queried symbols with no Yahoo history so offline/repeat runs know they were checked
            found = set(dl["ticker"]) if not dl.empty else set()
            unfound = [s for s in missing if s not in found and s not in cached_syms]
            if unfound:
                empty_rows = pd.DataFrame({
                    "ticker": unfound, "first_trade_date": "", "last_trade_date": "", "split_date": "", "ratio": 0.0,
                })
                df = _merge_yahoo_frames(df, empty_rows)
                changed = True
        stale = [] if (refresh or not cutoff) else _stale_tickers(df, set(want) - set(missing), cutoff)
        if stale:
            # Incremental top-up of the tickers already cached (also when new tickers were downloaded above):
            # only the window since the oldest cached session of the stale tickers, so a recent split is not missed.
            inc_start = (date.fromisoformat(min(last for _, last in stale)) - timedelta(days=14)).isoformat()
            logger.info(f"Refreshing recent Yahoo splits since {inc_start} for {len(stale)} tickers...")
            dl = _download_yahoo_splits([t for t, _ in stale], start=inc_start, chunk=100)
            if not dl.empty:
                df = _merge_yahoo_frames(df, dl)
                changed = True

    if changed and not df.empty:
        df.to_parquet(cache_p, index=False)

    out: Dict[str, Dict[str, Any]] = {}
    if df.empty:
        return out
    for t, g in df.groupby("ticker"):
        ft = str(g["first_trade_date"].iloc[0] or "")
        lt = str(g["last_trade_date"].iloc[0] or "")
        if not ft:
            continue
        sp_rows = g[g["split_date"].astype(str).str.len() >= 10]
        splits = sorted((str(r.split_date)[:10], float(r.ratio)) for r in sp_rows.itertuples(index=False))
        out[str(t).upper()] = {"first_trade_date": ft[:10], "last_trade_date": lt[:10], "splits": splits}
    return out


# ---------------------------------------------------------------------------
# Parallel SEC companyfacts scanner & reconciliation
# ---------------------------------------------------------------------------

_WORKER: Dict[str, Any] = {}


def _worker_init(zip_path: str) -> None:
    _WORKER.clear()
    _WORKER["zip_path"] = zip_path
    cfg = load_config()
    _WORKER["split_tags"] = [tuple(q.split(":")) for q in param("split_ratio_tags")]
    _WORKER["share_tags"] = []
    for cname in ("shares_diluted_weighted_avg", "shares_basic_weighted_avg"):
        c = cfg.concepts[cname]
        for tax, tags in c.tags.items():
            for tag in tags:
                _WORKER["share_tags"].append((tax, tag))


def _extract_sec_inputs(data: Dict[str, Any]) -> Tuple[List[dict], List[dict], Optional[str]]:
    root = data.get("facts", {})
    split_raw: List[dict] = []
    for tax, tag in _WORKER["split_tags"]:
        node = root.get(tax, {}).get(tag)
        if not node:
            continue
        for arr in node.get("units", {}).values():
            for u in arr:
                if u.get("val") is None or not u.get("end"):
                    continue
                form = str(u.get("form") or "")
                if form not in PERIODIC_FORMS and form != "8-K":
                    continue
                split_raw.append({
                    "val": float(u["val"]),
                    "start": u.get("start") if u.get("start") and u.get("start") != u["end"] else None,
                    "end": u["end"],
                    "filed": str(u.get("filed") or "")[:10],
                    "form": form,
                    "source_tag": tag,
                })

    share_raw: List[dict] = []
    for tax, tag in _WORKER["share_tags"]:
        node = root.get(tax, {}).get(tag)
        if not node:
            continue
        for unit, arr in node.get("units", {}).items():
            if unit != "shares":
                continue
            for u in arr:
                if u.get("val") is None or not u.get("end"):
                    continue
                form = str(u.get("form") or "")
                if form not in PERIODIC_FORMS:
                    continue
                share_raw.append({
                    "val": float(u["val"]),
                    "start": u.get("start") if u.get("start") and u.get("start") != u["end"] else None,
                    "end": u["end"],
                    "filed": str(u.get("filed") or "")[:10],
                    "form": form,
                    "source_tag": tag,
                })

    # Earliest periodic filing date (10-K/10-Q/20-F/40-F) to distinguish IPOs from relistings
    earliest = ""
    for tax in ("dei", "us-gaap", "ifrs-full"):
        tnode = root.get(tax, {})
        for tag in ("EntityCommonStockSharesOutstanding", "Assets", "NetIncomeLoss", "ProfitLoss",
                    "WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic"):
            node = tnode.get(tag)
            if not node:
                continue
            for arr in node.get("units", {}).values():
                for u in arr:
                    if str(u.get("form") or "") in PERIODIC_FORMS:
                        fd = str(u.get("filed") or "")[:10]
                        if fd and (not earliest or fd < earliest):
                            earliest = fd
    return split_raw, share_raw, (earliest or None)


def _scan_chunk(args) -> List[Tuple[str, Optional[Dict[str, Any]]]]:
    items, cutoff = args
    if "zip" not in _WORKER:
        _WORKER["zip"] = zipfile.ZipFile(_WORKER["zip_path"], "r")
    zf = _WORKER["zip"]
    out: List[Tuple[str, Optional[Dict[str, Any]]]] = []
    for filename, cik, ticker, y_splits, y_first, sib_firsts in items:
        try:
            with zf.open(filename) as f:
                data = json.load(f)
            split_raw, share_raw, earliest = _extract_sec_inputs(data)
            rec = reconcile_company_events(
                cik=cik,
                ticker=ticker,
                yahoo_splits=y_splits,
                yahoo_first_trade=y_first,
                sibling_first_trades=sib_firsts,
                xbrl_split_facts=split_raw,
                share_facts=share_raw,
                earliest_sec_filing=earliest,
                cutoff=cutoff,
            )
            if rec["events"] or rec["ipo_date"] or rec["discrepancies"]:
                out.append((cik, rec))
            else:
                out.append((cik, None))
        except Exception as e:   # one broken company never stops the scan; it is counted and reported
            out.append((cik, f"{type(e).__name__}: {e}"))
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _latest_universe(cutoff: str = "") -> List[dict]:
    from src.fetch.sec_universe import latest_universe_date, load_universe

    # Newest snapshot on or before the cutoff; without one, the newest there is.
    day = latest_universe_date(cutoff or "9999-12-31") or latest_universe_date("9999-12-31")
    return load_universe(day) if day else []


def run(
    cutoff: str = "",
    online: bool = True,
    refresh: bool = False,
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Builds and writes data/corporate_actions/splits.json for all issuers in companyfacts.zip."""
    from src.financials.store import require_companyfacts_zip
    from src.screening.parallel import chunked, parallel_map

    require_companyfacts_zip()
    universe = _latest_universe(cutoff)

    cik_info: Dict[str, Dict[str, Any]] = {}
    all_syms: List[str] = []
    for u in universe:
        cik = str(u.get("cik") or "").strip().zfill(10)
        sym = str(u.get("symbol") or u.get("ticker") or "").upper()
        classes = [str(c).upper() for c in (u.get("classes_included") or ([sym] if sym else [])) if c]
        if not cik or cik == "0000000000":
            continue
        rec = cik_info.setdefault(cik, {"ticker": sym, "classes": []})
        if sym and not rec["ticker"]:
            rec["ticker"] = sym
        for c in classes:
            if c not in rec["classes"]:
                rec["classes"].append(c)
        all_syms.extend(classes)

    yahoo_map = load_yahoo_map(all_syms, cutoff=cutoff, online=online, refresh=refresh)
    logger.info(f"Yahoo split history ready for {len(yahoo_map)} tickers; scanning {settings.FACTS_ZIP_PATH}...")

    tasks: List[Tuple[str, str, str, Optional[List[Tuple[str, float]]], Optional[str], List[str]]] = []
    with zipfile.ZipFile(settings.FACTS_ZIP_PATH, "r") as zf:
        for info in zf.infolist():
            fn = info.filename
            if not (fn.startswith("CIK") and fn.endswith(".json")):
                continue
            cik = fn[3:-5].zfill(10)
            u = cik_info.get(cik)
            if u:
                primary = u["ticker"]
                classes = u["classes"] or ([primary] if primary else [])
                # For multi-class issuers (e.g. Class A vs newer Class C), pick the class with the earliest
                # Yahoo history (tie-break: more splits, then primary symbol) so pre-distribution splits are kept.
                candidates = [c for c in classes if c in yahoo_map]
                if candidates:
                    used_sym = min(
                        candidates,
                        key=lambda c: (
                            max(yahoo_map[c].get("first_trade_date") or "9999-99-99", "2010-01-15"),
                            0 if c == primary else 1,
                            -len(yahoo_map[c].get("splits") or []),
                            c,
                        ),
                    )
                    y_entry = yahoo_map[used_sym]
                else:
                    used_sym = primary
                    y_entry = None
                y_splits = y_entry["splits"] if y_entry is not None else None
                y_first = y_entry["first_trade_date"] if y_entry is not None else None
                sib_firsts = [
                    yahoo_map[c]["first_trade_date"]
                    for c in classes
                    if c != used_sym and c in yahoo_map and yahoo_map[c].get("first_trade_date")
                ]
                tasks.append((fn, cik, primary, y_splits, y_first, sib_firsts))
            else:
                tasks.append((fn, cik, "", None, None, []))

    by_cik: Dict[str, Dict[str, Any]] = {}
    failed: Dict[str, str] = {}
    scanned = 0
    chunks = [(c, cutoff) for c in chunked(tasks)]
    for res in parallel_map(_scan_chunk, chunks, initializer=_worker_init, initargs=(str(settings.FACTS_ZIP_PATH),)):
        for cik, rec in res:
            scanned += 1
            if isinstance(rec, str):
                failed[cik] = rec
            elif rec is not None:
                by_cik[cik] = rec
    if failed:
        sample = "; ".join(f"{k}: {v}" for k, v in list(sorted(failed.items()))[:5])
        logger.warning(f"Split scan failed for {len(failed)} companies (the extraction falls back to SEC-only discovery): {sample}")

    dest = registry_path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "complete": True,
        "cutoff": cutoff or date.today().isoformat(),
        "stats": {
            "scanned_ciks": scanned,
            "yahoo_tickers": len(yahoo_map),
            "ciks_with_records": len(by_cik),
            "total_events": sum(len(r["events"]) for r in by_cik.values()),
            "sec_events": sum(1 for r in by_cik.values() for e in r["events"] if e["event_type"] != "spinoff"),
            "excluded_spinoffs": sum(1 for r in by_cik.values() for e in r["events"] if e["event_type"] == "spinoff"),
            "ipos_detected": sum(1 for r in by_cik.values() if r.get("ipo_date")),
            "discrepancies": sum(len(r["discrepancies"]) for r in by_cik.values()),
            "scan_failures": len(failed),
        },
        "scan_failures": dict(sorted(failed.items())),
        "by_cik": dict(sorted(by_cik.items())),
    }
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    tmp.replace(dest)
    clear_cache()
    st = payload["stats"]
    logger.info(
        f"Splits registry written to {dest}: {st['scanned_ciks']} CIKs scanned, "
        f"{st['sec_events']} SEC split events, {st['excluded_spinoffs']} spin-offs excluded, "
        f"{st['ipos_detected']} IPOs detected, {st['discrepancies']} discrepancies."
    )
    return payload
