# -*- coding: utf-8 -*-
"""SEC documentary evidence snapshot (submissions index + primary periodic filings).

For each company of a screened run: 8-K items 1.03 / 2.04 / 4.02, late-filing notices,
and for the latest annual filings and 10-Q up to the reference date the inline XBRL
auditor tags, the audit opinion, going-concern language, ICFR conclusions and
covenant / liquidation disclosures (regular-expression analysis of the documents).
Writes data/sec_edgar/sec_documentary_evidence_snapshot_<cutoff>.json, which the
accounting-integrity and distress extractors read. Needs network access and a real
SEC_USER_AGENT in .env. Analysed annual / quarterly reports are kept in data/cache, so a
later run only downloads the submissions index and the reports it has not seen.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import html
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


from src.fetch.sec_http import fetch_sec_bytes
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

# Latest filing date considered when selecting periodic filings; set by run().
REFERENCE_DATE = ""
# Analysed periodic filings, one file per accession; the key includes this module's source.
_ANALYSIS_CODE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


AUDIT_FIRM_SIGNATURE_RE = re.compile(
    r"/s/\s*([A-Za-z0-9&.,'\-\s]{3,75}?(?:LLP|L\.L\.P\.|P\.C\.|PC|P\.A\.|PA|PLLC|Inc\.|Ltd\.))",
    re.IGNORECASE,
)


def _strip_html_to_text(doc_html: str) -> str:
    # Remove script/style/ix:header hidden metadata blocks before text extraction
    cleaned = re.sub(r"<(script|style|ix:header)\b[^>]*>.*?</\1>", " ", doc_html, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = cleaned.replace("\xa0", " ").replace("\u200b", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_ixbrl_tag(doc_html: str, tag_local: str) -> Optional[str]:
    vals = re.findall(
        rf'name=["\']dei:{re.escape(tag_local)}["\'][^>]*>(.*?)</ix:',
        doc_html,
        flags=re.I | re.S,
    )
    for v in vals:
        t = html.unescape(re.sub(r"<[^>]+>", "", v)).strip()
        if t:
            return re.sub(r"\s+", " ", t)
    return None


def _parse_bool_flag(raw_val: Optional[str]) -> Optional[bool]:
    if raw_val is None:
        return None
    v = raw_val.strip().lower()
    if v in ("true", "1", "yes", "☑", "☒", "\u2611", "\u2612"):
        return True
    if v in ("false", "0", "no", "☐", "\u2610"):
        return False
    return None


def analyze_periodic_filing_html(
    cik: str,
    accession: str,
    form: str,
    filed_at: str,
    acceptance_datetime: str,
    report_date: Optional[str],
    primary_document: str,
    raw_bytes: bytes,
) -> Dict[str, Any]:
    doc_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    doc_html = raw_bytes.decode("utf-8", errors="replace")

    auditor_name = _extract_ixbrl_tag(doc_html, "AuditorName")
    auditor_firm_id = _extract_ixbrl_tag(doc_html, "AuditorFirmId")
    auditor_location = _extract_ixbrl_tag(doc_html, "AuditorLocation")
    icfr_attestation_raw = _extract_ixbrl_tag(doc_html, "IcfrAuditorAttestationFlag")
    err_corr_raw = _extract_ixbrl_tag(doc_html, "DocumentFinStmtErrorCorrectionFlag")
    restat_recov_raw = _extract_ixbrl_tag(doc_html, "DocumentFinStmtRestatementRecoveryAnalysisFlag")

    icfr_attestation_flag = _parse_bool_flag(icfr_attestation_raw)
    error_correction_flag = _parse_bool_flag(err_corr_raw)
    restatement_recovery_flag = _parse_bool_flag(restat_recov_raw)

    plain = _strip_html_to_text(doc_html)
    plain_lower = plain.lower()

    is_annual = form.upper() in ("10-K", "10-KT", "20-F", "40-F")

    # ------------------------------------------------------------------
    # 1. Audit Report Inspection (Annual Reports)
    # ------------------------------------------------------------------
    opinion_type = "NOT_APPLICABLE_INTERIM" if not is_annual else "UNINSPECTED"
    auditor_icfr_opinion = "NOT_APPLICABLE_INTERIM" if not is_annual else "NOT_ATTESTED"
    auditor_going_concern = False
    opinion_locator: Optional[str] = None
    opinion_excerpt: Optional[str] = None

    if is_annual:
        report_windows: List[Tuple[int, str]] = []
        for m in re.finditer(
            r"reports?\s+of\s+independent\s+registered\s+public\s+accounting\s+firms?", plain_lower
        ):
            start = m.start()
            window = plain[start : start + 11000]
            w_low = window.lower()
            if (
                "in our opinion" in w_low
                or "we have audited" in w_low
                or "opinion on the financial statements" in w_low
                or "opinion on internal control over financial reporting" in w_low
            ):
                report_windows.append((start, window))

        # Fallback: anchor directly on PCAOB opinion blocks if heading formatted non-contiguously
        if not report_windows:
            for m in re.finditer(
                r"in our opinion,\s*(?:the\s+)?(?:accompanying\s+)?(?:consolidated\s+)?(?:financial statements|statements of net assets)",
                plain_lower,
            ):
                st = max(0, m.start() - 600)
                report_windows.append((st, plain[st : st + 10000]))

        if not auditor_name:
            for _, w in report_windows:
                m_sig = AUDIT_FIRM_SIGNATURE_RE.search(w)
                if m_sig:
                    auditor_name = re.sub(r"\s+", " ", m_sig.group(1)).strip(" ,.-")
                    break

        # Sentence-level financial statement opinion check across full document audit sections
        fs_unqual = re.search(
            r"in our opinion,.{0,280}?(?:financial statements|statements of net assets.{0,60}?|financial position).{0,200}?present fairly,\s*in all material respects",
            plain_lower,
        )
        fs_qual = re.search(
            r"in our opinion,\s*except for the (?:effects|possible effects) of.{0,280}?(?:financial statements|balance sheets).{0,200}?present fairly",
            plain_lower,
        )
        fs_adv = re.search(
            r"in our opinion,.{0,280}?(?:financial statements|balance sheets).{0,200}?do not present fairly,\s*in all material respects",
            plain_lower,
        )
        fs_disc = re.search(
            r"(?:we do not express an opinion on the accompanying|disclaimer of opinion on the (?:consolidated )?financial statements)",
            plain_lower,
        )

        if fs_disc:
            opinion_type = "DISCLAIMER"
            opinion_locator = f"{primary_document}#char_{fs_disc.start()}"
            opinion_excerpt = plain[max(0, fs_disc.start() - 40) : fs_disc.end() + 260]
        elif fs_adv:
            opinion_type = "ADVERSE"
            opinion_locator = f"{primary_document}#char_{fs_adv.start()}"
            opinion_excerpt = plain[max(0, fs_adv.start() - 40) : fs_adv.end() + 260]
        elif fs_qual:
            opinion_type = "QUALIFIED"
            opinion_locator = f"{primary_document}#char_{fs_qual.start()}"
            opinion_excerpt = plain[max(0, fs_qual.start() - 40) : fs_qual.end() + 260]
        elif fs_unqual:
            opinion_type = "UNQUALIFIED"
            opinion_locator = f"{primary_document}#char_{fs_unqual.start()}"
            opinion_excerpt = plain[max(0, fs_unqual.start() - 40) : fs_unqual.end() + 260]

        for start, w in report_windows:
            w_low = w.lower()
            for gc_m in re.finditer(
                # the auditor's doubt itself; "prepared assuming that the company will continue as a going
                # concern" alone is boilerplate of the notes, not a doubt (DSGN 10-K 2026)
                r"(?:substantial doubt[^.]{0,140}going concern|going concern[^.]{0,140}substantial doubt|material uncertainty[^.]{0,160}going concern)",
                w_low,
            ):
                ctx_before = w_low[max(0, gc_m.start() - 90) : gc_m.start()]
                if not any(
                    bp in ctx_before
                    for bp in (
                        "conclude whether",
                        "evaluate whether",
                        "assessing whether",
                        "determine whether",
                    )
                ):
                    auditor_going_concern = True
                    break

        # Sentence-level Auditor ICFR opinion check
        icfr_adv = re.search(
            r"(?:in our opinion,.{0,300}?(?:has|have|did)\s+not\s+maintained?(?:,\s*in all material respects,)?\s+effective internal control over financial reporting|adverse opinion on (?:the company's |effective )?internal control over financial reporting)",
            plain_lower,
        )
        icfr_eff = re.search(
            r"(?:also\s+)?in our opinion,.{0,300}?maintained,\s*in all material respects,\s*effective internal control over financial reporting",
            plain_lower,
        )
        if icfr_adv:
            auditor_icfr_opinion = "ADVERSE_ICFR"
        elif icfr_eff:
            auditor_icfr_opinion = "EFFECTIVE"

    # ------------------------------------------------------------------
    # 2. Item 9A / Item 4 Controls & Material Weakness Inspection
    # ------------------------------------------------------------------
    icfr_status = "UNINSPECTED"
    material_weakness_active = False
    controls_locator: Optional[str] = None
    controls_excerpt: Optional[str] = None

    ctrl_pattern = (
        r"item\s*(?:9a|15)\b.{0,40}?controls and procedures"
        if is_annual
        else r"item\s*4\b.{0,40}?controls and procedures"
    )
    ctrl_windows: List[Tuple[int, str]] = []
    for m in re.finditer(ctrl_pattern, plain_lower):
        st = m.start()
        win = plain[st : st + 12000]
        w_l = win.lower()
        if "concluded that" in w_l or "effective" in w_l or "evaluation" in w_l:
            ctrl_windows.append((st, win))

    if auditor_icfr_opinion == "ADVERSE_ICFR":
        icfr_status = "ADVERSE_ICFR"
        material_weakness_active = True

    for st, win in ctrl_windows:
        w_l = win.lower()
        ineffective_hit = re.search(
            r"(?:internal controls? over financial reporting|disclosure controls and procedures).{0,160}?\b(?:was|were|is|are)\s+(?:not\s+effective|ineffective)\b",
            w_l,
        )
        effective_hit = re.search(
            r"(?:internal controls? over financial reporting|disclosure controls and procedures).{0,160}?\b(?:was|were|is|are)\s+effective\b",
            w_l,
        )
        if ineffective_hit:
            material_weakness_active = True
            if icfr_status != "ADVERSE_ICFR":
                icfr_status = "MATERIAL_WEAKNESS"
            controls_locator = f"{primary_document}#char_{st}"
            controls_excerpt = win[max(0, ineffective_hit.start() - 40) : ineffective_hit.end() + 200]
            break
        elif effective_hit and icfr_status == "UNINSPECTED":
            icfr_status = "EFFECTIVE"
            controls_locator = f"{primary_document}#char_{st}"
            controls_excerpt = win[max(0, effective_hit.start() - 40) : effective_hit.end() + 200]

    if icfr_status == "UNINSPECTED" and auditor_icfr_opinion == "EFFECTIVE":
        icfr_status = "EFFECTIVE"

    # ------------------------------------------------------------------
    # 3. Notes Inspection: ASC 205-40 Going Concern, Covenants, Defaults, Restatement, Liquidation
    # ------------------------------------------------------------------
    notes_going_concern_status = "NONE"
    notes_going_concern_locator: Optional[str] = None
    if auditor_going_concern:
        notes_going_concern_status = "AUDITOR_SUBSTANTIAL_DOUBT"
        notes_going_concern_locator = opinion_locator
    else:
        for m in re.finditer(
            r"([A-Za-z0-9,;\-\s()']{0,120}going concern[A-Za-z0-9,;\-\s()']{0,160})",
            plain_lower,
        ):
            snippet = m.group(1)
            if any(
                bp in snippet
                for bp in (
                    "conclude whether",
                    "evaluate whether",
                    "assessing whether",
                    "no substantial doubt",
                    "does not raise substantial doubt",
                    "do not raise substantial doubt",
                )
            ):
                continue
            if "alleviate" in snippet or "mitigate" in snippet:
                notes_going_concern_status = "ALLEVIATED"
                notes_going_concern_locator = f"{primary_document}#char_{m.start()}"
            elif (
                "substantial doubt" in snippet
                and not any(
                    hyp in snippet
                    for hyp in ("could raise", "may raise", "might raise", "would raise", "if we")
                )
            ):
                notes_going_concern_status = "SUBSTANTIAL_DOUBT"
                notes_going_concern_locator = f"{primary_document}#char_{m.start()}"
                break

    # Active unwaived financial covenant breach in notes
    covenant_breach_active = False
    covenant_breach_locator: Optional[str] = None
    for m in re.finditer(
        r"(?:was|were|is|are)\s+not\s+in\s+compliance\s+with\s+(?:certain\s+|its\s+|our\s+|the\s+|applicable\s+)?(?:financial\s+)?covenants",
        plain_lower,
    ):
        ctx = plain_lower[max(0, m.start() - 60) : min(len(plain_lower), m.end() + 240)]
        if "waived" not in ctx and "waiver" not in ctx and "cured" not in ctx:
            covenant_breach_active = True
            covenant_breach_locator = f"{primary_document}#char_{m.start()}"
            break

    # Material financial statement restatement in Note 2 / Restatements section
    financial_restatement_disclosed = bool(restatement_recovery_flag is True)
    restatement_locator: Optional[str] = None
    m_rest = re.search(
        r"(?:note\s+\d+\s*[\-–—:]\s*restatement|restatement\s+of\s+previously\s+issued\s+(?:consolidated\s+)?financial\s+statements)",
        plain_lower,
    )
    if m_rest:
        ctx = plain_lower[max(0, m_rest.start() - 80) : min(len(plain_lower), m_rest.end() + 220)]
        if "immaterial" not in ctx and "would result in a restatement" not in ctx and "could result in a restatement" not in ctx:
            financial_restatement_disclosed = True
            restatement_locator = f"{primary_document}#char_{m_rest.start()}"

    # Liquidation basis or permanent cessation
    liquidation_or_cessation_active = False
    liquidation_locator: Optional[str] = None
    m_liq = re.search(
        r"(?:adopted\s+the\s+liquidation\s+basis\s+of\s+accounting|under\s+the\s+liquidation\s+basis\s+of\s+accounting)",
        plain_lower,
    )
    if m_liq:
        ctx = plain_lower[max(0, m_liq.start() - 80) : min(len(plain_lower), m_liq.end() + 160)]
        if "not adopted" not in ctx and "if we" not in ctx and "would adopt" not in ctx:
            liquidation_or_cessation_active = True
            liquidation_locator = f"{primary_document}#char_{m_liq.start()}"

    return {
        "cik": cik,
        "accession": accession,
        "form": form,
        "filed_at": filed_at,
        "acceptance_datetime": acceptance_datetime,
        "report_date": report_date,
        "primary_document": primary_document,
        "document_sha256": doc_sha256,
        "document_size_bytes": len(raw_bytes),
        "auditor_name": auditor_name,
        "auditor_firm_id": auditor_firm_id,
        "auditor_location": auditor_location,
        "icfr_attestation_flag": icfr_attestation_flag,
        "error_correction_flag": error_correction_flag,
        "restatement_recovery_flag": restatement_recovery_flag,
        "opinion_type": opinion_type,
        "auditor_icfr_opinion": auditor_icfr_opinion,
        "auditor_going_concern": auditor_going_concern,
        "opinion_locator": opinion_locator or f"{primary_document}#audit_report",
        "opinion_excerpt": opinion_excerpt,
        "icfr_status": icfr_status,
        "material_weakness_active": material_weakness_active,
        "controls_locator": controls_locator or f"{primary_document}#controls",
        "controls_excerpt": controls_excerpt,
        "notes_going_concern_status": notes_going_concern_status,
        "notes_going_concern_locator": notes_going_concern_locator,
        "covenant_breach_active": covenant_breach_active,
        "covenant_breach_locator": covenant_breach_locator,
        "financial_restatement_disclosed": financial_restatement_disclosed,
        "restatement_locator": restatement_locator,
        "liquidation_or_cessation_active": liquidation_or_cessation_active,
        "liquidation_locator": liquidation_locator,
        "inspected_sections": (
            ["AUDITOR_OPINION", "ICFR_CONTROLS", "FINANCIAL_STATEMENT_NOTES"]
            if is_annual
            else ["ICFR_CONTROLS", "FINANCIAL_STATEMENT_NOTES"]
        ),
    }


def _bankruptcy_in_text(cik_int: int, accn: str, doc: str) -> Optional[bool]:
    """Whether the text of an 8-K indexed with Item 1.03 really has that item (None if it cannot be read): the index
    is written by the filer and is sometimes wrong (config/distress.json: bankruptcy_text_pattern)."""
    from src.screening.distress import config as distress_config

    raw = fetch_sec_bytes(f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{accn.replace('-', '')}/{doc}")
    if raw is None:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw.decode("utf-8", errors="replace")))
    return bool(re.search(distress_config()["bankruptcy_text_pattern"], re.sub(r"\s+", " ", text), re.I))


def acquire_for_cik(cik: str, fallback_meta: Tuple[str, str]) -> Tuple[str, Dict[str, Any]]:
    norm_cik = str(cik).strip().zfill(10)
    cik_int = int(norm_cik)
    fallback_ticker, fallback_name = fallback_meta

    sub_url = f"https://data.sec.gov/submissions/CIK{norm_cik}.json"
    sub_bytes = fetch_sec_bytes(sub_url)
    if sub_bytes is None:
        return norm_cik, {
            "cik": norm_cik,
            "ticker": fallback_ticker,
            "sec_entity_name": fallback_name,
            "submissions_available": False,
            "issuer_reporting_profile": "UNAVAILABLE",
            "current_reports_8k": [],
            "late_filing_notifications": [],
            "periodic_filings_inspected": [],
            "foreign_6k_count": 0,
        }

    sub = json.loads(sub_bytes.decode("utf-8", errors="replace"))
    sec_name = str(sub.get("name") or fallback_name or "").strip()
    tickers = sub.get("tickers") or []
    ticker = str(fallback_ticker or (tickers[0] if tickers else "")).strip().upper()
    sic = str(sub.get("sic") or "").strip()

    rec = sub.get("filings", {}).get("recent", {})
    forms = rec.get("form", [])
    accns = rec.get("accessionNumber", [])
    f_dates = rec.get("filingDate", [])
    r_dates = rec.get("reportDate", [])
    acc_dts = rec.get("acceptanceDateTime", [])
    items_list = rec.get("items", [])
    p_docs = rec.get("primaryDocument", [])

    has_10k_family = any(f in ("10-K", "10-KT", "10-Q") for f in forms)
    has_20f_family = any(f in ("20-F", "40-F") for f in forms)
    foreign_6k_count = sum(1 for f in forms if f in ("6-K", "6-K/A"))

    if has_10k_family:
        issuer_profile = "DOMESTIC_SEC_FILER"
    elif has_20f_family or foreign_6k_count > 0:
        issuer_profile = "FOREIGN_PRIVATE_ISSUER"
    else:
        issuer_profile = "NO_RECENT_ANNUAL_REPORT"

    current_reports_8k: List[Dict[str, Any]] = []
    late_filing_notifications: List[Dict[str, Any]] = []
    annual_candidates: List[int] = []
    quarterly_candidates: List[int] = []

    for i, form in enumerate(forms):
        accn = str(accns[i])
        f_dt = str(f_dates[i])
        r_dt = str(r_dates[i]) if i < len(r_dates) and r_dates[i] else None
        a_dt = str(acc_dts[i]) if i < len(acc_dts) and acc_dts[i] else f"{f_dt}T00:00:00.000Z"
        p_doc = str(p_docs[i]) if i < len(p_docs) and p_docs[i] else ""
        raw_items = items_list[i] if i < len(items_list) else ""
        if isinstance(raw_items, list):
            parsed_items = [str(x).strip() for x in raw_items if str(x).strip()]
        else:
            parsed_items = [s.strip() for s in str(raw_items).split(",") if s.strip()]

        entry_seed = f"{norm_cik}:{accn}:{form}:{f_dt}:{','.join(parsed_items)}".encode("utf-8")
        entry_hash = hashlib.sha256(entry_seed).hexdigest()

        if form in ("8-K", "8-K/A"):
            # Retain all 8-Ks from 2019-01-01 onward plus any historical distress/restatement item
            has_key_item = any(it in ("1.03", "2.04", "4.02", "1.02", "2.06", "4.01") for it in parsed_items)
            if f_dt >= "2019-01-01" or has_key_item:
                if "1.03" in parsed_items and p_doc:
                    extra = {"bankruptcy_item_in_text": _bankruptcy_in_text(cik_int, accn, p_doc)}
                else:
                    extra = {}
                current_reports_8k.append({**extra,
                    "accession": accn,
                    "form": form,
                    "filed_at": f_dt,
                    "acceptance_datetime": a_dt,
                    "report_date": r_dt,
                    "items": parsed_items,
                    "primary_document": p_doc,
                    "entry_sha256": entry_hash,
                })
        elif form.startswith("NT "):
            late_filing_notifications.append({
                "accession": accn,
                "form": form,
                "filed_at": f_dt,
                "acceptance_datetime": a_dt,
                "report_date": r_dt,
                "primary_document": p_doc,
                "entry_sha256": entry_hash,
            })

        if form in ("10-K", "10-KT", "20-F", "40-F") and p_doc:
            annual_candidates.append(i)
        elif form == "10-Q" and p_doc:
            quarterly_candidates.append(i)

    # Select up to 2 most recent annual filings filed on or before the reference date
    selected_indices: List[int] = []
    pre_cutoff_annuals = [idx for idx in annual_candidates if str(f_dates[idx]) <= REFERENCE_DATE]
    target_annuals = pre_cutoff_annuals[:2] if pre_cutoff_annuals else annual_candidates[:1]
    selected_indices.extend(target_annuals)

    # Also select the latest 10-Q filed after the latest selected annual and on or before the reference date
    latest_annual_date = str(f_dates[target_annuals[0]]) if target_annuals else "1900-01-01"
    pre_cutoff_10qs = [
        idx
        for idx in quarterly_candidates
        if latest_annual_date < str(f_dates[idx]) <= REFERENCE_DATE
    ]
    if pre_cutoff_10qs:
        selected_indices.append(pre_cutoff_10qs[0])

    periodic_inspected: List[Dict[str, Any]] = []
    for idx in selected_indices:
        accn = str(accns[idx])
        accn_nodash = accn.replace("-", "")
        p_doc = str(p_docs[idx])
        cache_file = settings.CACHE_DIR / "sec_documents" / f"{accn}_{p_doc}.json"
        parsed_doc = None
        if cache_file.is_file():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached.get("code") == _ANALYSIS_CODE:
                parsed_doc = cached["analysis"]
        if parsed_doc is None:
            doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{accn_nodash}/{p_doc}"
            doc_bytes = fetch_sec_bytes(doc_url)
            if doc_bytes is None:
                continue
            parsed_doc = analyze_periodic_filing_html(
                cik=norm_cik,
                accession=accn,
                form=str(forms[idx]),
                filed_at=str(f_dates[idx]),
                acceptance_datetime=str(acc_dts[idx]) if idx < len(acc_dts) and acc_dts[idx] else f"{f_dates[idx]}T00:00:00.000Z",
                report_date=str(r_dates[idx]) if idx < len(r_dates) and r_dates[idx] else None,
                primary_document=p_doc,
                raw_bytes=doc_bytes,
            )
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps({"code": _ANALYSIS_CODE, "analysis": parsed_doc}), encoding="utf-8")
        periodic_inspected.append(parsed_doc)

    return norm_cik, {
        "cik": norm_cik,
        "ticker": ticker,
        "sec_entity_name": sec_name,
        "sic": sic,
        "submissions_available": True,
        "issuer_reporting_profile": issuer_profile,
        "earliest_recent_filing_date": min(f_dates) if f_dates else None,
        "latest_recent_filing_date": max(f_dates) if f_dates else None,
        "foreign_6k_count": foreign_6k_count,
        "current_reports_8k": current_reports_8k,
        "late_filing_notifications": late_filing_notifications,
        "periodic_filings_inspected": periodic_inspected,
    }


def documentary_snapshot_path(cutoff: str):
    return settings.SEC_DIR / f"sec_documentary_evidence_snapshot_{str(cutoff)[:10]}.json"


def load_documentary_snapshot(cutoff: str) -> Optional[Dict[str, Any]]:
    """The documentary snapshot of the cutoff (read-only, shared), or None if it was not fetched."""
    from src.screening.facts_cache import read_json_snapshot

    path = documentary_snapshot_path(cutoff)
    return read_json_snapshot(path) if path.is_file() else None


def collect_target_ciks(run_dir: str) -> Dict[str, Tuple[str, str]]:
    """CIK -> (ticker, name) for the survivors of the filter of run_dir (filter.json)."""
    path = Path(run_dir) / "filter.json"
    if not path.is_file():
        raise ValueError(f"No filter.json in {run_dir}; run `honey_money screen` first")
    rows = json.loads(path.read_text(encoding="utf-8"))["companies"]
    return dict(sorted((r["cik"], (r["ticker"], r["name"])) for r in rows if r["passed"]))


def run(run_dir: str, cutoff: str, workers: int = 4) -> str:
    """Acquire the documentary evidence of the companies of run_dir into the snapshot of the cutoff."""
    return run_for(collect_target_ciks(run_dir), cutoff, workers)


def run_for(target_ciks: Dict[str, Tuple[str, str]], cutoff: str, workers: int = 4) -> str:
    """Acquire the documentary evidence of {cik: (ticker, name)} into the snapshot of the cutoff.

    Companies already in that snapshot from another run are kept; these are refreshed.
    Returns the snapshot path.
    """
    global REFERENCE_DATE
    REFERENCE_DATE = cutoff
    output = documentary_snapshot_path(cutoff)
    entities_out: Dict[str, Any] = {}
    if output.is_file():
        entities_out = dict(json.loads(output.read_text(encoding="utf-8")).get("entities", {}))
    logger.info(f"SEC documents for {len(target_ciks)} companies (cutoff {cutoff})...")

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(acquire_for_cik, c, meta): c for c, meta in target_ciks.items()}
        for done, fut in enumerate(as_completed(futs), 1):
            c, payload = fut.result()
            entities_out[c] = payload
            if done % 25 == 0 or done == len(target_ciks):
                logger.info(f"  [{done}/{len(target_ciks)}] acquired ({time.monotonic() - t0:.1f}s)")

    sorted_entities = {k: entities_out[k] for k in sorted(entities_out.keys())}
    snapshot_doc = {
        "artifact_id": "sec_documentary_evidence_snapshot",
        "schema_version": "1.0.0",
        "acquisition_timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "data_cutoff": cutoff,
        "primary_reference_cutoff": REFERENCE_DATE,
        "multi_cutoff_capable": True,
        "entity_count": len(sorted_entities),
        "entities": sorted_entities,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(output)
    logger.info(f"Documentary snapshot written: {output} ({len(sorted_entities)} companies)")
    return str(output)
