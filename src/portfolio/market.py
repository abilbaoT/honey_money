"""US company resolution (SEC EDGAR universe), batch prices/splits/dividends and daily EUR/USD.

Zero extra pip dependencies: uses yfinance (auto_adjust=False, actions=True so Close is split-adjusted
only without distorting historical valuations by dividends, while Dividends and Stock Splits are
returned cleanly) + FRED DEXUSEU CSV fallback via httpx for historical EUR/USD.
All series are cached locally in data/cache/portfolio/ and strictly sliced to <= cutoff.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx
import pandas as pd

from src import i18n
from src.db import upsert
from src.portfolio.config import load
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)


def cache_dir() -> Path:
    d = settings.CACHE_DIR / "portfolio"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_name(symbol: str) -> str:
    return symbol.replace("^", "").replace("/", "_").replace("=", "_").replace(".", "-").upper()


def _is_fresh(path: Path, max_age_hours: float) -> bool:
    if not path.is_file():
        return False
    return (datetime.now().timestamp() - path.stat().st_mtime) < max_age_hours * 3600.0


# ---------------------------------------------------------------------------
# Industry classification (FF12 + FF48) & US SEC company resolution
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _ff12_cfg() -> Dict[str, Any]:
    from src.paths import config_dir

    return json.loads((config_dir() / "industries.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _ff48_cfg() -> Dict[str, Any]:
    from src.paths import config_dir

    return json.loads((config_dir() / "industries_ff48.json").read_text(encoding="utf-8"))


FF12_LABELS = {
    "NoDur": "Consumo no duradero", "Durbl": "Consumo duradero", "Manuf": "Industria", "Enrgy": "Energía",
    "Chems": "Química", "BusEq": "Tecnología", "Telcm": "Telecomunicaciones", "Utils": "Servicios públicos",
    "Shops": "Comercio y servicios", "Hlth": "Salud", "Money": "Finanzas", "Other": "Otros",
}

FF12_LABELS_EN = {
    "NoDur": "Consumer Non-Durables", "Durbl": "Consumer Durables", "Manuf": "Industrials", "Enrgy": "Energy",
    "Chems": "Chemicals", "BusEq": "Technology", "Telcm": "Telecommunications", "Utils": "Utilities",
    "Shops": "Wholesale & Retail", "Hlth": "Healthcare", "Money": "Financials", "Other": "Other",
}


# Spanish names of the Fama-French 48 industries, keyed by the English name stored with each company
# (config/industries_ff48.json keeps the English names: DEEP prompts use them).
FF48_LABELS = {
    "Agriculture": "Agricultura", "Food Products": "Alimentación", "Candy & Soda": "Dulces y refrescos",
    "Beer & Liquor": "Cerveza y licores", "Tobacco Products": "Tabaco", "Recreation": "Ocio y juguetes",
    "Entertainment": "Entretenimiento", "Printing and Publishing": "Edición e impresión",
    "Consumer Goods": "Bienes de consumo", "Apparel": "Ropa y calzado", "Healthcare": "Servicios sanitarios",
    "Medical Equipment": "Equipos médicos", "Pharmaceutical Products": "Farmacéuticas", "Chemicals": "Química",
    "Rubber and Plastic Products": "Caucho y plástico", "Textiles": "Textil",
    "Construction Materials": "Materiales de construcción", "Construction": "Construcción",
    "Steel Works Etc": "Siderurgia", "Fabricated Products": "Productos metálicos", "Machinery": "Maquinaria",
    "Electrical Equipment": "Equipos eléctricos", "Automobiles and Trucks": "Automóviles y camiones",
    "Aircraft": "Aeronáutica", "Shipbuilding, Railroad Equipment": "Naval y ferroviario", "Defense": "Defensa",
    "Precious Metals": "Metales preciosos", "Non-Metallic and Industrial Metal Mining": "Minería",
    "Coal": "Carbón", "Petroleum and Natural Gas": "Petróleo y gas", "Utilities": "Servicios públicos",
    "Communication": "Telecomunicaciones", "Personal Services": "Servicios personales",
    "Business Services": "Servicios a empresas", "Computers": "Ordenadores", "Electronic Equipment": "Electrónica y semiconductores",
    "Measuring and Control Equipment": "Instrumentos de medida y control", "Business Supplies": "Suministros de oficina",
    "Shipping Containers": "Envases y embalaje", "Transportation": "Transporte", "Wholesale": "Distribución mayorista",
    "Retail": "Comercio minorista", "Restaurants, Hotels, Motels": "Restaurantes y hoteles", "Banking": "Banca",
    "Insurance": "Seguros", "Real Estate": "Inmobiliario", "Trading": "Servicios financieros", "Almost Nothing": "Otros",
}


def industry_label(ff48: Optional[str]) -> str:
    """Localized name of a Fama-French 48 industry."""
    raw = str(ff48 or "")
    if i18n.active_lang() == "en":
        return "Other" if raw == "Almost Nothing" else raw
    return FF48_LABELS.get(raw, raw)


def sector_label(ff12: Optional[str]) -> str:
    """Localized name of a Fama-French 12 industry code."""
    key = str(ff12 or "Other")
    table = FF12_LABELS_EN if i18n.active_lang() == "en" else FF12_LABELS
    return table.get(key, key)


def classify_sic(sic: Optional[str]) -> Tuple[str, str]:
    """Returns (ff12_code, ff48_label) for a 4-digit SEC SIC code."""
    ff12 = _ff12_cfg()
    ff48 = _ff48_cfg()
    try:
        code = int(str(sic or "").strip())
    except ValueError:
        return ff12["other"], ff48["names"].get(ff48["other"], ff48["other"])
    c12 = next(
        (k for k, rs in ff12["industries"].items() if any(lo <= code <= hi for lo, hi in rs)),
        ff12["other"],
    )
    c48_key = next(
        (k for k, rs in ff48["industries"].items() if any(lo <= code <= hi for lo, hi in rs)),
        ff48["other"],
    )
    return c12, ff48["names"].get(c48_key, c48_key)


def sync_symbols(conn, cutoff):
    """Import dated snapshots once. A missing class is never filled with the canonical symbol."""
    known = {r[0] for r in conn.execute("SELECT DISTINCT as_of FROM security_symbol")}
    for path in sorted((settings.DATA_DIR / "universe").glob("universe_snapshot_*.json")):
        day = path.stem.removeprefix("universe_snapshot_")
        if day > cutoff or day in known:
            continue
        issuers = json.loads(path.read_text(encoding="utf-8")).get("canonical_issuers", [])
        rows = {(day, str(x["cik"]).zfill(10), str(sym).upper()) for x in issuers
                for sym in (x.get("classes_included") or [x.get("symbol")]) if sym}
        if rows:
            with conn:
                conn.executemany("INSERT OR IGNORE INTO security_symbol VALUES (?,?,?)", sorted(rows))


def quote_symbol(conn, cik, ticker, cutoff):
    """Resolve a saved class at the cutoff. Only consecutive single-class observations allow renaming."""
    ticker = ticker.upper()
    cik = str(cik).zfill(10)
    latest = conn.execute("SELECT max(as_of) FROM security_symbol WHERE as_of<=?", (cutoff,)).fetchone()[0]
    if not latest:
        return ticker
    owners = {r[0] for r in conn.execute(
        "SELECT DISTINCT cik FROM security_symbol WHERE symbol=? AND as_of<=?", (ticker, cutoff))}
    if owners and owners != {cik}:
        return None
    symbols = [r[0] for r in conn.execute(
        "SELECT symbol FROM security_symbol WHERE cik=? AND as_of=?", (cik, latest))]
    if ticker in symbols:
        return ticker
    if not owners or len(symbols) != 1:
        return None
    last = conn.execute("SELECT max(as_of) FROM security_symbol WHERE cik=? AND symbol=? AND as_of<=?",
                        (cik, ticker, cutoff)).fetchone()[0]
    ambiguous = conn.execute(
        "SELECT day FROM (SELECT DISTINCT as_of AS day FROM security_symbol WHERE as_of BETWEEN ? AND ?) days "
        "LEFT JOIN security_symbol ON security_symbol.as_of=days.day AND cik=? "
        "GROUP BY days.day HAVING count(symbol)<>1 LIMIT 1",
        (last, latest, cik)).fetchone()
    if ambiguous or conn.execute("SELECT 1 FROM security_symbol WHERE symbol=? AND cik<>? AND as_of<=?",
                                 (symbols[0], cik, cutoff)).fetchone():
        return None
    return symbols[0]


def tracked_quotes(conn, symbols, cutoff, **kwargs):
    """Map prices back to operation symbols without attributing another class or issuer's history."""
    requested = set(symbols)
    mapped = {}
    for cik, ticker in conn.execute(
        "SELECT cik,ticker FROM portfolio_position UNION SELECT cik,ticker FROM watchlist_item "
        "UNION SELECT cik,ticker FROM technical_plan UNION SELECT cik,ticker FROM company "
        "WHERE cik IN (SELECT cik FROM analysis)"
    ):
        if ticker in requested:
            mapped.setdefault(ticker, set()).add(quote_symbol(conn, cik, ticker, cutoff))
    names = {t: next(iter(v)) if len(v) == 1 else None for t, v in mapped.items()}
    active = {s: names.get(s, s) for s in requested}
    batch = fetch_market_batch(sorted({s for s in active.values() if s}), cutoff, **kwargs)
    return {t: batch[s] for t, s in active.items() if s in batch}


def _latest_universe_index() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Loads latest data/universe/universe_snapshot_*.json -> (by_ticker, by_cik)."""
    udir = settings.DATA_DIR / "universe"
    by_ticker: Dict[str, Dict[str, Any]] = {}
    by_cik: Dict[str, Dict[str, Any]] = {}
    if not udir.is_dir():
        return by_ticker, by_cik
    snaps = sorted(p for p in udir.glob("universe_snapshot_*.json") if p.stem[-10:] <= date.today().isoformat())
    if not snaps:
        return by_ticker, by_cik
    try:
        payload = json.loads(snaps[-1].read_text(encoding="utf-8"))
        for iss in payload.get("canonical_issuers") or []:
            cik = str(iss.get("cik") or "").strip().zfill(10)
            sym = str(iss.get("symbol") or "").strip().upper()
            if not cik or not sym:
                continue
            rec = {
                "cik": cik,
                "ticker": sym,
                "name": str(iss.get("name") or sym).strip(),
                "sic": str(iss.get("sic") or "").strip(),
            }
            by_cik[cik] = rec
            by_ticker[sym] = rec
            for cls_sym in iss.get("classes_included") or []:
                cs = str(cls_sym or "").strip().upper()
                if cs and cs not in by_ticker:
                    by_ticker[cs] = dict(rec, ticker=cs)
    except Exception as exc:
        logger.warning("Could not read SEC universe snapshot: %s", exc)
    return by_ticker, by_cik


def resolve_us_company(conn: sqlite3.Connection, ticker_or_cik: str) -> Dict[str, str]:
    """Resolves a US SEC-covered issuer by ticker or CIK and ensures it exists in `company`.

    Raises ValueError if the ticker/CIK is not found in SQLite `company` or the local SEC universe.
    """
    raw = str(ticker_or_cik or "").strip().upper()
    if not raw:
        raise ValueError("Debes indicar un ticker o CIK de una empresa estadounidense.")

    # 1. Check SQLite `company` table first
    row = None
    if raw.isdigit():
        row = conn.execute("SELECT cik, ticker, name, sic, industry FROM company WHERE cik=?", (raw.zfill(10),)).fetchone()
    else:
        row = conn.execute("SELECT cik, ticker, name, sic, industry FROM company WHERE UPPER(ticker)=?", (raw,)).fetchone()

    by_ticker, by_cik = _latest_universe_index()
    uni_rec = by_cik.get(raw.zfill(10)) if raw.isdigit() else by_ticker.get(raw)

    if not raw.isdigit():
        owners = {r[0] for r in conn.execute(
            "SELECT cik FROM security_symbol WHERE symbol=? AND as_of<=? UNION SELECT cik FROM company "
            "WHERE upper(ticker)=? UNION SELECT cik FROM portfolio_trade WHERE upper(ticker)=?",
            (raw, date.today().isoformat(), raw, raw))}
        if uni_rec:
            owners.add(uni_rec["cik"])
        if len(owners) > 1:
            raise ValueError(i18n.choose("Símbolo ambiguo. Indica el CIK.", "Ambiguous symbol. Enter the CIK."))
        if row is None and uni_rec:
            row = conn.execute("SELECT * FROM company WHERE cik=?", (uni_rec["cik"],)).fetchone()
        if row is None and not uni_rec and len(owners) == 1:
            # Portable restores retain the dated class history without the raw SEC snapshots.
            row = conn.execute("SELECT * FROM company WHERE cik=?", (next(iter(owners)),)).fetchone()
    if row is None and uni_rec is None and not raw.isdigit():
        # A former ticker still written on the user's own records (a position, Watchlist item or trade
        # kept after the issuer changed symbol) leads to the same CIK, so its links keep working.
        row = conn.execute(
            "SELECT c.cik, c.ticker, c.name, c.sic, c.industry FROM company c WHERE c.cik IN ("
            "  SELECT cik FROM portfolio_position WHERE UPPER(ticker) = ? "
            "  UNION SELECT cik FROM watchlist_item WHERE UPPER(ticker) = ? "
            "  UNION SELECT cik FROM portfolio_trade WHERE UPPER(ticker) = ?"
            ") LIMIT 2",
            (raw, raw, raw),
        ).fetchall()
        row = row[0] if len(row) == 1 else None

    if row is None and uni_rec is None:
        raise ValueError(
            f"No se encontró «{raw}» en el universo estadounidense de SEC EDGAR. "
            "Federales solo admite empresas estadounidenses cubiertas por SEC EDGAR."
        )

    cik = row["cik"] if row is not None else uni_rec["cik"]
    ticker = (row["ticker"] if row is not None and row["ticker"] else (uni_rec["ticker"] if uni_rec else raw)).upper()
    name = (row["name"] if row is not None and row["name"] else (uni_rec["name"] if uni_rec else ticker))
    sic = str((row["sic"] if row is not None and row["sic"] else (uni_rec.get("sic") if uni_rec else "")) or "").strip()

    if not sic:
        sic_file = settings.SEC_DIR / "sic_codes.json"
        if sic_file.is_file():
            try:
                sic_map = json.loads(sic_file.read_text(encoding="utf-8"))
                sic = str((sic_map.get(cik) or {}).get("sic") or "").strip()
            except Exception:
                pass

    ff12, ff48 = classify_sic(sic)
    if row is not None and row["industry"] and ff12 == "Other":
        ff12 = row["industry"]

    canonical = by_cik.get(cik, {}).get("ticker") or ticker
    upsert(conn, "company", {"cik": cik, "ticker": canonical, "name": name, "sic": sic, "industry": ff12}, ["cik"])
    if not raw.isdigit():
        ticker = raw
    elif uni_rec:
        ticker = canonical
    return {
        "cik": cik,
        "ticker": ticker,
        "canonical": canonical,
        "name": name,
        "sic": sic,
        "industry_ff12": ff12,
        "industry_ff48": ff48,
    }


# ---------------------------------------------------------------------------
# Batch daily market data: Close (split-adjusted only), Adj Close, Dividends, Splits
# ---------------------------------------------------------------------------

def _normalize_market_df(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["date", "close", "adj_close", "dividends", "splits"])
    out = df.copy()
    if "date" not in out.columns:
        out = out.reset_index()
        first = out.columns[0]
        out = out.rename(columns={first: "date"})
    col_map = {str(c).lower().strip(): c for c in out.columns}

    def _pick(*names: str, default: float = 0.0) -> pd.Series:
        for n in names:
            if n in col_map:
                s = out[col_map[n]]
                if isinstance(s, pd.DataFrame):
                    s = s.iloc[:, 0]
                return pd.to_numeric(s, errors="coerce")
        return pd.Series(default, index=out.index, dtype=float)

    dates = pd.to_datetime(out[col_map["date"]], errors="coerce").dt.tz_localize(None).dt.strftime("%Y-%m-%d")
    close = _pick("close")
    adj = _pick("adj close", "adj_close", default=float("nan"))
    adj = adj.where(adj.notna(), close)
    divs = _pick("dividends", default=0.0).fillna(0.0).clip(lower=0.0)
    splits = _pick("stock splits", "splits", default=0.0).fillna(0.0).clip(lower=0.0)

    clean = pd.DataFrame({
        "date": dates,
        "close": close,
        "adj_close": adj,
        "dividends": divs,
        "splits": splits,
    })
    for column in ("open", "high", "low", "volume"):
        if column in col_map:
            clean[column] = _pick(column)
    clean = clean.dropna(subset=["date", "close"])
    clean = clean[clean["close"] > 0]
    clean = clean.drop_duplicates(subset=["date"], keep="last").sort_values("date").reset_index(drop=True)
    return clean


def _read_market_cache(symbol: str, cutoff: str) -> pd.DataFrame:
    path = cache_dir() / f"{_safe_name(symbol)}_market.csv"
    if not path.is_file():
        # Fallback to technical cache if portfolio cache does not exist yet (useful in offline mode)
        tech_path = settings.CACHE_DIR / "technical" / f"{_safe_name(symbol)}_daily.csv"
        if tech_path.is_file():
            try:
                tdf = pd.read_csv(tech_path)
                tdf = tdf.rename(columns={"datetime": "date"})
                norm = _normalize_market_df(tdf)
                return norm[norm["date"] <= cutoff].reset_index(drop=True)
            except Exception:
                return pd.DataFrame(columns=["date", "close", "adj_close", "dividends", "splits"])
        return pd.DataFrame(columns=["date", "close", "adj_close", "dividends", "splits"])
    try:
        df = pd.read_csv(path)
        norm = _normalize_market_df(df)
        return norm[norm["date"] <= cutoff].reset_index(drop=True)
    except Exception:
        return pd.DataFrame(columns=["date", "close", "adj_close", "dividends", "splits"])


def _write_market_cache(symbol: str, df: pd.DataFrame) -> None:
    if df.empty:
        return
    path = cache_dir() / f"{_safe_name(symbol)}_market.csv"
    meta = cache_dir() / f"{_safe_name(symbol)}_meta.json"
    from src.fetch.market_data import closed_cutoff
    df = df[df["date"] <= closed_cutoff(str(df["date"].max()))]
    if df.empty:
        return
    df.to_csv(path, index=False)
    meta.write_text(
        json.dumps(
            {"symbol": symbol.upper(), "fetched_at": datetime.now().isoformat(timespec="seconds"), "rows": len(df)},
            indent=2,
        ),
        encoding="utf-8",
    )


def _extract_subframe(raw: pd.DataFrame, symbol: str, total_symbols: int) -> Optional[pd.DataFrame]:
    if raw is None or raw.empty:
        return None
    if isinstance(raw.columns, pd.MultiIndex):
        lvl0 = raw.columns.get_level_values(0)
        if symbol in lvl0:
            sub = raw[symbol]
            return sub if isinstance(sub, pd.DataFrame) and not sub.empty else None
        lvl1 = raw.columns.get_level_values(1)
        if symbol in lvl1:
            sub = raw.xs(symbol, axis=1, level=1)
            return sub if isinstance(sub, pd.DataFrame) and not sub.empty else None
        return None
    return raw if total_symbols == 1 else None


def fetch_market_batch(
    symbols: Iterable[str],
    cutoff: str,
    online: bool = True,
    force_refresh: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, pd.DataFrame]:
    """Fetches daily Close (split-adjusted), Adj Close, Dividends and Stock Splits in one batch."""
    from src.fetch.market_data import closed_cutoff
    cutoff = closed_cutoff(cutoff)
    c = cfg or load()
    mcfg = c["market"]
    uniq = sorted({s.strip().upper() for s in symbols if s and s.strip()})
    if not uniq:
        return {}

    to_fetch: List[str] = []
    if online:
        max_age = float(mcfg["cache_max_age_hours"])
        for sym in uniq:
            p = cache_dir() / f"{_safe_name(sym)}_market.csv"
            need = force_refresh or not _is_fresh(p, max_age)
            if not need and p.is_file():
                cached = _read_market_cache(sym, cutoff)
                if cached.empty or (date.fromisoformat(cutoff) - date.fromisoformat(cached["date"].iloc[-1])).days > 4:
                    need = True
            if need:
                to_fetch.append(sym)

    if to_fetch:
        try:
            import yfinance as yf

            start = (date.fromisoformat(cutoff) - timedelta(days=365 * (int(mcfg["history_years"]) + 1))).isoformat()
            end = (date.fromisoformat(cutoff) + timedelta(days=2)).isoformat()
            raw = yf.download(
                to_fetch if len(to_fetch) > 1 else to_fetch[0],
                start=start,
                end=end,
                interval="1d",
                auto_adjust=False,
                actions=True,
                group_by="ticker",
                progress=False,
                threads=True,
            )
            missing: List[str] = []
            for sym in to_fetch:
                sub = _extract_subframe(raw, sym, len(to_fetch))
                norm = _normalize_market_df(sub)
                if not norm.empty:
                    _write_market_cache(sym, norm)
                else:
                    missing.append(sym)
            # Single retry for any symbol dropped from batch
            for sym in missing:
                try:
                    raw1 = yf.download(
                        sym, start=start, end=end, interval="1d",
                        auto_adjust=False, actions=True, progress=False,
                    )
                    norm1 = _normalize_market_df(raw1)
                    if not norm1.empty:
                        _write_market_cache(sym, norm1)
                except Exception as exc:
                    logger.warning("Single Yahoo retry failed for %s: %s", sym, exc)
        except Exception as exc:
            logger.warning("Batch Yahoo market download failed (%s); falling back to cache.", exc)

    return {sym: _read_market_cache(sym, cutoff) for sym in uniq}


# ---------------------------------------------------------------------------
# Daily EUR/USD (USD per 1 EUR): Yahoo EURUSD=X primary + FRED DEXUSEU fallback
# ---------------------------------------------------------------------------

def _read_fx_cache(cutoff: str) -> pd.DataFrame:
    path = cache_dir() / "fx_EURUSD.csv"
    if not path.is_file():
        return pd.DataFrame(columns=["date", "rate"])
    try:
        df = pd.read_csv(path)
        df["date"] = df["date"].astype(str).str.slice(0, 10)
        df["rate"] = pd.to_numeric(df["rate"], errors="coerce")
        df = df.dropna(subset=["date", "rate"])
        df = df[(df["rate"] > 0.2) & (df["rate"] < 5.0) & (df["date"] <= cutoff)]
        return df.drop_duplicates(subset=["date"], keep="last").sort_values("date").reset_index(drop=True)
    except Exception:
        return pd.DataFrame(columns=["date", "rate"])


def fetch_eurusd(
    cutoff: str,
    online: bool = True,
    force_refresh: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """Returns daily EUR/USD series (`date`, `rate` = USD per 1 EUR) strictly <= cutoff."""
    c = cfg or load()
    mcfg = c["market"]
    dest = cache_dir() / "fx_EURUSD.csv"
    need = online and (force_refresh or not _is_fresh(dest, float(mcfg["cache_max_age_hours"])))
    if online and not need and dest.is_file():
        cur = _read_fx_cache(cutoff)
        if cur.empty or (date.fromisoformat(cutoff) - date.fromisoformat(cur["date"].iloc[-1])).days > 4:
            need = True

    if need:
        pts: Dict[str, float] = {}
        # 1. Existing cache preserved so older dates never disappear
        if dest.is_file():
            for _, row in _read_fx_cache("9999-12-31").iterrows():
                pts[str(row["date"])] = float(row["rate"])

        # 2. FRED DEXUSEU (deep history, reliable, zero key)
        try:
            url = mcfg["fx_fred_url"].format(series_id=mcfg["fx_fred_series"])
            r = httpx.get(url, timeout=15.0, follow_redirects=True)
            r.raise_for_status()
            for line in r.text.splitlines()[1:]:
                parts = line.split(",")
                if len(parts) < 2 or parts[1].strip() in ("", "."):
                    continue
                try:
                    val = float(parts[1].strip())
                    if 0.2 < val < 5.0:
                        pts[parts[0].strip()[:10]] = val
                except ValueError:
                    continue
        except Exception as exc:
            logger.warning("FRED EUR/USD fetch failed (%s); will rely on Yahoo/cache.", exc)

        # 3. Yahoo EURUSD=X (up to latest session; overrides last days cleanly)
        try:
            import yfinance as yf

            start = (date.fromisoformat(cutoff) - timedelta(days=365 * (int(mcfg["history_years"]) + 1))).isoformat()
            end = (date.fromisoformat(cutoff) + timedelta(days=2)).isoformat()
            ydf = yf.download(mcfg["fx_yahoo_symbol"], start=start, end=end, interval="1d", progress=False, auto_adjust=False)
            if ydf is not None and not ydf.empty:
                close = ydf["Close"]
                if isinstance(close, pd.DataFrame):
                    close = close.iloc[:, 0]
                for idx, val in close.items():
                    if pd.notna(val) and 0.2 < float(val) < 5.0:
                        pts[idx.strftime("%Y-%m-%d")] = float(val)
        except Exception as exc:
            logger.warning("Yahoo EUR/USD fetch failed (%s); using FRED/cache.", exc)

        if pts:
            out = pd.DataFrame(sorted(pts.items()), columns=["date", "rate"])
            out.to_csv(dest, index=False)

    return _read_fx_cache(cutoff)


def fx_on_date(fx_df: pd.DataFrame, target_date: str) -> Optional[float]:
    """Latest available EUR/USD rate on or before `target_date` (falls back to earliest if prior)."""
    if fx_df is None or fx_df.empty:
        return None
    sub = fx_df[fx_df["date"] <= target_date]
    if not sub.empty:
        return round(float(sub["rate"].iloc[-1]), 6)
    return round(float(fx_df["rate"].iloc[0]), 6)


def latest_close(df: pd.DataFrame, cutoff: Optional[str] = None) -> Tuple[Optional[float], Optional[str]]:
    if df is None or df.empty:
        return None, None
    sub = df[df["date"] <= cutoff] if cutoff else df
    if sub.empty:
        return None, None
    return float(sub["close"].iloc[-1]), str(sub["date"].iloc[-1])


def split_factor_between(splits: Iterable[Tuple[str, float]], start_date: str, end_date: str) -> float:
    """Cumulative split factor for splits strictly after `start_date` and <= `end_date`."""
    factor = 1.0
    for sdate, ratio in splits:
        if start_date < sdate <= end_date and ratio and math.isfinite(ratio) and ratio > 0:
            factor *= float(ratio)
    return factor
