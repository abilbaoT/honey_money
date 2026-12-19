"""config/financial_data.json: the tags of every concept and the extraction parameters."""
import json
import hashlib
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Tuple

from src.paths import config_dir

CONFIG_FILE = config_dir() / "financial_data.json"
TAXONOMIES = ("us-gaap", "ifrs-full", "dei")
KINDS = ("flow", "instant", "shares_avg", "shares_instant", "per_share", "per_share_instant")


@dataclass(frozen=True)
class Concept:
    name: str
    kind: str
    tags: Dict[str, Tuple[str, ...]]   # taxonomy -> tags in order of precedence
    parts: Dict[str, Tuple[str, ...]]  # taxonomy -> tags added together when no total tag is reported
    single_part: str                   # "total": one part alone is the concept; "partial": it is flagged partial
    largest_total: bool = False        # several total tags in one period: the largest wins
    fallback_tags: Tuple[str, ...] = ()  # totals that only count when no other total is reported
    custom_patterns: Tuple[str, ...] = ()  # regex on the local name of a company's own tag: totals after the standard ones
    custom_exclude: str = ""               # regex of own tags that never count (accruals, unpaid amounts)
    custom_sum: bool = False               # several own tags of one report are added (the concept split in lines)

    @property
    def is_flow(self) -> bool:
        return self.kind in ("flow", "shares_avg", "per_share")

    @property
    def is_shares(self) -> bool:
        return self.kind.startswith("shares")


@dataclass(frozen=True)
class FinancialDataConfig:
    version: str
    params: Dict
    concepts: Dict[str, Concept]

    def tags_of(self, taxonomy: str) -> Dict[str, List[str]]:
        """{tag: [concepts]} of one taxonomy (a tag may serve several concepts)."""
        out: Dict[str, List[str]] = {}
        for c in self.concepts.values():
            for t in c.tags.get(taxonomy, ()) + c.parts.get(taxonomy, ()):
                out.setdefault(t, []).append(c.name)
        return out


TAG_TAXONOMIES = ("us-gaap", "ifrs-full", "dei", "custom")   # what config/financial_data.json can hold for a concept
XBRL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]*$")


def apply_tag(data, p):
    concept = data["concepts"].get(p["concept"])
    if concept is None:
        raise ValueError(f"unknown concept {p['concept']!r}")
    tax, _, tag = str(p["tag"] or "").strip().partition(":")
    if tax not in TAG_TAXONOMIES or not XBRL_NAME.match(tag):
        # e.g. a tag typed without its taxonomy: it would raise the version and never be read by the extraction
        raise ValueError(f"tag {p['tag']!r} must be taxonomy:Name with taxonomy {', '.join(TAG_TAXONOMIES)}")
    if p["type"] == "custom_pattern" or tax == "custom":
        pattern = f"^{re.escape(tag)}$"
        concept.setdefault("custom_patterns", [])
        if pattern in concept["custom_patterns"]:
            return f"own tag {tag} already in {p['concept']} (no change)"
        concept["custom_patterns"].append(pattern)
        what = f"own tag {tag} added to {p['concept']}"
    else:
        concept.setdefault(tax, [])
        if tag in concept[tax]:
            return f"{tax}:{tag} already in {p['concept']} (no change)"
        concept[tax].append(tag)
        what = f"{tax}:{tag} added to {p['concept']}"
    return what


def catalog(conn=None):
    """Overlay only accepted extraction rules. Reinstalling or restoring needs no file edits."""
    data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    if conn is None:
        from src.db import db_path
        path = db_path()
        if not path.is_file():
            return data
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return catalog(db)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_quality_proposal'").fetchone():
        return data
    changes = []
    for kind, concept, tag in conn.execute(
        "SELECT type, concept, tag FROM data_quality_proposal WHERE status='accepted' "
        "AND type IN ('add_tag','custom_pattern') ORDER BY decided_at, id"
    ):
        result = apply_tag(data, {"type": kind, "concept": concept, "tag": tag})
        if "no change" not in result:
            changes.append((kind, concept, tag))
    if changes:
        # Distinct local catalogs must never reuse the same extraction cache.
        data["version"] += "-" + hashlib.sha256(json.dumps(changes).encode()).hexdigest()[:16]
    return data


@lru_cache(maxsize=1)
def load_config() -> FinancialDataConfig:
    data = catalog()
    concepts = {}
    for name, spec in data["concepts"].items():
        if spec["kind"] not in KINDS:
            raise ValueError(f"{CONFIG_FILE.name}: concept {name!r} has unknown kind {spec['kind']!r}")
        parts = spec.get("parts", {})
        concepts[name] = Concept(
            name=name,
            kind=spec["kind"],
            tags={t: tuple(spec.get(t, ())) for t in TAXONOMIES if spec.get(t)},
            parts={t: tuple(parts.get(t, ())) for t in TAXONOMIES if parts.get(t)},
            single_part=parts.get("single_part", "total"),
            largest_total=bool(spec.get("largest_total", False)),
            fallback_tags=tuple(spec.get("fallback_tags", ())),
            custom_patterns=tuple(spec.get("custom_patterns", ())),
            custom_exclude=spec.get("custom_exclude", ""),
            custom_sum=bool(spec.get("custom_sum", False)),
        )
    return FinancialDataConfig(version=str(data["version"]), params=data["parameters"], concepts=concepts)


def param(name: str):
    return load_config().params[name]
