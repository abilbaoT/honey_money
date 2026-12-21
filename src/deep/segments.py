"""Revenue by segment, product and geography, from the XBRL of the last 10-Q or 10-K filed on or before
the cutoff. Each report carries the same period of the year before, so growth is measured within one
report even when the company reorganises its segments.
"""
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from src.deep.collect import ARCHIVES, _get, cache_dir, filings
from src.deep.config import load
from src.deep.signals import Signal
from src.financials.config import load_config

logger = logging.getLogger(__name__)
XBRLI = "{http://www.xbrl.org/2003/instance}"
XBRLDI = "{http://xbrl.org/2006/xbrldi}"


def _label(member: str) -> str:
    name = member.split(":")[-1].removesuffix("Member")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)


def _contexts(root: ET.Element, axes: List[str]) -> Tuple[Dict[str, Tuple[str, str, str, str]], Dict[str, Tuple[str, str]]]:
    """Return (dim_contexts, undim_contexts):
    - dim_contexts: {context id: (axis, member, start, end)} of duration contexts with a single member of `axes`;
    - undim_contexts: {context id: (start, end)} of un-dimensioned duration contexts (for total revenue)."""
    dim, undim = {}, {}
    for c in root.iter(f"{XBRLI}context"):
        start, end = c.find(f"{XBRLI}period/{XBRLI}startDate"), c.find(f"{XBRLI}period/{XBRLI}endDate")
        if start is None or end is None or list(c.iter(f"{XBRLDI}typedMember")):
            continue
        raw_members = list(c.iter(f"{XBRLDI}explicitMember"))
        if not raw_members:
            undim[c.get("id")] = (start.text.strip(), end.text.strip())
            continue
        members = [m for m in raw_members         # "operating segments" only qualifies
                   if not (m.get("dimension", "").endswith("ConsolidationItemsAxis") and m.text.strip().endswith("OperatingSegmentsMember"))]
        if len(members) != 1:
            continue
        axis = members[0].get("dimension", "").split(":")[-1]
        if axis in axes:
            dim[c.get("id")] = (axis, members[0].text.strip(), start.text.strip(), end.text.strip())
    return dim, undim


def _find_children(target: float, items: List[Dict[str, Any]], tol: float = 0.01) -> List[int]:
    """Return indices of >=2 items whose values sum to `target` within relative tolerance `tol`."""
    n = min(len(items), 14)
    vals = [items[i]["value"] for i in range(n)]
    lo, hi = target * (1 - tol), target * (1 + tol)
    found: List[int] = []

    def dfs(idx: int, acc: float, chosen: List[int]) -> bool:
        if len(chosen) >= 2 and lo <= acc <= hi:
            found.extend(chosen)
            return True
        if acc > hi or idx >= n:
            return False
        for j in range(idx, n):
            if vals[j] <= 0:
                continue
            if dfs(j + 1, acc + vals[j], chosen + [j]):
                return True
        return False

    dfs(0, 0.0, [])
    return found


def _mark_hierarchy(axis_rows: List[Dict[str, Any]], total_revenue: Optional[float]) -> None:
    """Detect hierarchical parent-child members on a single axis (e.g. Data Center = Hyperscale + AI Clouds)
    when the axis members sum to more than total revenue, setting `parent` on detected children."""
    pos = [r for r in axis_rows if r["value"] > 0]
    if len(pos) < 3:
        return
    denom = total_revenue if (total_revenue and total_revenue > 0) else max(r["value"] for r in pos)
    if sum(r["value"] for r in pos) <= denom * 1.02:
        return
    ordered = sorted(pos, key=lambda r: -r["value"])
    for i, parent in enumerate(ordered):
        if parent.get("parent"):
            continue
        smaller = [r for r in ordered[i + 1:] if not r.get("parent") and r["value"] < parent["value"] * 0.995]
        if len(smaller) < 2:
            continue
        child_idx = _find_children(parent["value"], smaller)
        for j in child_idx:
            smaller[j]["parent"] = parent["label"]


def parse(xml: bytes, revenue_tags: List[str], axes: List[str]) -> List[Dict[str, Any]]:
    """[{axis, member, label, end, value, prior, share, months, parent}] for the latest period (quarter if any).
    Shares are computed over total (un-dimensioned) revenue when available; hierarchical children are detected."""
    root = ET.fromstring(xml)
    ctx, undim_ctx = _contexts(root, axes)
    matched_tag = None
    facts = []
    for tag in revenue_tags:
        facts = [(ctx[f.get("contextRef")], float(f.text)) for f in root.iter()
                 if f.tag.endswith("}" + tag) and f.get("contextRef") in ctx and f.text and f.get("unitRef", "").lower() == "usd"]
        if facts:
            matched_tag = tag
            break
    else:
        return []

    def days(c):
        return (date.fromisoformat(c[-1]) - date.fromisoformat(c[-2])).days

    quarter = [f for f in facts if 80 <= days(f[0]) <= 100]
    facts = quarter or [f for f in facts if 330 <= days(f[0]) <= 400]
    if not facts:
        return []
    latest = max(c[3] for c, _ in facts)

    # Un-dimensioned total revenue for the same period length & latest end date
    lo_d, hi_d = (80, 100) if quarter else (330, 400)
    totals = [float(f.text) for f in root.iter()
              if f.tag.endswith("}" + matched_tag) and f.get("contextRef") in undim_ctx
              and f.text and f.get("unitRef", "").lower() == "usd"
              and undim_ctx[f.get("contextRef")][1] == latest
              and lo_d <= days(undim_ctx[f.get("contextRef")]) <= hi_d]
    total_revenue = max(totals) if totals else None

    values: Dict[Tuple[str, str, str], float] = {}
    for (axis, member, _, end), v in facts:
        values[(axis, member, end)] = v
    out = []
    for axis in axes:
        axis_rows = []
        for (a, member, end), v in values.items():
            if a != axis or end != latest:
                continue
            prior = next((pv for (pa, m, e), pv in values.items() if pa == axis and m == member
                          and 345 <= (date.fromisoformat(latest) - date.fromisoformat(e)).days <= 385), None)
            axis_rows.append({"axis": axis, "member": member, "label": _label(member), "end": end,
                              "value": v, "prior": prior, "months": 3 if quarter else 12, "parent": None})
        _mark_hierarchy(axis_rows, total_revenue)
        denom = (total_revenue if (total_revenue and total_revenue > 0)
                 else sum(r["value"] for r in axis_rows if not r.get("parent")))
        for r in axis_rows:
            r["share"] = r["value"] / denom if denom else None
        out.extend(axis_rows)
    return out


def _instance(cik: str, r: Dict[str, Any], online: bool) -> Optional[bytes]:
    folder = cache_dir() / "filings" / r["accessionNumber"]
    stem = r["primaryDocument"].rsplit(".", 1)[0]
    dest = folder / f"{stem}_htm.xml"
    if not dest.is_file() and not online:
        return None
    return _get(f"{ARCHIVES}/{int(cik)}/{r['accessionNumber'].replace('-', '')}/{stem}_htm.xml", dest)


def signals(cik: str, cutoff: str, online: bool) -> List[Signal]:
    cfg = load()["signals"]["segments"]
    last = next((r for r in filings(cik, online, cutoff=cutoff) if r["form"] in ("10-Q", "10-K") and r["filingDate"] <= cutoff), None)
    raw = _instance(cik, last, online) if last else None
    if not raw:
        return []
    try:
        rows = parse(raw, list(load_config().concepts["revenue"].tags["us-gaap"]), cfg["axes"])
    except (ET.ParseError, ValueError):
        logger.warning(f"  XBRL of {last['accessionNumber']} unreadable")
        return []
    out = []
    for axis in cfg["axes"]:
        top = sorted((r for r in rows if r["axis"] == axis), key=lambda r: -r["value"])[: cfg["max_members"]]
        for r in top:
            if r["prior"] and r["end"] <= cutoff and r["share"] is not None:
                sub = f", parte de {r['parent']}" if r.get("parent") else ""
                out.append(Signal(f"segment:{axis.removesuffix('Axis')}:{r['label']}", r["value"] / r["prior"] - 1, r["end"],
                                  f"ingresos de {r['months']} meses {r['value'] / 1e6:,.0f} M$ ({r['share']:.0%} de los ingresos totales{sub}) "
                                  f"frente a {r['prior'] / 1e6:,.0f} M$ un año antes; {last['form']} de {last['filingDate']}"))
    return out
