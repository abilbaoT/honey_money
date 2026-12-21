"""Insiders and activists in the year before the cutoff, from the SEC filing index of the company.

Form 4 (XML of each filing):
- open-market purchases (code P) against discretionary open-market sales (code S not under a 10b5-1
  plan, by its box or a footnote that mentions the plan);
- declared holdings (`sharesOwnedFollowingTransaction`) of officers and directors (latest filing per
  owner and ownership bucket in the lookback window) to measure management skin-in-the-game.
Schedule 13D filed by others (an investor with more than 5 % and intent to influence) is counted as
an activist presence.
"""
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src.deep.collect import ARCHIVES, _get, cache_dir, filings
from src.deep.config import load
from src.deep.signals import Signal

logger = logging.getLogger(__name__)
PLAN = re.compile(r"10b5-?1", re.I)


def _v(node: Optional[ET.Element], path: str) -> Optional[str]:
    x = node.find(path) if node is not None else None
    return x.text.strip() if x is not None and x.text else None


def parse_form4(xml: bytes) -> List[Dict[str, Any]]:
    """Open-market transactions (P and S) of one Form 4."""
    root = ET.fromstring(xml)
    plan_box = _v(root, "aff10b5One") in ("1", "true")
    notes = {f.get("id"): f.text or "" for f in root.iter("footnote")}
    owner = _v(root, "reportingOwner/reportingOwnerId/rptOwnerName")
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    title = _v(rel, "officerTitle") or ("consejero" if _v(rel, "isDirector") in ("1", "true") else "")
    out = []
    for t in root.iter("nonDerivativeTransaction"):
        code = _v(t, "transactionCoding/transactionCode")
        if code not in ("P", "S"):
            continue
        shares = float(_v(t, "transactionAmounts/transactionShares/value") or 0)
        price = float(_v(t, "transactionAmounts/transactionPricePerShare/value") or 0)
        refs = [f.get("id") for f in t.iter("footnoteId")]
        planned = plan_box or any(PLAN.search(notes.get(r, "")) for r in refs)
        out.append({"date": _v(t, "transactionDate/value"), "owner": owner, "title": title, "code": code,
                    "value": shares * price, "planned": bool(planned and code == "S")})
    return out


def parse_form4_detailed(xml: bytes, filing_date: str = "", accession: str = "") -> List[Dict[str, Any]]:
    """Aggregated open-market P/S transactions per (owner, code, planned, ownership bucket) in one Form 4.

    Includes officer/director flags, title, shares traded, total USD value, post-transaction shares
    in that bucket and percentage of pre-transaction bucket holdings sold.
    """
    root = ET.fromstring(xml)
    plan_box = _v(root, "aff10b5One") in ("1", "true")
    notes = {f.get("id"): f.text or "" for f in root.iter("footnote")}
    owner_cik = (_v(root, "reportingOwner/reportingOwnerId/rptOwnerCik") or "").strip()
    owner = (_v(root, "reportingOwner/reportingOwnerId/rptOwnerName") or "").strip()
    owner_id = owner_cik or owner.upper()
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    is_officer = _v(rel, "isOfficer") in ("1", "true")
    is_director = _v(rel, "isDirector") in ("1", "true")
    is_ten_pct = _v(rel, "isTenPercentOwner") in ("1", "true")
    title = (_v(rel, "officerTitle") or ("Director" if is_director else "")).strip()

    grouped: Dict[Tuple[str, bool, str, str], Dict[str, Any]] = {}
    for t in root.iter("nonDerivativeTransaction"):
        code = _v(t, "transactionCoding/transactionCode")
        if code not in ("P", "S"):
            continue
        try:
            shares = float(_v(t, "transactionAmounts/transactionShares/value") or 0)
            price = float(_v(t, "transactionAmounts/transactionPricePerShare/value") or 0)
        except ValueError:
            continue
        if shares <= 0:
            continue
        post_txt = _v(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")
        try:
            post_shares = float(post_txt) if post_txt is not None else None
        except ValueError:
            post_shares = None
        di = (_v(t, "ownershipNature/directOrIndirectOwnership/value") or "D").upper()
        nat = (_v(t, "ownershipNature/natureOfOwnership/value") or "").strip().lower()
        refs = [f.get("id") for f in t.iter("footnoteId")]
        planned = bool(code == "S" and (plan_box or any(PLAN.search(notes.get(r, "")) for r in refs)))
        tx_date = _v(t, "transactionDate/value") or filing_date
        key = (code, planned, di, nat)
        entry = grouped.setdefault(key, {
            "accession": accession,
            "filing_date": filing_date or tx_date,
            "date": tx_date,
            "owner_id": owner_id,
            "owner": owner,
            "title": title,
            "is_officer": is_officer,
            "is_director": is_director,
            "is_ten_pct": is_ten_pct,
            "code": code,
            "planned": planned,
            "bucket": f"{di}:{nat}" if nat else di,
            "shares": 0.0,
            "value": 0.0,
            "post_shares": None,
            "tranches": 0,
        })
        entry["shares"] += shares
        entry["value"] += shares * price
        if post_shares is not None:
            entry["post_shares"] = max(0.0, post_shares)
        if tx_date and (not entry["date"] or tx_date > entry["date"]):
            entry["date"] = tx_date
        entry["tranches"] += 1

    out: List[Dict[str, Any]] = []
    for entry in grouped.values():
        entry["avg_price"] = (entry["value"] / entry["shares"]) if entry["shares"] > 0 else 0.0
        if entry["code"] == "S" and entry["post_shares"] is not None:
            pre = entry["post_shares"] + entry["shares"]
            entry["pre_shares"] = pre
            entry["pct_sold"] = (entry["shares"] / pre) if pre > 0 else None
        else:
            entry["pre_shares"] = None
            entry["pct_sold"] = None
        out.append(entry)
    return out


def parse_form4_holdings(xml: bytes, filing_date: str = "") -> List[Dict[str, Any]]:
    """Latest declared post-transaction non-derivative share holdings per ownership bucket for
    officers and directors in one Form 4 (pure 10 % institutional holders excluded)."""
    root = ET.fromstring(xml)
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    is_officer = _v(rel, "isOfficer") in ("1", "true")
    is_director = _v(rel, "isDirector") in ("1", "true")
    if not (is_officer or is_director):
        return []
    owner_cik = _v(root, "reportingOwner/reportingOwnerId/rptOwnerCik")
    owner = (_v(root, "reportingOwner/reportingOwnerId/rptOwnerName") or "").strip()
    owner_id = (owner_cik or owner.upper()).strip()
    if not owner_id:
        return []
    title = _v(rel, "officerTitle") or ("consejero" if is_director else "")
    period = _v(root, "periodOfReport") or filing_date
    # Within one filing, transactions appear in order; keep the last row per (direct/indirect, nature)
    buckets: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tag in ("nonDerivativeTransaction", "nonDerivativeHolding"):
        for node in root.iter(tag):
            sh_txt = _v(node, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")
            if not sh_txt:
                continue
            try:
                sh = float(sh_txt)
            except ValueError:
                continue
            di = (_v(node, "ownershipNature/directOrIndirectOwnership/value") or "D").upper()
            nat = (_v(node, "ownershipNature/natureOfOwnership/value") or "").strip().lower()
            tx_date = _v(node, "transactionDate/value") or period
            buckets[(di, nat)] = {
                "owner_id": owner_id, "owner": owner, "title": title,
                "bucket": (di, nat), "shares": max(0.0, sh),
                "date": tx_date, "filing_date": filing_date or tx_date,
            }
    return list(buckets.values())


def _form4_raw(cik: str, r: Dict[str, Any], online: bool) -> Optional[bytes]:
    name = r["primaryDocument"].split("/")[-1]
    dest = cache_dir() / "form4" / f"{r['accessionNumber']}.xml"
    if not dest.is_file() and not online:
        return None
    return _get(f"{ARCHIVES}/{int(cik)}/{r['accessionNumber'].replace('-', '')}/{name}", dest)


def signals(cik: str, cutoff: str, online: bool, shares: Optional[float] = None,
            price: Optional[float] = None) -> List[Signal]:
    days = load()["signals"]["insider_lookback_days"]
    since = (date.fromisoformat(cutoff) - timedelta(days=days)).isoformat()
    rows = [r for r in filings(cik, online, cutoff=cutoff) if since <= r["filingDate"] <= cutoff]
    tx: List[Dict[str, Any]] = []
    missing = 0
    # Latest holding per (owner_id, (direct/indirect, nature)) across filings in the lookback window
    latest_holdings: Dict[Tuple[str, Tuple[str, str]], Dict[str, Any]] = {}
    for r in rows:
        if r["form"] != "4":
            continue
        raw = _form4_raw(cik, r, online)
        if not raw:
            missing += 1
            continue
        try:
            trades = parse_form4(raw)
            holdings = parse_form4_holdings(raw, r["filingDate"])
            tx.extend(t for t in trades if since <= (t["date"] or r["filingDate"]) <= cutoff)
            for h in holdings:
                if h["date"] > cutoff:
                    continue
                key = (h["owner_id"], h["bucket"])
                prev = latest_holdings.get(key)
                if prev is None or (h["filing_date"], h["date"]) >= (prev["filing_date"], prev["date"]):
                    latest_holdings[key] = h
        except (ET.ParseError, ValueError):
            missing += 1
            logger.warning(f"  Form 4 {r['accessionNumber']} unreadable")
    buys = [t for t in tx if t["code"] == "P"]
    sales = [t for t in tx if t["code"] == "S" and not t["planned"]]
    planned = [t for t in tx if t["code"] == "S" and t["planned"]]
    money = lambda ts: sum(t["value"] for t in ts)
    people = lambda ts: len({t["owner"] for t in ts})
    detail = (f"{len(buys)} compras en mercado abierto ({money(buys) / 1e6:,.1f} M$, {people(buys)} personas); "
              f"{len(sales)} ventas discrecionales ({money(sales) / 1e6:,.1f} M$, {people(sales)} personas); "
              f"{len(planned)} ventas con plan 10b5-1 ({money(planned) / 1e6:,.1f} M$); Form 4 de {days} días")
    if missing:
        detail = f"Faltan {missing} Form 4. Datos parciales: {detail}"
    out = [Signal("insider_net_open_market", None if missing else money(buys) - money(sales), cutoff, detail)]
    if shares and shares > 0 and latest_holdings:
        owned = sum(h["shares"] for h in latest_holdings.values())
        owners = {h["owner_id"] for h in latest_holdings.values()}
        share_pct = min(1.0, owned / shares)
        usd_txt = f" ({owned * price / 1e6:,.0f} M$ al precio de corte)" if price else ""
        out.append(Signal(
            "insider_ownership_share", share_pct, cutoff,
            f"{owned / 1e6:,.2f} M de acciones en manos de {len(owners)} directivos y consejeros{usd_txt} "
            f"(último Form 4 de cada uno en los últimos {days} días; cota mínima si otros no han declarado)",
        ))
    d13 = [r for r in rows if re.fullmatch(r"(SC|SCHEDULE) 13D(/A)?", r["form"])]
    out.append(Signal("activist_13d", float(len(d13)), d13[0]["filingDate"] if d13 else cutoff,
                      "Schedule 13D presentados por terceros: " + (", ".join(r["filingDate"] for r in d13) or "ninguno")))
    return out
