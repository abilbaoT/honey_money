"""What companyfacts leaves out, read from the XBRL of the reports themselves.

companyfacts.zip only carries the standard taxonomies and only facts without dimensions, and some reports never
reach it (EIX and IDACORP have 10-Q missing at 2026-11-22). Three things that FAST needs are therefore missing
for some companies:
- the facts of a report that is not in companyfacts (the standard tags of config/financial_data.json);
- the company's own tags (e.g. `uri:PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease`);
- the shares of each class of stock on the cover page (dei:EntityCommonStockSharesOutstanding by class), with the
  trading symbol of each listed class.

For each company asked for, the XBRL instance of its last two 10-K and of the 10-Q filed after the latest one
(filed on or before the cutoff) is downloaded once and reduced to data/cache/sec_xbrl/companies/CIK<cik>.json:

    {"cik": ..., "filings": [{"accn", "form", "filed",
                              "standard": [{"tax", "tag", "start", "end", "val", "unit"}],
                              "custom": [{"tag", "start", "end", "val"}],
                              "cover": [{"member", "shares", "date", "symbol"}]}]}

The extraction (src/financials/facts.py) reads it as one more source; every fact keeps its filing date, so a run
at an earlier cutoff never sees what was filed later.
"""
import json
import logging
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from src.fetch.sec_http import fetch_sec_bytes
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
XBRLI = "{http://www.xbrl.org/2003/instance}"
XBRLDI = "{http://xbrl.org/2006/xbrldi}"
STANDARD = ("fasb.org/us-gaap", "xbrl.sec.gov/dei", "fasb.org/srt", "xbrl.ifrs.org", "xbrl.sec.gov/ecd",
            "xbrl.sec.gov/country", "xbrl.sec.gov/currency", "xbrl.sec.gov/exch", "xbrl.sec.gov/stpr", "xbrl.sec.gov/naics",
            "xbrl.sec.gov/sic", "xbrl.sec.gov/cyd", "xbrl.org/")
CLASS_AXIS = "StatementClassOfStockAxis"
FORMAT = 2   # of the company files: a new format re-reads the cached instances


def _dir() -> Path:
    return settings.CACHE_DIR / "sec_xbrl"


def company_path(cik: str) -> Path:
    return _dir() / "companies" / f"CIK{str(cik).zfill(10)}.json"


def load(cik: str) -> Optional[Dict[str, Any]]:
    p = company_path(cik)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def _reports(cik: str, cutoff: str) -> List[Dict[str, Any]]:
    """Last two 10-K and the 10-Q filed after the latest one, on or before the cutoff (latest first)."""
    from src.deep.collect import filings

    rows = [r for r in filings(cik, online=True, cutoff=cutoff)
            if r["filingDate"] <= cutoff and r.get("isXBRL") and r["form"] in ("10-K", "10-KT", "10-Q")]
    annual = [r for r in rows if r["form"] != "10-Q"][:2]
    if not annual:
        return rows[:3]
    quarters = [r for r in rows if r["form"] == "10-Q" and r["filingDate"] > annual[0]["filingDate"]]
    return quarters + annual


def _instance(cik: str, r: Dict[str, Any]) -> Optional[bytes]:
    """The XBRL instance of a report (read in memory: only its reduction is kept, the instances weigh ~10 MB each)."""
    stem = r["primaryDocument"].rsplit(".", 1)[0]
    return fetch_sec_bytes(f"{ARCHIVES}/{int(cik)}/{r['accessionNumber'].replace('-', '')}/{stem}_htm.xml")


def _catalog_tags() -> Dict[str, set]:
    from src.financials.config import load_config

    cfg = load_config()
    return {tax: set(cfg.tags_of(tax)) for tax in ("us-gaap", "ifrs-full")}


def parse(raw: bytes) -> Dict[str, List[Dict[str, Any]]]:
    """Facts without dimensions of the catalog's standard tags and of the company's own tags (USD), and the
    cover shares by class with their trading symbols."""
    catalog = _catalog_tags()
    root = ET.fromstring(raw)
    ctx: Dict[str, Dict[str, Any]] = {}
    for c in root.iter(f"{XBRLI}context"):
        p = c.find(f"{XBRLI}period")
        start, end, inst = (p.find(f"{XBRLI}{k}") for k in ("startDate", "endDate", "instant")) if p is not None else (None,) * 3
        if (end if end is not None else inst) is None:
            continue   # a "forever" period has no date: no fact of the catalog uses it
        dims = {m.get("dimension", "").split(":")[-1]: m.text.strip() for m in c.iter(f"{XBRLDI}explicitMember")}
        typed = bool(list(c.iter(f"{XBRLDI}typedMember")))
        ctx[c.get("id")] = {"start": start.text.strip() if start is not None else None,
                            "end": (end if end is not None else inst).text.strip(), "dims": dims, "typed": typed}
    units = {}
    for u in root.iter(f"{XBRLI}unit"):
        ms = [m.text.strip().split(":")[-1] for m in u.iter(f"{XBRLI}measure")]
        units[u.get("id")] = "/".join(ms)
    custom, standard, shares, symbols = {}, {}, {}, {}
    for el in root:
        ref = el.get("contextRef")
        if not ref or ref not in ctx or el.text is None or el.get(f"{{http://www.w3.org/2001/XMLSchema-instance}}nil") == "true":
            continue
        ns, local = el.tag[1:].split("}") if el.tag.startswith("{") else ("", el.tag)
        c = ctx[ref]
        if local == "EntityCommonStockSharesOutstanding" and "xbrl.sec.gov/dei" in ns:
            if not c["typed"] and set(c["dims"]) <= {CLASS_AXIS}:
                shares[c["dims"].get(CLASS_AXIS, "")] = (_num(el.text), c["end"])
        elif local == "TradingSymbol" and "xbrl.sec.gov/dei" in ns:
            symbols[c["dims"].get(CLASS_AXIS, "")] = el.text.strip().upper()
        elif c["dims"] or c["typed"]:
            continue
        elif "fasb.org/us-gaap" in ns or "xbrl.ifrs.org" in ns:
            tax = "us-gaap" if "us-gaap" in ns else "ifrs-full"
            v = _num(el.text)
            if local in catalog[tax] and v is not None:
                standard[(tax, local, c["start"], c["end"])] = (v, units.get(el.get("unitRef"), ""))
        elif not any(s in ns for s in STANDARD) and units.get(el.get("unitRef")) == "USD":
            v = _num(el.text)
            if v is not None:
                custom[(local, c["start"], c["end"])] = v
    cover = [{"member": m, "shares": s, "date": d, "symbol": symbols.get(m) or (symbols.get("") if m == "" else None)}
             for m, (s, d) in shares.items() if s is not None]
    return {"standard": [{"tax": x, "tag": t, "start": s, "end": e, "val": v, "unit": u} for (x, t, s, e), (v, u) in standard.items()],
            "custom": [{"tag": t, "start": s, "end": e, "val": v} for (t, s, e), v in custom.items()], "cover": cover}


def _num(text: str) -> Optional[float]:
    try:
        return float(text.strip())
    except (TypeError, ValueError):
        return None


def fetch_company(cik: str, cutoff: str) -> Dict[str, Any]:
    cik = str(cik).zfill(10)
    old = load(cik) or {}
    have = {f["accn"]: f for f in old.get("filings", [])} if old.get("format") == FORMAT else {}
    for r in _reports(cik, cutoff):
        if r["accessionNumber"] in have:
            continue
        raw = _instance(cik, r)
        if not raw:
            continue
        try:
            parsed = parse(raw)
        except ET.ParseError:
            logger.warning(f"  XBRL of {r['accessionNumber']} (CIK {cik}) unreadable")
            continue
        have[r["accessionNumber"]] = {"accn": r["accessionNumber"], "form": r["form"], "filed": r["filingDate"], **parsed}
    out = {"cik": cik, "format": FORMAT, "filings": sorted(have.values(), key=lambda f: f["filed"], reverse=True)}
    p = company_path(cik)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out), encoding="utf-8")
    return out


def run(ciks: Iterable[str], cutoff: str, workers: int = 4) -> int:
    """Downloads the XBRL of the reports of `ciks` (only what is not cached); returns the companies done."""
    ciks = sorted({str(c).zfill(10) for c in ciks})
    logger.info(f"XBRL of the reports of {len(ciks)} companies (cutoff {cutoff})...")
    done = 0

    def one(cik):
        try:
            fetch_company(cik, cutoff)
            return True
        except Exception as e:  # one company never stops the others
            logger.warning(f"  CIK {cik}: {type(e).__name__}: {e}")
            return False

    with ThreadPoolExecutor(workers) as ex:
        for ok in ex.map(one, ciks):
            done += ok
            if done % 50 == 0:
                logger.info(f"  {done}/{len(ciks)} companies")
    logger.info(f"XBRL of the reports: {done}/{len(ciks)} companies in {_dir()}")
    return done


def targets_of_runs(run_dirs: Iterable[str]) -> List[str]:
    """CIKs whose figures the reports may hold: those a screened run leaves out for missing data (DATA_QUALITY)
    and those with a calculated value (a figure is looked for in the reports before it is estimated), and those
    whose undivided cover shows no common shares."""
    out = set()
    for d in run_dirs:
        f = json.loads((Path(d) / "filter.json").read_text(encoding="utf-8"))
        out |= {c["cik"] for c in f["companies"]
                if c["failure_type"] == "DATA_QUALITY" or (c["failure_type"] != "HYGIENE" and c.get("calculated"))
                or c.get("profile") == "NO_COMMON"}   # the cover by class may show common shares after all
    return sorted(out)


def merge(data: Dict[str, Any], supp: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """companyfacts JSON of a company plus the facts of its reports (`supp`, from load()): standard facts under
    their taxonomy, the company's own tags under "custom", the cover shares by class under "cover"."""
    if not supp:
        return data
    facts = data.setdefault("facts", {})
    cover = []
    for f in supp.get("filings", []):
        meta = {"form": f["form"], "filed": f["filed"], "accn": f["accn"]}
        for x in f.get("standard", []):
            item = dict(meta, end=x["end"], val=x["val"], fy=int(x["end"][:4]))
            if x["start"]:
                item["start"] = x["start"]
            facts.setdefault(x["tax"], {}).setdefault(x["tag"], {"units": {}})["units"].setdefault(x["unit"], []).append(item)
        for x in f.get("custom", []):
            item = dict(meta, end=x["end"], val=x["val"], fy=int(x["end"][:4]))
            if x["start"]:
                item["start"] = x["start"]
            facts.setdefault("custom", {}).setdefault(x["tag"], {"units": {}})["units"].setdefault("USD", []).append(item)
        cover += [dict(c, filed=f["filed"], accn=f["accn"]) for c in f.get("cover", [])]
    data["cover"] = cover
    return data
