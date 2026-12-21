"""Universe and sector (SIC) codes from SEC EDGAR.

`honey_money fetch universe` downloads the SEC list of listed securities
(company_tickers_exchange.json) and writes, for the given date:

- data/universe/universe_snapshot_<date>.json: one row per issuer (CIK) listed on the
  exchanges of config/universe.json, with its common share classes resolved;
- data/sec_edgar/sic_codes.json: SIC code per CIK from each company's SEC submissions
  record. Only CIKs never fetched are requested; failed requests are retried next time.

The SEC list only exists for "today", so these files can only be produced for the day
they are downloaded. Past dates are reproduced from the files kept in data/.
"""
import json
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.fetch.sec_http import fetch_sec_bytes
from src.paths import config_dir
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

UNIVERSE_CONFIG = config_dir() / "universe.json"


def universe_dir() -> Path:
    return settings.DATA_DIR / "universe"


def sic_path() -> Path:
    return settings.SEC_DIR / "sic_codes.json"


def listed_exchanges() -> List[str]:
    return json.loads(UNIVERSE_CONFIG.read_text(encoding="utf-8"))["exchanges"]


# ---------------------------------------------------------------------------
# SIC codes
# ---------------------------------------------------------------------------

def load_sic_codes() -> Dict[str, Dict[str, str]]:
    """{cik (10 digits): {"sic": "7370" or "" if the SEC assigns none, "description", "fetched"}}."""
    p = sic_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _fetch_sic(cik: str) -> Tuple[str, Optional[Dict[str, str]]]:
    raw = fetch_sec_bytes(f"https://data.sec.gov/submissions/CIK{cik}.json")
    if raw is None:
        return cik, None
    sub = json.loads(raw.decode("utf-8", errors="replace"))
    return cik, {
        "sic": str(sub.get("sic") or "").strip(),
        "description": str(sub.get("sicDescription") or "").strip(),
        "fetched": date.today().isoformat(),
    }


def update_sic_codes(ciks: Iterable[str], workers: int = 4) -> Dict[str, Dict[str, str]]:
    """Fetches the SIC code of every CIK not yet in sic_codes.json; returns the whole table."""
    codes = load_sic_codes()
    missing = sorted({str(c).zfill(10) for c in ciks} - set(codes))
    if not missing:
        return codes
    logger.info(f"Fetching SIC codes for {len(missing)} companies from SEC submissions (~{len(missing) / 5.5 / 60:.0f} min)...")
    failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (cik, rec) in enumerate(pool.map(_fetch_sic, missing), 1):
            if rec is None:
                failed += 1
            else:
                codes[cik] = rec
            if i % 500 == 0 or i == len(missing):
                logger.info(f"  SIC {i}/{len(missing)} ({failed} failed)")
                _write_json(sic_path(), dict(sorted(codes.items())))
    if failed:
        logger.warning(f"{failed} SIC requests failed; they will be retried on the next fetch.")
    return codes


# ---------------------------------------------------------------------------
# Universe and security master
# ---------------------------------------------------------------------------

def canonical_issuers(securities: List[dict]) -> Tuple[List[dict], int]:
    """One entry per CIK with its common share classes; (issuers sorted by CIK, excluded count)."""
    from src.screening.multiclass_capitalization import classify_and_resolve_issuer_securities

    by_cik: Dict[str, List[dict]] = defaultdict(list)
    for s in securities:
        by_cik[str(s["cik"]).strip().zfill(10)].append(s)
    issuers, excluded = [], 0
    for cik, sec_list in by_cik.items():
        res = classify_and_resolve_issuer_securities(sec_list, cik)
        excluded += len(res["excluded_non_common_securities"])
        if not res["winner"]:
            continue
        entry = dict(res["winner"])
        entry["cik"] = cik
        entry["classes_included"] = res["classes_included"]
        entry["excluded_non_common_securities"] = res["excluded_non_common_securities"]
        entry["secondary_securities"] = res["secondary_securities"]
        issuers.append(entry)
    issuers.sort(key=lambda x: x["cik"])
    return issuers, excluded


def run(on_date: Optional[str] = None) -> Dict[str, Path]:
    """Downloads the SEC list of securities and writes the universe and the SIC codes."""
    on_date = on_date or date.today().isoformat()
    if on_date != date.today().isoformat():
        raise ValueError(f"The SEC list of securities is only available for today, not {on_date}.")
    raw = fetch_sec_bytes(settings.SEC_TICKERS_URL)
    if raw is None:
        raise RuntimeError(f"Could not download {settings.SEC_TICKERS_URL}")
    data = json.loads(raw)
    rows = [dict(zip(data["fields"], r)) for r in data["data"]]

    exchanges = set(listed_exchanges())
    listed = [
        {"cik": r["cik"], "symbol": r["ticker"], "name": r["name"], "exchange": r["exchange"], "marketCap": 0, "sic": None}
        for r in rows if r.get("exchange") in exchanges
    ]
    issuers, excluded = canonical_issuers(listed)
    codes = update_sic_codes(i["cik"] for i in issuers)
    for i in issuers:
        i["sic"] = codes.get(i["cik"], {}).get("sic") or None
    universe_file = universe_dir() / f"universe_snapshot_{on_date}.json"
    _write_json(universe_file, {
        "metadata": {
            "data_cutoff": on_date,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": settings.SEC_TICKERS_URL,
            "exchanges": sorted(exchanges),
            "total_raw_securities": len(listed),
            "total_canonical_issuers": len(issuers),
            "excluded_derivatives_count": excluded,
        },
        "canonical_issuers": issuers,
    })
    with_sic = sum(1 for i in issuers if i["sic"])
    logger.info(f"Universe {on_date}: {len(issuers)} issuers ({with_sic} with SIC) -> {universe_file}")
    return {"universe": universe_file}


def latest_universe_date(on_or_before: str) -> Optional[str]:
    """Date of the newest universe snapshot on or before the given date (None when there is none)."""
    dates = sorted(p.stem.rsplit("_", 1)[-1] for p in universe_dir().glob("universe_snapshot_*.json"))
    dates = [d for d in dates if d <= on_or_before[:10]]
    return dates[-1] if dates else None


def load_universe(data_cutoff: str, allow_earlier: bool = False) -> List[dict]:
    """Issuers of universe_snapshot_<cutoff>.json, with SIC codes from sic_codes.json.

    FAST needs the snapshot of its exact date (prices and universe must match). Company-level work
    (a DEEP review on today's date) only needs a company's share classes, so `allow_earlier` uses the
    newest snapshot on or before the cutoff."""
    day = data_cutoff[:10]
    if allow_earlier:
        day = latest_universe_date(day) or day
    path = universe_dir() / f"universe_snapshot_{day}.json"
    if not path.is_file():
        raise FileNotFoundError(f"No universe for {data_cutoff[:10]} ({path}); run `honey_money fetch universe` that day.")
    logger.info(f"Loading US universe from {path}")
    snap = json.loads(path.read_text(encoding="utf-8"))
    codes = load_sic_codes()
    universe = []
    for u in snap["canonical_issuers"]:
        cik = str(u.get("cik", "")).strip().zfill(10)
        sym = u.get("symbol") or u.get("ticker")
        entry = dict(u)
        entry["cik"] = cik
        entry["symbol"] = sym
        entry["name"] = u.get("name") or u.get("company_name", "")
        entry["exchange"] = u.get("exchange", "")
        entry["marketCap"] = u.get("marketCap", 0)
        entry["sic"] = u.get("sic") or codes.get(cik, {}).get("sic") or None
        entry["secondary_securities"] = list(u.get("secondary_securities") or [])
        entry["classes_included"] = list(u.get("classes_included") or ([sym] if sym else []))
        entry["excluded_non_common_securities"] = list(u.get("excluded_non_common_securities") or [])
        universe.append(entry)
    universe.sort(key=lambda x: x["cik"])
    return universe


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
