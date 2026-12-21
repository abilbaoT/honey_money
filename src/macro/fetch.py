"""Free daily market-climate data fetcher with local CSV cache (FRED + Yahoo Finance).

Never looks ahead of `cutoff`. In offline mode reads strictly from `data/cache/macro/`.
"""
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pandas as pd

from src.macro.config import load
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

SeriesPoints = List[Tuple[str, float]]  # ascending [(YYYY-MM-DD, value)]


def cache_dir() -> Path:
    d = settings.CACHE_DIR / "macro"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _is_fresh(path: Path, max_age_hours: float) -> bool:
    """A cached download is reused for `max_age_hours`, but never past the next US session close:
    an intraday file is stale as soon as the session it was taken in has closed."""
    from src.fetch.sessions import closed_since

    if not path.is_file():
        return False
    mtime = path.stat().st_mtime
    if datetime.now().timestamp() - mtime >= max_age_hours * 3600.0:
        return False
    return not closed_since(datetime.fromtimestamp(mtime).astimezone())


def _cache_path(key: str, cfg: Dict[str, Any]) -> Optional[Path]:
    if key in cfg["fred"]["series"]:
        return cache_dir() / f"fred_{cfg['fred']['series'][key]['id']}.csv"
    if key in cfg["yahoo"]["series"]:
        sym = cfg["yahoo"]["series"][key]["symbol"]
        return cache_dir() / f"yahoo_{sym.replace('^', '').replace('/', '_').upper()}.csv"
    return None


def series_downloads(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[str]]:
    """When each series was last downloaded (UTC, from its cache file), None when never."""
    c = cfg or load()
    out: Dict[str, Optional[str]] = {}
    for key in list(c["fred"]["series"]) + list(c["yahoo"]["series"]):
        path = _cache_path(key, c)
        out[key] = (datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
                    if path is not None and path.is_file() else None)
    return out


def _parse_csv(path: Path, cutoff: str) -> SeriesPoints:
    pts: SeriesPoints = []
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        dt, raw = parts[0].strip()[:10], parts[1].strip()
        if not dt or dt > cutoff or raw in ("", ".", "NaN", "nan", "None"):
            continue
        try:
            pts.append((dt, float(raw)))
        except ValueError:
            continue
    pts.sort(key=lambda x: x[0])
    return pts


def _write_csv(path: Path, pts: SeriesPoints) -> None:
    """Merges `pts` with any existing cached rows (preserving history beyond rolling vendor windows like ICE BofA 3y)."""
    merged: Dict[str, float] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines()[1:]:
            parts = line.split(",")
            if len(parts) >= 2 and parts[0].strip():
                try:
                    merged[parts[0].strip()[:10]] = float(parts[1].strip())
                except ValueError:
                    continue
    for dt, val in pts:
        merged[dt[:10]] = float(val)
    lines = ["date,value"] + [f"{dt},{val:.6f}" for dt, val in sorted(merged.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def fetch_fred(series_id: str, cutoff: str, online: bool = True) -> SeriesPoints:
    cfg = load()
    dest = cache_dir() / f"fred_{series_id}.csv"
    if online and not _is_fresh(dest, cfg["cache_max_age_hours"]):
        url = cfg["fred"]["base_url"].format(series_id=series_id)
        try:
            r = httpx.get(url, timeout=20.0, follow_redirects=True)
            r.raise_for_status()
            pts: SeriesPoints = []
            for line in r.text.splitlines()[1:]:
                parts = line.split(",")
                if len(parts) < 2 or parts[1].strip() in ("", "."):
                    continue
                try:
                    pts.append((parts[0].strip()[:10], float(parts[1].strip())))
                except ValueError:
                    continue
            if pts:
                _write_csv(dest, pts)
        except Exception as exc:
            logger.warning("FRED fetch failed for %s (%s); using cache if present.", series_id, exc)
    return _parse_csv(dest, cutoff) if dest.is_file() else []


def fetch_yahoo(symbol: str, cutoff: str, online: bool = True) -> SeriesPoints:
    cfg = load()
    from src.fetch.market_data import closed_cutoff
    cutoff = closed_cutoff(cutoff)
    safe = symbol.replace("^", "").replace("/", "_").upper()
    dest = cache_dir() / f"yahoo_{safe}.csv"
    if online and not _is_fresh(dest, cfg["cache_max_age_hours"]):
        try:
            import yfinance as yf

            start = (date.fromisoformat(cutoff) - timedelta(days=365 * (cfg["history_years"] + 1))).isoformat()
            end = (date.fromisoformat(cutoff) + timedelta(days=2)).isoformat()
            df = yf.download(symbol, start=start, end=end, progress=False, auto_adjust=False)
            if df is not None and not df.empty:
                close = df["Close"]
                if isinstance(close, pd.DataFrame):
                    close = close.iloc[:, 0]
                pts = [
                    (idx.strftime("%Y-%m-%d"), float(val))
                    for idx, val in close.items()
                    if pd.notna(val) and idx.strftime("%Y-%m-%d") <= cutoff
                ]
                if pts:
                    _write_csv(dest, pts)
        except Exception as exc:
            logger.warning("Yahoo fetch failed for %s (%s); using cache if present.", symbol, exc)
    return _parse_csv(dest, cutoff) if dest.is_file() else []


def load_all_series(cutoff: str, online: bool = True) -> Dict[str, SeriesPoints]:
    """Loads all configured FRED and Yahoo series up to `cutoff` (point-in-time)."""
    cfg = load()
    out: Dict[str, SeriesPoints] = {}
    for key, spec in cfg["fred"]["series"].items():
        out[key] = fetch_fred(spec["id"], cutoff, online=online)
    for key, spec in cfg["yahoo"]["series"].items():
        out[key] = fetch_yahoo(spec["symbol"], cutoff, online=online)
    return out


def nominal_gdp_by_year(cutoff: str, online: bool = True) -> Dict[int, float]:
    """Point-in-time US Nominal GDP in USD by calendar year from FRED `GDP` (billions USD, SAAR).

    FRED dates each quarter by its first day and BEA publishes the advance estimate about 30 days after
    the quarter ends (2025-Q1 on 30 April 2025, 119 days after 1 January): a quarter counts only when
    `release_lag_days` (config/macro.json) have passed since its first day. Releases delayed by a federal
    shutdown (2018-Q4, 2025-Q3) still leak for a few weeks, and the values are the latest vintage.
    Returns `{year: gdp_usd}` where each year's level is the mean of its available quarterly SAAR
    observations multiplied by 1e9.
    """
    spec = load()["fred"]["series"]["us_nominal_gdp"]
    pts = fetch_fred(spec["id"], cutoff, online=online)
    if not pts:
        return {}
    try:
        max_q_start = (date.fromisoformat(cutoff[:10]) - timedelta(days=int(spec["release_lag_days"]))).isoformat()
    except ValueError:
        max_q_start = cutoff[:10]
    by_yr: Dict[int, List[float]] = {}
    for dt, val in pts:
        if dt <= max_q_start and val > 0:
            try:
                by_yr.setdefault(int(dt[:4]), []).append(float(val) * 1e9)
            except ValueError:
                continue
    return {yr: sum(vs) / len(vs) for yr, vs in sorted(by_yr.items()) if vs}


def nominal_gdp_context(
    fy: int,
    cutoff: str,
    gdp_by_year: Optional[Dict[int, float]] = None,
    online: bool = False,
) -> Dict[str, Optional[float]]:
    """Return US nominal GDP level (USD) and 1y/3y/5y nominal CAGRs for fiscal year `fy`."""
    ymap = gdp_by_year if gdp_by_year is not None else nominal_gdp_by_year(cutoff, online=online)
    if not ymap:
        return {"gdp_usd": None, "gdp_g1": None, "gdp_g3": None, "gdp_g5": None}
    ref_yr = fy if fy in ymap else max((y for y in ymap if y <= fy), default=None)
    if ref_yr is None:
        return {"gdp_usd": None, "gdp_g1": None, "gdp_g3": None, "gdp_g5": None}
    cur = ymap[ref_yr]

    def _cagr(n: int) -> Optional[float]:
        prev = ymap.get(ref_yr - n)
        if prev and prev > 0 and cur > 0:
            return (cur / prev) ** (1.0 / n) - 1.0
        return None

    return {
        "gdp_usd": cur,
        "gdp_g1": _cagr(1),
        "gdp_g3": _cagr(3),
        "gdp_g5": _cagr(5),
    }


def fetch_finnhub_general(cutoff: str, online: bool = True) -> List[Dict[str, Any]]:
    """Fetches general market/macro headlines from Finnhub (1 request, cached locally per cutoff).

    Returns up to `news.max_headlines` deduplicated items dated on or before `cutoff`:
    `[{"id": "N1", "date": "YYYY-MM-DD", "source": "...", "headline": "...", "summary": "..."}]`.
    Returns `[]` cleanly if no API key is configured and no cache exists.
    """
    cfg = load()
    ncfg = cfg["news"]
    dest = cache_dir() / f"finnhub_general_{cutoff}.json"
    if online and not _is_fresh(dest, cfg["cache_max_age_hours"]):
        api_key = os.getenv(ncfg["key_env"])
        if api_key:
            for attempt in range(3):
                try:
                    r = httpx.get(
                        ncfg["url"],
                        params={"category": ncfg["category"]},
                        headers={"X-Finnhub-Token": api_key},
                        timeout=20.0,
                        follow_redirects=True,
                    )
                    if r.status_code == 429 and attempt < 2:
                        time.sleep(2 * (attempt + 1))
                        continue
                    r.raise_for_status()
                    rows = r.json()
                    if isinstance(rows, list):
                        dest.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
                    break
                except Exception as exc:
                    logger.warning("Finnhub general news fetch failed (%s); using cache if present.", exc)
                    break

    if not dest.is_file():
        return []
    try:
        raw = json.loads(dest.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []

    seen: set = set()
    out: List[Dict[str, Any]] = []
    max_n = int(ncfg["max_headlines"])
    max_sum = int(ncfg["summary_chars"])
    for item in sorted(raw, key=lambda x: -(x.get("datetime") or 0)):
        ts = item.get("datetime")
        if not ts:
            continue
        dt = date.fromtimestamp(int(ts)).isoformat()
        headline = (item.get("headline") or "").strip()
        if dt > cutoff or not headline or headline.lower() in seen:
            continue
        seen.add(headline.lower())
        summary = " ".join((item.get("summary") or "").split())[:max_sum]
        out.append({
            "id": f"N{len(out) + 1}",
            "date": dt,
            "source": (item.get("source") or "").strip(),
            "headline": headline,
            "summary": summary,
        })
        if len(out) >= max_n:
            break
    return out
