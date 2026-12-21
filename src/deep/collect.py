"""Gather the documents of one company published on or before the cutoff (point-in-time).

From the SEC filing index (submissions): the last 10-K and the one before (to see what changed),
the last 10-Q after it and the same quarter a year earlier, the last earnings releases (8-K 2.02,
exhibit 99.1; the older ones of the guidance years only for their outlook) and the 8-K events of the
last year. Of the 10-K: items 1, 1A, 3 and 7 and the note on contingencies. Downloads are cached under
data/cache/deep/filings; the text of each section goes to data/cache/deep/text and its index to the
`document` table. Nothing filed after the cutoff is used.
"""
import hashlib
import json
import logging
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.db import resolve_path, stored_path, upsert
from src.deep import documents as D
from src.deep.config import load
from src.fetch.sec_http import fetch_sec_bytes
from src.monitoring.config import load as monitoring_config
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"


def cache_dir() -> Path:
    return settings.CACHE_DIR / "deep"


def _get(url: str, dest: Path, refresh: bool = False, *, online: bool = True) -> Optional[bytes]:
    if dest.is_file() and not refresh:
        return dest.read_bytes()
    if not online:
        return None
    raw = fetch_sec_bytes(url)
    if raw is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    elif dest.is_file():
        return dest.read_bytes()
    return raw


def filings(cik: str, online: bool, cutoff: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every filing of the SEC index of the company, latest first. When `cutoff` requires older
    filings than SEC's `recent` window (~1,000 rows), also loads the needed archive files."""
    dest = cache_dir() / "submissions" / f"CIK{cik}.json"
    fresh = dest.is_file() and date.fromtimestamp(dest.stat().st_mtime) == date.today()
    raw = _get(f"https://data.sec.gov/submissions/CIK{cik}.json", dest, refresh=online and not fresh, online=online)
    if raw is None:
        raise RuntimeError(f"No SEC filing index for CIK {cik} (run online once)")
    payload = json.loads(raw)
    rec = payload["filings"]["recent"]
    rows = [dict(zip(rec, vals)) for vals in zip(*rec.values())]
    if cutoff:
        floor = (date.fromisoformat(cutoff) - timedelta(days=365 * 3 + 30)).isoformat()
        oldest = rows[-1]["filingDate"] if rows else "9999-12-31"
        if oldest > floor:
            for meta in payload["filings"].get("files") or []:
                if meta.get("filingTo", "") < floor or meta.get("filingFrom", "") > cutoff:
                    continue
                arch_dest = cache_dir() / "submissions" / meta["name"]
                arch_raw = _get(f"https://data.sec.gov/submissions/{meta['name']}", arch_dest) if (online or arch_dest.is_file()) else None
                if arch_raw:
                    arch = json.loads(arch_raw)
                    rows.extend(dict(zip(arch, vals)) for vals in zip(*arch.values()))
            # nothing guarantees the archive files come in date order, and callers take the first 10-K / 10-Q as the latest
    return _ordered(rows)


def _ordered(rows):
    seen = set()
    ordered = []
    for r in sorted(rows, key=lambda x: x.get("filingDate") or "", reverse=True):
        acc = r.get("accessionNumber")
        if not r.get("filingDate") or (acc and acc in seen):
            continue
        seen.add(acc)
        ordered.append(dict(r, items=",".join(x.strip() for x in (r.get("items") or "").split(","))))
    return ordered


def _event_items(cfg: Dict[str, Any]) -> set[str]:
    # The body of every material alert must be available to a blind review.
    critical = monitoring_config()["triggers"]["sec_events"]["always_critical_8k_items"]
    return set(cfg["8-K"]["event_items"]).union(critical)


def select(rows: List[Dict[str, Any]], cutoff: str) -> List[Dict[str, Any]]:
    """The filings DEEP reads, each with the role it plays; only those filed on or before the cutoff."""
    cfg = load()["documents"]
    rows = [r for r in _ordered(rows) if r["filingDate"] <= cutoff and (r.get("reportDate") or "") <= cutoff]
    out: List[Dict[str, Any]] = []
    tenk = [r for r in rows if r["form"] == "10-K"]
    if tenk:
        out.append(dict(tenk[0], role="10-K"))
        if len(tenk) > 1:
            out.append(dict(tenk[1], role="10-K prior"))
    tenq = [r for r in rows if r["form"] == "10-Q" and (not tenk or r["filingDate"] > tenk[0]["filingDate"])]
    if tenq:
        q = tenq[0]
        out.append(dict(q, role="10-Q"))
        if q.get("reportDate"):
            target = date.fromisoformat(q["reportDate"]) - timedelta(days=364)
            prior = [r for r in rows if r["form"] == "10-Q" and r["reportDate"]
                     and abs((date.fromisoformat(r["reportDate"]) - target).days) <= 20]
            if prior:
                out.append(dict(prior[0], role="10-Q prior"))
    # Amendments supplement the original filing. They are often only a few sections.
    periods = {(r["form"], r.get("reportDate")) for r in out if not r["role"].endswith("prior")}
    out += [dict(r, role=r["form"]) for r in rows if r["form"] in ("10-K/A", "10-Q/A")
            and r.get("reportDate") and (r["form"][:-2], r["reportDate"]) in periods]
    since = (date.fromisoformat(cutoff) - timedelta(days=cfg["8-K"]["lookback_days"])).isoformat()
    eightk = [r for r in rows if r["form"] in ("8-K", "8-K/A") and r["filingDate"] >= since]
    g = load()["guidance"]
    since_g = (date.fromisoformat(cutoff) - timedelta(days=365 * g["years"])).isoformat()
    releases = [r for r in rows if r["form"] in ("8-K", "8-K/A") and r["filingDate"] >= since_g and "2.02" in r["items"].split(",")]
    n = cfg["8-K"]["earnings_releases"]
    out += [dict(r, role="8-K:2.02") for r in releases[:n]]
    out += [dict(r, role="8-K:2.02 guide") for r in releases[n: g["max_releases"]]]   # older: only their outlook
    events = _event_items(cfg)
    for r in eightk:
        if events & set(r["items"].split(",")):
            out.append(dict(r, role="8-K"))
    return out


def _ex99_from_index_html(html: str) -> Optional[str]:
    """Return the filename of Exhibit 99.1 (or any EX-99*.htm) from SEC's `{accession}-index.html`."""
    candidates: List[tuple] = []
    for tr in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", html):
        tds = [re.sub(r"<[^>]+>", "", td).strip() for td in re.findall(r"(?is)<td[^>]*>(.*?)</td>", tr)]
        types = [t.upper() for t in tds if re.fullmatch(r"EX-99(?:\.\d+)?", t.strip(), re.I)]
        if not types:
            continue
        hrefs = re.findall(r'href="([^"]+)"', tr, re.I)
        for href in hrefs:
            path = href.split("doc=")[-1] if "doc=" in href else href
            fname = path.split("/")[-1].split("?")[0]
            if fname.lower().endswith((".htm", ".html")):
                ex_type = types[0]
                prio = 0 if ex_type in ("EX-99.1", "EX-99.01") else 1 if ex_type == "EX-99" else 2
                candidates.append((prio, ex_type, fname))
                break
    return sorted(candidates)[0][2] if candidates else None


def _pick_ex99(base: str, acc_dashed: str, primary: str, folder: Path, online: bool = True) -> Optional[str]:
    """Find the Exhibit 99.1 HTML filename via `{accession}-index.html` (authoritative SEC exhibit type),
    falling back to `index.json` filename patterns if the index page is unavailable."""
    idx_html = _get(f"{base}/{acc_dashed}-index.html", folder / f"{acc_dashed}-index.html", online=online)
    if idx_html:
        picked = _ex99_from_index_html(idx_html.decode("utf-8", errors="replace"))
        if picked:
            return picked
    idx = _get(f"{base}/index.json", folder / "index.json", online=online)
    items = json.loads(idx)["directory"]["item"] if idx else []
    ex = [i["name"] for i in items if "99" in i["name"].lower() and "ex" in i["name"].lower()
          and i["name"].lower().endswith((".htm", ".html"))]
    if ex:
        return sorted(ex, key=lambda n: ("991" not in n.replace(".", "").replace("-", ""), n))[0]
    # Last resort: non-primary HTML matching press release naming (e.g. q3fy27pr.htm)
    skip = {primary.lower()}
    pr = [i["name"] for i in items if i["name"].lower().endswith((".htm", ".html"))
          and i["name"].lower() not in skip
          and not re.match(r"^(?:r\d+\.htm|.*-index.*\.html?)$", i["name"], re.I)
          and any(k in i["name"].lower() for k in ("pr", "press", "release", "earn"))]
    return sorted(pr)[0] if pr else None


def _download(cik: str, r: Dict[str, Any], online: bool = True) -> Optional[Dict[str, str]]:
    """{section: text} of a filing. 10-K: items 1, 1A, 7; 10-Q: MD&A; 8-K: the body ("BODY") when it
    reports an event, and the exhibit 99.1 ("EX99") of an earnings release."""
    cfg = load()["documents"]
    acc = r["accessionNumber"].replace("-", "")
    base = f"{ARCHIVES}/{int(cik)}/{acc}"
    folder = cache_dir() / "filings" / r["accessionNumber"]
    name = r["primaryDocument"].split("/")[-1]
    raw = _get(f"{base}/{name}", folder / name, online=online)
    if raw is None:
        return None
    text = D.html_to_text(raw.decode("utf-8", errors="replace"))
    min_warn = int(cfg["min_section_warn_chars"])
    if r["role"].startswith("10-K"):
        out = D.tenk_sections(text, cfg["10-K"]["sections"])
        for sec in ("1", "1A", "7"):
            if sec == "7" and out.get("MDA"):
                continue
            if sec in cfg["10-K"]["sections"] and len(out.get(sec, "")) < min_warn:
                logger.warning(f"  10-K {r['accessionNumber']} section {sec} unusually short ({len(out.get(sec, ''))} chars)")
        note = D.contingencies_note(text)
        if note:
            out["CONT"] = note
        return out
    if r["role"].startswith("10-Q"):
        mdna = D.tenq_mdna(text)
        if len(mdna) < min_warn:
            logger.warning(f"  10-Q {r['accessionNumber']} section MDA unusually short ({len(mdna)} chars)")
        return {"MDA": mdna} if mdna else {}
    out = {}
    if _event_items(cfg) & set(r["items"].split(",")) and (
        r["role"] != "8-K:2.02 guide" or r.get("include_event")
    ):
        out["BODY"] = text
    if r["role"].startswith("8-K:2.02"):
        ex_name = _pick_ex99(base, r["accessionNumber"], name, folder, online)
        if ex_name:
            raw = _get(f"{base}/{ex_name}", folder / ex_name, online=online)
            if raw:
                r["exhibit"] = ex_name
                ex_text = D.html_to_text(raw.decode("utf-8", errors="replace"))
                if r["role"] == "8-K:2.02 guide":
                    out["GUIDE"] = D.guidance_excerpt(ex_text)
                else:
                    out["EX99"] = ex_text
    return out


def collect(conn: sqlite3.Connection, cik: str, cutoff: str, online: bool, *, missing=None) -> List[str]:
    """Indexes the documents of one company; returns the ids of those DEEP reads (not the priors)."""
    cfg = load()["documents"]
    cpt = load()["reading"]["chars_per_token"]
    chosen = select(filings(cik, online, cutoff=cutoff), cutoff)
    if missing is not None and not any(r["role"] == "10-K" for r in chosen):
        missing.append("10-K")
    events = {r["accessionNumber"] for r in chosen if r["role"] == "8-K"}
    texts: Dict[tuple, str] = {}           # (role, accession, section) -> text
    meta: Dict[tuple, Dict[str, Any]] = {}
    seen = set()
    for r in chosen:
        if r["accessionNumber"] in seen:   # an 8-K with results and an event: both sections, once
            continue
        seen.add(r["accessionNumber"])
        r["include_event"] = r["accessionNumber"] in events
        sections = _download(cik, r, online=online)
        if missing is not None and not r["role"].endswith(("prior", "guide")):
            if not sections or (r["role"] == "8-K:2.02" and not sections.get("EX99", "").strip()):
                missing.append(f"{r['form']} {r['filingDate']}")
            elif r["role"] == "10-K":
                missing.extend(f"10-K {r['filingDate']} §{sec}" for sec in ("1", "1A", "7")
                               if sec in cfg["10-K"]["sections"] and not sections.get(sec, "").strip()
                               and not (sec == "7" and sections.get("MDA")))
        if sections is None:
            logger.warning(f"  {r['form']} {r['accessionNumber']} not available (run online)")
            continue
        for sec, body in sections.items():
            if not body.strip():
                continue
            texts[(r["role"], r["accessionNumber"], sec)] = body
            meta[(r["role"], r["accessionNumber"], sec)] = r
    priors = {(role[:-len(" prior")], sec): (acc, body) for (role, acc, sec), body in texts.items()
              if role.endswith(" prior")}
    changed_priors = {f"{acc}:{sec}" for (_, sec), (acc, body) in priors.items()
                      if not conn.execute("SELECT 1 FROM document WHERE id=? AND text_sha256=?",
                                          (f"{acc}:{sec}", hashlib.sha256(body.encode("utf-8")).hexdigest())).fetchone()}
    read_ids = []
    for (role, acc, sec), body in texts.items():
        r = meta[(role, acc, sec)]
        doc_id = f"{acc}:{sec}"
        path = cache_dir() / "text" / f"{acc}_{sec}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        old_doc = conn.execute("SELECT text_sha256,cik FROM document WHERE id=?", (doc_id,)).fetchone()
        if old_doc and old_doc["cik"] != cik:
            raise ValueError(f"SEC document {doc_id} already belongs to a different CIK")
        if not path.exists() or path.read_text(encoding="utf-8") != body:
            path.write_text(body, encoding="utf-8")
        prior_id, share = None, None
        if (role, sec) in priors:
            prior_acc, prior_body = priors[(role, sec)]
            prior_id = f"{prior_acc}:{sec}"
            old = conn.execute("SELECT text_sha256, changed_share FROM document WHERE id=? AND prior_id=?",
                               (doc_id, prior_id)).fetchone()
            changes = path.with_suffix(".changes.json")
            if (old and old["text_sha256"] == sha and old["changed_share"] is not None
                    and prior_id not in changed_priors and changes.is_file()):
                share = old["changed_share"]           # same text as last time: no need to compare again
            else:
                statuses = D.compare(body, prior_body, cfg["min_paragraph_chars"], cfg["minor_edit_ratio"])
                share = D.changed_share(statuses)
                changes.write_text(json.dumps([s for _, s in statuses]), encoding="utf-8")
        if old_doc and old_doc["text_sha256"] != sha:
            conn.execute("DELETE FROM reading WHERE document_id=?", (doc_id,))
            for table in ("fact", "datum"):
                conn.execute(f"UPDATE {table} SET verified=0 WHERE document_id=?", (doc_id,))
            logger.info("  %s: texto actualizado tras extracción; se invalidan lecturas previas", doc_id)
        filename = r["exhibit"] if sec in ("GUIDE", "EX99") else r["primaryDocument"]
        upsert(conn, "document", {
            "id": doc_id, "cik": cik, "form": r["form"], "accession": acc, "section": sec,
            "items": r["items"], "filed_at": r["filingDate"], "period_end": r["reportDate"],
            "url": f"{ARCHIVES}/{int(cik)}/{acc.replace('-', '')}/{filename}",
            "text_path": stored_path(path), "text_sha256": sha,
            "tokens": len(body) // cpt, "prior_id": prior_id, "changed_share": share,
        }, ["id"])
        if not role.endswith("prior"):
            read_ids.append(doc_id)
    conn.commit()
    return read_ids


def text_of(conn: sqlite3.Connection, doc_id: str) -> str:
    row = conn.execute("SELECT text_path FROM document WHERE id=?", (doc_id,)).fetchone()
    return resolve_path(row["text_path"]).read_text(encoding="utf-8")
