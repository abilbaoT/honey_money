"""Distress (D5): bankruptcy, going concern and liquidation block a company after the filter.

Evidence comes from the SEC documentary snapshot of the cutoff (`federales fetch documents`):
- bankruptcy: an 8-K with Item 1.03 (bankruptcy or receivership), confirmed in its text when the snapshot read it;
- going concern: the auditor's substantial doubt in the latest annual report (PCAOB AS 2415);
- liquidation: a periodic report that discloses liquidation or cessation of operations, or a
  legal name of a liquidating entity.
A signal only blocks if it was filed in the last `max_age_days` (config/distress.json) before the
cutoff. Without documentary evidence for the company the result is NO_EVIDENCE (not blocked).
"""
import json
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.paths import config_dir

CONFIG_FILE = config_dir() / "distress.json"
BLOCKED, CLEAR, NO_EVIDENCE = "BLOCKED", "CLEAR", "NO_EVIDENCE"


@lru_cache(maxsize=1)
def config() -> Dict[str, Any]:
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


@dataclass
class Distress:
    status: str                      # BLOCKED | CLEAR | NO_EVIDENCE
    reason: str = ""                 # BANKRUPTCY | GOING_CONCERN | LIQUIDATION when blocked
    evidence: List[str] = field(default_factory=list)


def _recent(filed: str, cutoff: str) -> bool:
    if not filed or filed[:10] > cutoff:
        return False
    return (date.fromisoformat(cutoff) - date.fromisoformat(filed[:10])).days <= config()["max_age_days"]


def _item(it: Any) -> str:
    return str(it).lower().replace("item", "").strip().replace("_", ".")


def evaluate(entity: Optional[Dict[str, Any]], cutoff: str, legal_name: str = "") -> Distress:
    """Distress of one company from its entry of the documentary snapshot."""
    cfg, cutoff = config(), cutoff[:10]
    name = (legal_name or (entity or {}).get("sec_entity_name") or "").upper()
    kw = next((k for k in cfg["liquidation_name_keywords"] if k in name), None)
    if kw:
        return Distress(BLOCKED, "LIQUIDATION", [f"legal name '{name}' ({kw})"])
    if not entity:
        return Distress(NO_EVIDENCE)
    evidence: List[str] = []
    for r in entity.get("current_reports_8k", []):
        items = {_item(i) for i in r.get("items", [])}
        if (items & set(cfg["bankruptcy_8k_items"]) and _recent(r.get("filed_at", ""), cutoff)
                and r.get("bankruptcy_item_in_text") is not False):   # the index lists 1.03 but the text does not
            evidence.append(f"8-K Item 1.03 filed {r['filed_at']} ({r.get('accession')})")
    if evidence:
        return Distress(BLOCKED, "BANKRUPTCY", evidence)
    periodic = [p for p in entity.get("periodic_filings_inspected", []) if str(p.get("filed_at", ""))[:10] <= cutoff]
    annual = sorted((p for p in periodic if p.get("form") in cfg["annual_report_forms"]),
                    key=lambda p: p.get("filed_at", ""), reverse=True)
    if annual and annual[0].get("auditor_going_concern") and _recent(annual[0].get("filed_at", ""), cutoff):
        a = annual[0]
        return Distress(BLOCKED, "GOING_CONCERN", [f"auditor going-concern doubt in {a['form']} filed {a['filed_at']} ({a.get('accession')})"])
    liq = [p for p in periodic if p.get("liquidation_or_cessation_active") and _recent(p.get("filed_at", ""), cutoff)]
    if liq:
        return Distress(BLOCKED, "LIQUIDATION", [f"liquidation or cessation in {p['form']} filed {p['filed_at']}" for p in liq])
    return Distress(CLEAR)
