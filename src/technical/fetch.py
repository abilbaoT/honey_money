"""Daily OHLCV market-data fetcher with local CSV cache (Twelve Data primary + Yahoo Finance fallback).

Zero extra SDK dependencies (uses `requests` + `yfinance`, both already pinned in federales).
Never looks ahead of `cutoff`. Offline mode also accepts the portfolio OHLCV cache.
"""
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from src.screening.config.settings import settings
from src.technical.config import load

logger = logging.getLogger(__name__)


def cache_dir() -> Path:
    d = settings.CACHE_DIR / "technical"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _is_fresh(path: Path, max_age_hours: float) -> bool:
    if not path.is_file():
        return False
    age_sec = datetime.now().timestamp() - path.stat().st_mtime
    return age_sec < max_age_hours * 3600.0


def _safe_name(symbol: str) -> str:
    return symbol.replace("^", "").replace("/", "_").replace(".", "-").upper()


def _session_dates(labels: pd.Series) -> pd.Series:
    # Provider daily labels represent exchange dates, including across UTC offset changes.
    return pd.to_datetime(labels.astype(str).str[:10], format="%Y-%m-%d", errors="coerce")


def validate_ohlcv(df: pd.DataFrame) -> Tuple[str, List[str], pd.DataFrame]:
    """Validates and normalizes daily OHLCV DataFrame (columns: datetime, open, high, low, close, volume)."""
    warnings: List[str] = []
    if df is None or df.empty:
        return "INVALID", ["Sin datos OHLCV disponibles"], pd.DataFrame()

    out = df.copy()
    if "datetime" not in out.columns:
        if isinstance(out.index, pd.DatetimeIndex) or out.index.name in ("datetime", "Date", "date"):
            out = out.reset_index()
            out = out.rename(columns={out.columns[0]: "datetime"})
        else:
            return "INVALID", ["Falta columna datetime"], pd.DataFrame()

    out["datetime"] = _session_dates(out["datetime"])
    out = out.dropna(subset=["datetime"]).sort_values("datetime", kind="stable")

    if out["datetime"].duplicated().any():
        dups = int(out["datetime"].duplicated().sum())
        warnings.append(f"Se eliminaron {dups} fechas duplicadas")
        out = out.drop_duplicates(subset=["datetime"], keep="last")

    required = ["open", "high", "low", "close", "volume"]
    for col in required:
        if col not in out.columns:
            return "INVALID", [f"Falta columna obligatoria {col}"], pd.DataFrame()
        out[col] = pd.to_numeric(out[col], errors="coerce")

    out[required] = out[required].replace([np.inf, -np.inf], np.nan)
    na_rows = out[["open", "high", "low", "close"]].isna().any(axis=1)
    if na_rows.any():
        warnings.append(f"Se descartaron {int(na_rows.sum())} sesiones con precios vacíos")
        out = out[~na_rows].copy()
    out["volume"] = out["volume"].fillna(0.0).clip(lower=0.0)

    if out.empty:
        return "INVALID", ["Todas las sesiones tenían precios vacíos"], pd.DataFrame()

    bad_prices = (out[["open", "high", "low", "close"]] <= 0).any(axis=1)
    if bad_prices.any():
        return "INVALID", ["Se detectaron precios <= 0"], pd.DataFrame()

    # Minor provider rounding quirks (e.g. high < max(open, close) by 1 cent) -> clamp & warn
    oc_max = out[["open", "close"]].max(axis=1)
    oc_min = out[["open", "close"]].min(axis=1)
    inconsistent = (out["high"] < oc_max) | (out["low"] > oc_min) | (out["high"] < out["low"])
    if inconsistent.any():
        warnings.append(f"Ajuste menor de coherencia OHLC en {int(inconsistent.sum())} sesiones")
        out["high"] = out[["high", "open", "close", "low"]].max(axis=1)
        out["low"] = out[["low", "open", "close", "high"]].min(axis=1)

    out = out[["datetime", "open", "high", "low", "close", "volume"]].reset_index(drop=True)
    status = "VALID_WITH_WARNINGS" if warnings else "VALID"
    return status, warnings, out


def _fetch_twelvedata(symbol: str, cfg: Dict[str, Any]) -> Optional[pd.DataFrame]:
    dcfg = cfg["data"]
    api_key = os.getenv(dcfg["twelvedata_key_env"], "").strip()
    if not api_key:
        return None
    try:
        r = requests.get(
            dcfg["twelvedata_url"],
            params={
                "symbol": symbol,
                "interval": "1day",
                "outputsize": int(dcfg["outputsize"]),
                "order": "asc",
            },
            headers={"Authorization": f"apikey {api_key}"},
            timeout=25,
        )
        r.raise_for_status()
        payload = r.json()
        if not isinstance(payload, dict) or payload.get("status") == "error" or not payload.get("values"):
            msg = payload.get("message") if isinstance(payload, dict) else "unexpected response"
            logger.warning("Twelve Data returned no bars for %s: %s", symbol, msg)
            return None
        df = pd.DataFrame(payload["values"])
        if "volume" not in df.columns:
            df["volume"] = 0.0
        return df[["datetime", "open", "high", "low", "close", "volume"]]
    except Exception as exc:
        logger.warning("Twelve Data fetch failed for %s (%s); will try fallback.", symbol, exc)
        return None


def _fetch_yfinance(symbol: str, cutoff: str, cfg: Dict[str, Any]) -> Optional[pd.DataFrame]:
    dcfg = cfg["data"]
    try:
        import yfinance as yf

        start = (date.fromisoformat(cutoff) - timedelta(days=365 * (int(dcfg["history_years"]) + 1))).isoformat()
        end = (date.fromisoformat(cutoff) + timedelta(days=2)).isoformat()
        raw = yf.download(symbol, start=start, end=end, progress=False, auto_adjust=False)
        if raw is None or raw.empty:
            return None
        if isinstance(raw.columns, pd.MultiIndex):
            raw.columns = raw.columns.get_level_values(0)
        df = raw.reset_index()
        df.columns = [str(c).lower() for c in df.columns]
        if "date" in df.columns and "datetime" not in df.columns:
            df = df.rename(columns={"date": "datetime"})
        if "volume" not in df.columns:
            df["volume"] = 0.0
        return df[["datetime", "open", "high", "low", "close", "volume"]]
    except Exception as exc:
        logger.warning("Yahoo Finance fetch failed for %s (%s).", symbol, exc)
        return None


def cached_end(path: Path) -> Optional[pd.Timestamp]:
    if path.is_file():
        try:
            last = _session_dates(pd.read_csv(path, usecols=["datetime"])["datetime"]).max()
            return None if pd.isna(last) else last
        except (OSError, ValueError):
            pass
    return None


def fetch_daily_ohlcv(symbol: str, cutoff: str, online: bool = True,
                      cfg: Optional[Dict[str, Any]] = None) -> Tuple[pd.DataFrame, str, str, List[str]]:
    """Loads daily OHLCV for `symbol` strictly up to `cutoff`.

    Returns `(df_daily, provider_name, quality_status, quality_warnings)`.
    """
    c = cfg or load()
    safe = _safe_name(symbol)
    root = cache_dir() if online else settings.CACHE_DIR / "technical"
    csv_path = root / f"{safe}_daily.csv"
    meta_path = root / f"{safe}_meta.json"
    from src.fetch.market_data import closed_cutoff
    cutoff = closed_cutoff(cutoff)
    limit = pd.Timestamp(cutoff)

    def usable(raw):
        status, warnings, bars = validate_ohlcv(raw)
        if not bars.empty:
            bars = bars[bars["datetime"] <= limit].reset_index(drop=True)
        return bars, status, warnings

    def cached(path):
        if path.is_file():
            try:
                raw = pd.read_csv(path)
                if "datetime" not in raw:
                    raw = raw.rename(columns={"date": "datetime"})
                return usable(raw)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Cannot read OHLCV for %s: %s", symbol, exc)
        return pd.DataFrame(), "INVALID", []

    bars, status, warnings = cached(csv_path)
    provider = "CACHE"
    if not bars.empty and meta_path.is_file():
        try:
            provider = json.loads(meta_path.read_text(encoding="utf-8")).get("provider", provider)
        except (OSError, ValueError, AttributeError):
            pass
    if online and (bars.empty or not _is_fresh(csv_path, float(c["data"]["cache_max_age_hours"]))
                   or (limit - bars["datetime"].iloc[-1]).days > 4):
        for prov in c["data"]["provider_priority"]:
            if prov == "TWELVE_DATA":
                raw = _fetch_twelvedata(symbol, c)
            elif prov == "YFINANCE":
                raw = _fetch_yfinance(symbol, cutoff, c)
            else:
                continue
            fresh, quality, notes = usable(raw)
            if fresh.empty or (not bars.empty and fresh.datetime.iloc[-1] < bars.datetime.iloc[-1]):
                continue
            # A historical request must not truncate an existing, newer cache.
            existing = cached_end(csv_path)
            if existing is None or existing <= limit:
                fresh.to_csv(csv_path, index=False)
                meta_path.write_text(json.dumps({
                    "symbol": symbol, "provider": prov, "rows": len(fresh),
                    "fetched_at": datetime.now().isoformat(timespec="seconds"),
                }, indent=2), encoding="utf-8")
            return fresh, prov, quality, notes

    if not bars.empty:
        return bars, provider, status, warnings
    # Same split-adjusted OHLCV basis as monitoring. Never synthesize candles from closes.
    backup, quality, notes = cached(settings.CACHE_DIR / "portfolio" / f"{safe}_market.csv")
    if not backup.empty:
        return backup, "PORTFOLIO", quality, notes
    return pd.DataFrame(), "NONE", "INVALID", warnings or [f"Sin barras para {symbol} hasta {cutoff}"]
