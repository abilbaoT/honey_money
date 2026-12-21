import logging
import pandas as pd
from typing import Any, Dict, List, Optional

from src.screening.offline import OfflineIsolationError



logger = logging.getLogger(__name__)


def _clean_num(val):
    if val is None or pd.isna(val):
        return None
    return float(val)


def _clean_str(val):
    if val is None or pd.isna(val):
        return None
    s = str(val).strip()
    return s if s else None


def _by_ticker(df: pd.DataFrame, wanted: set, cutoff_date: str) -> Dict[str, dict]:
    """One pass over the long snapshot (one row per ticker and field) into {ticker: market data}."""
    cols = {c: df[c].tolist() for c in ("canonical_ticker", "field_id", "value", "effective_at", "currency", "status",
                                        "terminal_market_status", "share_class") if c in df.columns}
    n = len(cols["canonical_ticker"])
    rows: Dict[str, Dict[str, Any]] = {}
    for i in range(n):
        tk = str(cols["canonical_ticker"][i])
        if tk not in wanted:
            continue
        r = rows.setdefault(tk, {"first": i, "value": {}, "eff": {}, "cur": {}, "status": {}, "classes": {}})
        fid, val = cols["field_id"][i], cols["value"][i]
        r["value"][fid] = val
        r["eff"][fid] = cols["effective_at"][i]
        if "currency" in cols:
            r["cur"][fid] = cols["currency"][i]
        if "status" in cols:
            r["status"][fid] = cols["status"][i]
        if fid == "class_price" and val is not None and not pd.isna(val):
            r["classes"][str(cols["share_class"][i])] = float(val)
    out: Dict[str, dict] = {}
    for tk, r in rows.items():
        term = (_clean_str(cols["terminal_market_status"][r["first"]]) if "terminal_market_status" in cols
                else _clean_str(r["status"].get("current_price")))
        out[tk] = {
            "class_prices": r["classes"],
            "price": _clean_num(r["value"].get("current_price")),
            "adv20d": _clean_num(r["value"].get("adv_20d")),
            "beta": _clean_num(r["value"].get("beta")),
            "price_currency": _clean_str(r["cur"].get("current_price")) or "USD",
            "price_effective_at": _clean_str(r["eff"].get("current_price")) or (cutoff_date or ""),
            "terminal_market_status": term,
            "price_source": "FROZEN_MARKET_DATA_SNAPSHOT",
        }
    return out


class YFinanceProvider:
    """Market data of the cutoff, from the snapshot written by `honey_money fetch market`."""

    def get_market_data(self, tickers: List[str], data_cutoff: Optional[str] = None) -> Dict[str, dict]:
        """
        Price, ADV20D and beta per ticker from
        data/market_data/preliminary_market_data_snapshot_<cutoff>.parquet.
        Returns { "AAPL": {"price": 150.0, "adv20d": ..., "beta": ..., "price_effective_at": "YYYY-MM-DD", "price_source": "FROZEN_MARKET_DATA_SNAPSHOT"}, ... }
        """
        import os
        import pyarrow.parquet as pq
        from src.screening.config.settings import settings

        tickers = list(tickers)
        if "SPY" not in tickers:
            tickers.append("SPY")
        if not data_cutoff or len(data_cutoff) < 10:
            raise ValueError("A data cutoff (YYYY-MM-DD) is required to read market data.")
        cutoff_date = data_cutoff[:10]
        possible_paths = [str(settings.DATA_DIR / "market_data" / f"preliminary_market_data_snapshot_{cutoff_date}.parquet")]

        for p in possible_paths:
            if os.path.exists(p):
                try:
                    table = pq.read_table(p).to_pandas()
                    if cutoff_date and "data_cutoff" in table.columns and cutoff_date in table["data_cutoff"].values:
                        df_cutoff = table[table["data_cutoff"] == cutoff_date]
                    else:
                        df_cutoff = table

                    if not df_cutoff.empty:
                        logger.info(f"Loading market data from frozen snapshot: {p}")
                        results = _by_ticker(df_cutoff, set(map(str, tickers)), cutoff_date)
                        missing = sorted(t for t in tickers if t != "SPY" and t not in results)
                        if missing:
                            # Securities without a price (e.g. newly listed) are screened as unpriced, not fatal.
                            logger.warning(f"No market data for {len(missing)} tickers: {', '.join(missing[:20])}")
                        return results
                except Exception as e:
                    logger.warning(f"Could not load frozen market snapshot from {p}: {e}")

        raise OfflineIsolationError(
            f"Market data snapshot for {cutoff_date} missing or unreadable; run `honey_money fetch market --cutoff {cutoff_date}`."
        )
