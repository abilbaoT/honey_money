"""Facts of every company of a universe: extracted once, cached per company, read by every stage.

prepare() extracts (in worker processes) the companies whose cache entry is not valid; load()
reads one company from the cache (or extracts it); map_companies() runs a function over the
companies in worker processes, so only its results travel back.
"""
import json
import logging
import zipfile
import zlib
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from src.financials.config import load_config
from src.financials.facts import CompanyFacts, extract
from src.screening.config.settings import settings
from src.screening.facts_cache import FactsCache, filed_dates, read_company_facts

logger = logging.getLogger(__name__)


def require_companyfacts_zip() -> None:
    p = settings.FACTS_ZIP_PATH
    if not (p.exists() and p.stat().st_size > 0):
        raise FileNotFoundError(f"companyfacts.zip not found at {p}; run `honey_money fetch facts`.")


def _cache() -> FactsCache:
    return FactsCache(spec=f"financial_data_v{load_config().version}")


def targets(universe: List[dict]) -> List[Dict[str, Any]]:
    """One target per companyfacts entry of the universe (zip order) with its symbols and share classes."""
    from src.screening.multiclass_capitalization import resolve_common_share_classes_from_universe_entry

    require_companyfacts_zip()
    by_file: Dict[str, Dict[str, Any]] = {}
    for u in universe:
        cik = str(u.get("cik", "")).strip().zfill(10)
        sym = u.get("symbol") or u.get("ticker") or ""
        t = by_file.setdefault(f"CIK{cik}.json", {"filename": f"CIK{cik}.json", "cik": cik, "symbols": []})
        t["symbols"].append(sym)
        t["classes_included"] = u.get("classes_included") or resolve_common_share_classes_from_universe_entry(u) or ([sym] if sym else [])
    with zipfile.ZipFile(settings.FACTS_ZIP_PATH, "r") as z:
        infos = [i for i in z.infolist() if i.filename in by_file]
    out = []
    for info in infos:
        t = by_file[info.filename]
        t["crc"] = info.CRC
        out.append(t)
    return out


# ---------------------------------------------------------------------------
# Worker side
# ---------------------------------------------------------------------------

_WORKER: Dict[str, Any] = {}


def _worker_init(zip_path: str) -> None:
    _WORKER.clear()
    _WORKER["zip_path"] = zip_path


def _supplement(cik: str, crc: int) -> Tuple[Optional[Dict[str, Any]], int]:
    """Facts of the company's reports not in companyfacts (src/fetch/sec_xbrl.py) and the cache key that
    covers companyfacts, XBRL supplements, and the company's entry in the unified splits registry."""
    from src.fetch import sec_xbrl
    from src.financials import splits

    sp_crc = splits.entry_crc(cik)
    key = (zlib.crc32(str(sp_crc).encode("ascii"), crc) & 0xFFFFFFFF) if sp_crc else crc
    p = sec_xbrl.company_path(cik)
    if not p.is_file():
        return None, key
    raw = p.read_bytes()
    return json.loads(raw), zlib.crc32(raw, key) & 0xFFFFFFFF


def _change_dates(data: Dict[str, Any], cik: str) -> List[str]:
    from src.financials import splits

    extra = splits.event_dates(cik)
    base = filed_dates(data)
    return sorted(set(base) | set(extra)) if extra else base


def _facts(t: Dict[str, Any], cutoff: Optional[str]) -> Tuple[CompanyFacts, bool]:
    """(facts, extracted now) of one target, from the cache or the zip (+ the XBRL of its reports)."""
    from src.fetch.sec_xbrl import merge

    cache = _WORKER.setdefault("cache", _cache())
    supp, key = _supplement(t["cik"], t["crc"])
    facts = cache.get(t["filename"], key, cutoff)
    if facts is not None:
        return facts, False
    if "zip" not in _WORKER:
        _WORKER["zip"] = zipfile.ZipFile(_WORKER.get("zip_path") or settings.FACTS_ZIP_PATH, "r")
    with _WORKER["zip"].open(t["filename"]) as f:
        data = merge(json.load(f), supp)
    facts = extract(data, cutoff, t["cik"])
    cache.put(t["filename"], key, _change_dates(data, t["cik"]), cutoff, facts)
    return facts, True


def _prepare_chunk(args) -> List[tuple]:
    chunk, cutoff = args
    out = []
    for t in chunk:
        try:
            facts, extracted = _facts(t, cutoff)
            out.append((t, (facts.has_data, extracted)))
        except Exception as e:  # a broken company is logged and left out, never stops the run
            out.append((t, f"{type(e).__name__}: {e}"))
    return out


def _map_chunk(args) -> List[tuple]:
    chunk, cutoff, fn = args
    return [(t, fn(t, _facts(t, cutoff)[0])) for t in chunk]


def _run(fn, items, cutoff, extra: tuple = ()) -> Iterator[tuple]:
    from src.screening.parallel import chunked, parallel_map

    if not items:
        return
    chunks = [(c, cutoff, *extra) for c in chunked(items)]
    done = 0
    for res in parallel_map(fn, chunks, initializer=_worker_init, initargs=(str(settings.FACTS_ZIP_PATH),)):
        yield from res
        prev, done = done, done + len(res)
        if done // 1000 != prev // 1000 or done == len(items):
            logger.info(f"Processed {done}/{len(items)} companies...")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def prepare(universe: List[dict], cutoff: Optional[str]) -> Dict[str, bool]:
    """Extracts into the cache every company not cached yet. Returns {symbol: has facts}."""
    tgts = targets(universe)
    logger.info(f"Extracting financial facts for {len(tgts)} companies from {settings.FACTS_ZIP_PATH}...")
    out: Dict[str, bool] = {}
    extracted = 0
    for t, status in _run(_prepare_chunk, tgts, cutoff):
        if isinstance(status, str):
            logger.error(f"Error extracting {t['filename']} ({t['symbols']}): {status}")
            continue
        has_data, now = status
        extracted += now
        for sym in t["symbols"]:
            out[sym] = has_data
    logger.info(f"Facts cache: {len(tgts) - extracted} companies reused, {extracted} extracted.")
    return out


def map_companies(fn: Callable[[Dict[str, Any], CompanyFacts], Any], universe: List[dict],
                  cutoff: Optional[str], extra: Optional[Dict[str, Any]] = None) -> Iterator[tuple]:
    """Yields (target, fn(target, facts)) for every company, in worker processes. fn must be a
    module-level function; `extra` ({filename: data}) is attached to each target as t["extra"]."""
    tgts = targets(universe)
    for t in tgts:
        t["extra"] = (extra or {}).get(t["filename"])
    yield from _run(_map_chunk, tgts, cutoff, (fn,))


def fresh_companyfacts_path(cik: str):
    """Per-company SEC companyfacts JSON downloaded incrementally for Portfolio/Watchlist updates."""
    return settings.CACHE_DIR / "deep" / "companyfacts" / f"CIK{str(cik).strip().zfill(10)}.json"


def fetch_companyfacts_single(cik: str, force: bool = False):
    """Downloads a single company's SEC XBRL companyfacts JSON (~1-3 MB) without redownloading the 1.5 GB zip."""
    from datetime import date as _date
    from src.fetch.sec_http import fetch_sec_bytes

    cik_z = str(cik).strip().zfill(10)
    dest = fresh_companyfacts_path(cik_z)
    if not force and dest.is_file() and _date.fromtimestamp(dest.stat().st_mtime) == _date.today():
        return dest
    raw = fetch_sec_bytes(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik_z}.json")
    if raw is None:
        return dest if dest.is_file() else None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    return dest


def load(cik: str, cutoff: Optional[str]) -> Optional[CompanyFacts]:
    """Facts of one company (fresh per-company SEC JSON if newer than zip, else cache/companyfacts.zip)."""
    from src.fetch.sec_xbrl import merge

    cik = str(cik).strip().zfill(10)
    name = f"CIK{cik}.json"
    fresh = fresh_companyfacts_path(cik)
    zip_exists = settings.FACTS_ZIP_PATH.is_file()
    use_fresh = fresh.is_file() and (
        not zip_exists or fresh.stat().st_mtime >= settings.FACTS_ZIP_PATH.stat().st_mtime
    )

    if use_fresh:
        raw_fresh = fresh.read_bytes()
        crc = zlib.crc32(raw_fresh) & 0xFFFFFFFF
        cache = _cache()
        supp, key = _supplement(cik, crc)
        facts = cache.get(name, key, cutoff)
        if facts is None:
            data = merge(json.loads(raw_fresh), supp)
            facts = extract(data, cutoff, cik)
            cache.put(name, key, _change_dates(data, cik), cutoff, facts)
        return facts

    if not zip_exists:
        return None
    with zipfile.ZipFile(settings.FACTS_ZIP_PATH, "r") as z:
        try:
            crc = z.getinfo(name).CRC
        except KeyError:
            return None

    cache = _cache()
    supp, key = _supplement(cik, crc)
    facts = cache.get(name, key, cutoff)
    if facts is None:
        data = read_company_facts(settings.FACTS_ZIP_PATH, cik)
        if data is None:
            return None
        data = merge(data, supp)
        facts = extract(data, cutoff, cik)
        cache.put(name, key, _change_dates(data, cik), cutoff, facts)
    return facts
