"""Per-company cache of the facts extracted from companyfacts.zip.

Extracting a company's facts depends on the data cutoff only through "filed <= cutoff".
So an extraction made at one cutoff is valid at any other cutoff that sees exactly the
same facts, i.e. when the latest visible filing date is the same. A cache entry is
reused when all of these match:

- the CRC-32 of the company's entry in companyfacts.zip (changes when the SEC updates it);
- the latest filing date visible at the cutoff;
- the code signature (the source files the extraction imports and
  config/financial_data.json), so a change of the extraction or of the tag list recomputes everything,
  while a change elsewhere (UI, portfolio, DEEP...) keeps the cache.

One file per company: data/cache/sec_facts/financial_data_v<version>/<CIK>.pkl.
"""
import hashlib
import json
import logging
import os
import pickle
import threading
import zipfile
from bisect import bisect_right
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from src.paths import config_dir
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
# Taxonomies read by the extraction; facts of other taxonomies never affect it.
EXTRACTED_TAXONOMIES = ("dei", "us-gaap", "ifrs-full", "custom")   # custom: own tags of the reports (src/fetch/sec_xbrl.py)


# The extraction starts here; the signature covers these modules and every src module they import.
EXTRACTION_ENTRY = ("src.financials.store",)


def _module_file(name: str) -> Optional[Path]:
    p = REPO_ROOT.joinpath(*name.split("."))
    for f in (p.with_suffix(".py"), p / "__init__.py"):
        if f.is_file():
            return f
    return None


def extraction_sources() -> List[Path]:
    """The source files the extracted facts can depend on: the import closure of EXTRACTION_ENTRY inside src/
    (imports inside functions included). A change elsewhere (UI, portfolio, DEEP...) keeps the cache."""
    import ast

    seen: Dict[str, Path] = {}
    stack = list(EXTRACTION_ENTRY)
    while stack:
        name = stack.pop()
        if name in seen or name in {
            "src.paths", "src.db", "src.strategy_registry", "src.fetch.sec_http", "src.i18n",
            "src.screening.config.settings", "src.screening.parallel",
        } or name.startswith("src.deep"):
            # Transport, storage paths and presentation do not compute financial facts.
            continue
        f = _module_file(name)
        if f is None:
            continue
        seen[name] = f
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src"):
                stack.append(node.module)
                stack.extend(f"{node.module}.{a.name}" for a in node.names)
            elif isinstance(node, ast.Import):
                stack.extend(a.name for a in node.names if a.name.startswith("src"))
    return sorted(set(seen.values()))


@lru_cache(maxsize=1)
def code_signature() -> str:
    """Portable key for extraction logic and effective catalog, independent of install layout."""
    from src.financials.config import load_config

    h = hashlib.sha256()
    for f in extraction_sources():
        h.update(f.name.encode())
        h.update(f.read_text(encoding="utf-8").encode())
    h.update((config_dir() / "financial_data.json").read_text(encoding="utf-8").encode())
    h.update(load_config().version.encode())
    return h.hexdigest()


def filed_dates(company_facts: Dict[str, Any]) -> List[str]:
    """Sorted distinct filing dates (YYYY-MM-DD) of the facts the extraction reads."""
    dates = set()
    facts = company_facts.get("facts", {})
    for tax in EXTRACTED_TAXONOMIES:
        for node in facts.get(tax, {}).values():
            if not isinstance(node, dict):
                continue
            for items in node.get("units", {}).values():
                for item in items:
                    filed = str(item.get("filed") or "")[:10]
                    if filed:
                        dates.add(filed)
    return sorted(dates)


def visible_max(dates: Sequence[str], data_cutoff: Optional[str]) -> str:
    """Latest filing date <= cutoff ("" if none); without a cutoff every fact is visible."""
    if not dates:
        return ""
    if not data_cutoff:
        return dates[-1]
    i = bisect_right(dates, str(data_cutoff)[:10])
    return dates[i - 1] if i else ""


class FactsCache:
    def __init__(self, spec: str, root: Optional[Path] = None) -> None:
        """spec: what is extracted (the version of config/financial_data.json); one folder per spec."""
        self.dir = Path(root or settings.CACHE_DIR / "sec_facts") / spec
        self.code = code_signature()

    def _path(self, entry_name: str) -> Path:
        return self.dir / entry_name.replace(".json", ".pkl")

    def get(self, entry_name: str, crc: int, data_cutoff: Optional[str]) -> Optional[Dict[str, Any]]:
        path = self._path(entry_name)
        if not path.is_file():
            return None
        try:
            with open(path, "rb") as f:
                entry = pickle.load(f)
        except Exception as e:
            logger.warning(f"Unreadable cache entry {path}: {e}")
            return None
        if entry.get("crc") != crc or entry.get("code") != self.code:
            return None
        if visible_max(entry["filed_dates"], data_cutoff) != entry["visible_max"]:
            return None
        return entry["mapped"]

    def put(self, entry_name: str, crc: int, dates: List[str], data_cutoff: Optional[str],
            mapped: Dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        entry = {"crc": crc, "code": self.code, "filed_dates": dates,
                 "visible_max": visible_max(dates, data_cutoff), "mapped": mapped}
        path = self._path(entry_name)
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")   # one per writer
        with open(tmp, "wb") as f:
            pickle.dump(entry, f, protocol=pickle.HIGHEST_PROTOCOL)
        try:
            os.replace(tmp, path)
        except PermissionError:
            # Windows: another process (the app, a parallel job) has the entry open. The cache is
            # only a speed-up and that process is using an equivalent entry: skip this write.
            tmp.unlink(missing_ok=True)
            logger.debug(f"Cache entry in use, not replaced: {path}")


# ---------------------------------------------------------------------------
# Shared readers: companyfacts.zip and JSON snapshots, opened once per process
# ---------------------------------------------------------------------------

_OPEN_ZIPS: Dict[tuple, tuple] = {}
_JSON_FILES: Dict[tuple, Any] = {}
_LOCK = threading.Lock()


def _file_key(path) -> tuple:
    st = os.stat(path)
    return (os.path.abspath(path), st.st_size, st.st_mtime_ns)


def read_company_facts(zip_path, cik: str) -> Optional[Dict[str, Any]]:
    """Parsed companyfacts JSON of one CIK (a new dict on every call), or None if absent."""
    key = _file_key(zip_path)
    with _LOCK:
        if key not in _OPEN_ZIPS:
            z = zipfile.ZipFile(zip_path, "r")
            _OPEN_ZIPS[key] = (z, set(z.namelist()))
        z, names = _OPEN_ZIPS[key]
        name = f"CIK{str(cik).strip().zfill(10)}.json"
        if name not in names:
            return None
        raw = z.read(name)
    return json.loads(raw.decode("utf-8"))


def read_json_snapshot(path) -> Any:
    """Parsed JSON file, read once per process while the file is unchanged. Treat as read-only."""
    key = _file_key(path)
    with _LOCK:
        if key not in _JSON_FILES:
            with open(path, "r", encoding="utf-8") as f:
                _JSON_FILES[key] = json.load(f)
        return _JSON_FILES[key]
