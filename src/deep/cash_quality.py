"""Quality of the cash flow that feeds the DCF: whether the operating business cash can be isolated.

An issuer with a financial activity (loans to customers, customer funds held under regulation, income
that is not from contracts with customers) mixes in its operating cash flow movements of that activity
and, often, their funding. The activity is detected only from documented line items: standard XBRL
balances of the cutoff and, when the filing reconciles its cash flow, the rows of that table. Never by
ticker. When it is material and the cash of the operating business cannot be isolated with enough
evidence, the sheet is «not valuable by this method»: scenarios stay as clearly labelled diagnostic
ranges, without an actionable ceiling, a no-growth price or a permission. Neither the conventional cash
flow nor the issuer's adjusted one is adopted as the DCF flow: the reconciliation is shown row by row.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.deep.config import load

_NUM = re.compile(r"\(?\$?\s*-?\d[\d,]*(?:\.\d+)?\)?")
_YEAR = re.compile(r"\b(20\d{2})\b")
_START = re.compile(r"(?i)^net cash (?:provided by|\(?used in\)?|provided by \(used in\)) operating activities")
_END = re.compile(r"(?i)^(?:adjusted\s+)?free cash flow\b")


def _numbers(line: str) -> List[float]:
    out = []
    for m in _NUM.finditer(line):
        raw = m.group().replace("$", "").replace(" ", "")
        neg = raw.startswith("(") and raw.endswith(")") or raw.startswith("-")
        digits = raw.strip("()-").replace(",", "")
        if not digits:
            continue
        try:
            v = float(digits)
        except ValueError:
            continue
        out.append(-v if neg else v)
    return out


def _label_and_values(line: str) -> Tuple[str, List[float]]:
    """Split a table line into its label and trailing figures. A one-digit mark in brackets right after a
    word at the end of the line is a footnote («... free cash flow (1)»), not a negative figure."""
    s = re.sub(r"(?<=[A-Za-z])\s*\((\d)\)\s*$", r" [\1]", line.strip())
    m = re.search(r"(?:(?:^|\s+)\(?\$?\s*-?\d[\d,]*(?:\.\d+)?\)?)+\s*$", s)
    if not m:
        return s, []
    return s[:m.start()].strip(), _numbers(s[m.start():])


def issuer_reconciliation(text: str) -> Optional[Dict[str, Any]]:
    """The issuer's table from operating cash flow to its (adjusted) free cash flow, row by row.

    Returns {months, years, rows: [{label, values}], start, end} with the figures as written (the scale
    of the table header, usually millions) or None when the text has no such table."""
    lines = [x.strip() for x in text.splitlines()]
    for i, line in enumerate(lines):
        if not _START.match(line):
            continue
        header = " ".join(lines[max(0, i - 6):i])
        years = _YEAR.findall(header)
        months = 12 if re.search(r"(?i)year ended|twelve months", header) else (
            9 if re.search(r"(?i)nine months", header) else 6 if re.search(r"(?i)six months", header) else
            3 if re.search(r"(?i)three months", header) else None)
        scale = 1e6 if re.search(r"(?i)in millions", header) else 1e3 if re.search(r"(?i)in thousands", header) else None
        rows: List[Dict[str, Any]] = []
        pending = ""
        for line2 in lines[i:i + 30]:
            label, vals = _label_and_values(line2)
            if not vals:
                pending = f"{pending} {label}".strip()
                continue
            label = f"{pending} {label}".strip() if pending else label
            pending = ""
            label = re.sub(r'\(\s*"?CFO"?\s*\)', "", label).strip()
            rows.append({"label": label, "values": vals})
            if _END.match(label):
                break
        if len(rows) >= 3 and _END.match(rows[-1]["label"]) and months and years:
            return {"months": months, "years": [int(y) for y in years[:len(rows[0]["values"])]], "scale": scale,
                    "rows": rows, "start": rows[0]["label"], "end": rows[-1]["label"]}
    return None


def _key(label: str) -> str:
    return re.sub(r"[^a-z]+", " ", label.lower()).strip()[:60]


def twelve_months(annual: Dict[str, Any], interim: Optional[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """Rows of the last 12 months: last fiscal year + current year to date − the same period a year before.
    With no interim table the fiscal year itself. Rows that do not appear in both tables are left out."""
    if annual is None:
        return None
    if interim is None or interim["months"] == 12:
        src = interim or annual
        return [{"label": r["label"], "value": r["values"][0], "parts": {"period": r["values"][0]}} for r in src["rows"]]
    by_key = {_key(r["label"]): r for r in annual["rows"]}
    out = []
    for r in interim["rows"]:
        a = by_key.get(_key(r["label"]))
        if a is None or len(r["values"]) < 2:
            continue
        fy, now, prior = a["values"][0], r["values"][0], r["values"][1]
        out.append({"label": r["label"], "value": fy + now - prior, "parts": {"fiscal_year": fy, "ytd": now, "ytd_prior": prior}})
    return out


def _balance(raw: Dict[str, Any], tags: List[str], cutoff: str) -> Tuple[float, List[Dict[str, Any]]]:
    from src.deep.capital import instant

    total, used = 0.0, []
    for t in tags:
        pt = instant(raw, t, cutoff)
        if pt and pt[1]:
            total += float(pt[1])
            used.append({"tag": t, "as_of": pt[0], "value": float(pt[1])})
    return total, used


def _flow_ttm(raw: Dict[str, Any], tags: List[str], cutoff: str) -> Tuple[float, List[Dict[str, Any]]]:
    from src.deep.capital import annual

    total, used = 0.0, []
    for t in tags:
        pts = annual(raw, t, cutoff)
        if pts and pts[0][1]:
            total += float(pts[0][1])
            used.append({"tag": t, "as_of": pts[0][0], "value": float(pts[0][1])})
    return total, used


def assess(
    conn: Optional[sqlite3.Connection],
    cik: str,
    cutoff: str,
    doc_ids: List[str],
    *,
    revenue_ttm: Optional[float],
    ocf_ttm: Optional[float],
    capex_ttm: Optional[float],
    raw: Optional[Dict[str, Any]] = None,
    revenue_end: Optional[str] = None,
    annual_revenues: Optional[Dict[str, float]] = None,
    capex_tags_used: Optional[Any] = None,
) -> Dict[str, Any]:
    """Whether the cash flow of the DCF starting point belongs to the operating business."""
    from src.deep import capital
    from src.deep.collect import text_of

    cfg = load()["cash_quality"]
    raw_missing = False
    if raw is None:
        try:
            raw = capital.raw_facts(cik)
        except OSError:
            # Without the SEC companyfacts file the standard balances cannot be read: only the issuer's own
            # reconciliation can show a financial activity, and the gap is declared.
            raw, raw_missing = {}, True
    indicators: List[Dict[str, Any]] = []
    min_share = float(cfg["min_share_of_revenue"])
    if revenue_ttm and revenue_ttm > 0:
        for kind, tags, reader in (("loans_receivable", cfg["loan_receivable_tags"], _balance),
                                   ("customer_funds", cfg["customer_funds_tags"], _balance),
                                   ("financial_income", cfg["financial_income_tags"], _flow_ttm)):
            value, used = reader(raw, tags, cutoff)
            if used:
                indicators.append({"kind": kind, "value": value, "share_of_revenue": value / revenue_ttm,
                                   "material": value / revenue_ttm >= min_share, "tags": used})
    tables = {}
    sources = []
    for d in doc_ids:
        if not d.endswith(tuple(cfg["reconciliation_sections"])) or conn is None:
            continue
        try:
            text = text_of(conn, d)
        except (OSError, TypeError):
            continue
        t = issuer_reconciliation(text)
        if t:
            row = conn.execute("SELECT form, filed_at, url FROM document WHERE id=?", (d,)).fetchone()
            t.update(document=d, form=row["form"] if row else None, filed_at=row["filed_at"] if row else None,
                     url=row["url"] if row else None)
            tables.setdefault(t["months"], t) if t["months"] != 12 else tables.setdefault(12, t)
            sources.append(d)
    annual_t = tables.get(12)
    interim_t = next((tables[m] for m in (9, 6, 3) if m in tables), None)
    if interim_t and annual_t and interim_t["filed_at"] and annual_t["filed_at"] and interim_t["filed_at"] < annual_t["filed_at"]:
        interim_t = None
    rows = twelve_months(annual_t, interim_t) if annual_t else None
    recon = None
    if rows:
        scale = (annual_t or {}).get("scale") or 1e6
        start, end = rows[0]["value"], rows[-1]["value"]
        middle = sum(r["value"] for r in rows[1:-1])
        recon = {"rows": [dict(r, usd=r["value"] * scale) for r in rows], "scale": scale,
                 "balanced": abs(start + middle - end) <= max(2.0, 0.002 * abs(start)),
                 "operating_cash_flow": start * scale, "issuer_adjusted": end * scale,
                 "documents": sources}
        fin_rows = [r for r in rows[1:-1] if re.search(cfg["financial_row_pattern"], r["label"], re.I)]
        if fin_rows:
            indicators.append({"kind": "reconciliation_rows", "value": sum(abs(r["value"]) for r in fin_rows) * scale,
                               "share_of_revenue": (sum(abs(r["value"]) for r in fin_rows) * scale / revenue_ttm) if revenue_ttm else None,
                               "material": bool(revenue_ttm) and sum(abs(r["value"]) for r in fin_rows) * scale / revenue_ttm >= min_share,
                               "rows": [r["label"] for r in fin_rows]})
    # Investment the capex series of the extraction does not include (capitalised software): declared with its
    # effect in margin points ONLY on an aligned 12-month revenue window, never double-counted when the tag is
    # already in extracted capex and never added universally to the common catalog or DCF without review.
    from datetime import date
    from src.deep.capital import annual as annual_flow

    def _within_days(a_iso: Optional[str], b_iso: Optional[str], tol: int = 20) -> bool:
        if not a_iso or not b_iso:
            return False
        try:
            return abs((date.fromisoformat(str(a_iso)[:10]) - date.fromisoformat(str(b_iso)[:10])).days) <= tol
        except ValueError:
            return False

    used_capex = {str(t) for t in (capex_tags_used or ()) if t}
    excluded = []
    if revenue_ttm or annual_revenues:
        for tag in cfg.get("capex_like_excluded_tags") or []:
            if tag in used_capex:
                continue
            pts = annual_flow(raw, tag, cutoff)
            if pts and pts[0][1]:
                fy_end = str(pts[0][0])[:10]
                val = float(pts[0][1])
                denom: Optional[float] = None
                denom_period: Optional[str] = None
                aligned = False
                for rev_d, rev_v in (annual_revenues or {}).items():
                    if rev_v and rev_v > 0 and _within_days(rev_d, fy_end):
                        denom, denom_period, aligned = float(rev_v), str(rev_d)[:10], True
                        break
                if not aligned and revenue_ttm and revenue_ttm > 0:
                    if revenue_end is None:
                        denom, denom_period, aligned = float(revenue_ttm), None, True
                    elif _within_days(revenue_end, fy_end):
                        denom, denom_period, aligned = float(revenue_ttm), str(revenue_end)[:10], True
                excluded.append({
                    "tag": tag,
                    "fiscal_year_end": fy_end,
                    "value": val,
                    "aligned": aligned,
                    "denominator_period": denom_period,
                    "margin_points": (-val / denom) if (aligned and denom) else None,
                })
                break
    conventional = (ocf_ttm - capex_ttm) if ocf_ttm is not None and capex_ttm is not None else None
    financial = any(x["material"] for x in indicators)
    out = {"financial_activity": financial, "indicators": indicators, "reconciliation": recon,
           "conventional_fcf": conventional,
           "conventional_margin": conventional / revenue_ttm if conventional is not None and revenue_ttm else None,
           "issuer_adjusted_margin": (recon["issuer_adjusted"] / revenue_ttm) if recon and revenue_ttm else None,
           "excluded_capex": excluded, "xbrl_balances_unavailable": raw_missing,
           "valuable": True, "reason_es": None, "reason_en": None, "config_version": load()["version"]}
    if financial:
        kinds = ", ".join(sorted({x["kind"] for x in indicators if x["material"]}))
        gap = (f"; caja convencional {conventional / 1e6:,.0f} M$ frente a {recon['issuer_adjusted'] / 1e6:,.0f} M$ ajustados por el emisor"
               if recon and conventional is not None else "")
        gap_en = (f"; conventional cash flow ${conventional / 1e6:,.0f}M against ${recon['issuer_adjusted'] / 1e6:,.0f}M adjusted by the issuer"
                  if recon and conventional is not None else "")
        out.update(valuable=False,
                   reason_es=f"la caja operativa mezcla actividad financiera documentada ({kinds}) y no se puede aislar la del negocio operativo con evidencia suficiente{gap}",
                   reason_en=f"operating cash flow mixes a documented financial activity ({kinds}) and the operating business cash cannot be isolated with enough evidence{gap_en}")
    return out
