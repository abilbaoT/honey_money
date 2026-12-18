"""Maintenance of the data extraction: the companies each run leaves out for missing data, over time.

XBRL tags change (a company moves its capex to its own tag, a report never reaches companyfacts), so the fixes of
config/financial_data.json age. Every full screened run records its DATA_QUALITY cases (`data_quality_case`
table of data/federales.db), each missing metric with a category (config/data_health.json). `report()` compares a
run with the previous one of the same strategy:

    new cases     companies left out for missing data that were not in the previous run
    regressions   companies that were measured in the previous run (passed or failed the mandate) and are not now:
                  the usual sign of a changed tag
    categories    how many cases each category has, and how it moved

When a threshold of `review_when` is reached, `review()` asks the LLM (API or skill `deep-llm`): for each new case
or regression, the metric, its note and the company's own tags of its latest reports that may hold the missing
concept (the evidence). The LLM categorises the cause and proposes a fix citing only those tags. The proposals are
checked against the evidence and stored as pending (`data_quality_proposal`); the user accepts or rejects each one
(`decide()`: the application's settings or `honey_money health --accept/--reject`). Accepting an extra tag or an own
tag pattern adds it to config/financial_data.json and raises its version; an imputation or leaving the company out
is only recorded (it needs code or nothing). Without a model (review disabled, no API provider) the review is
skipped and only the deterministic report is kept. Once a review is done, the case rows of the earlier runs of the
strategy are deleted: their summary per run is enough to compare.
"""
import json
import re
import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.db import stored_path
from src.paths import config_dir

CONFIG_FILE = config_dir() / "data_health.json"
REASON = re.compile(r"^(?P<metric>[a-z0-9_]+) missing \((?P<status>[A-Z_]+)(?::\s*(?P<note>.*))?\)?$")
FINANCIAL_DATA = CONFIG_FILE.parent / "financial_data.json"
TAG_TAXONOMIES = ("us-gaap", "ifrs-full", "dei", "custom")   # what config/financial_data.json can hold for a concept
XBRL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]*$")


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _ready(conn: sqlite3.Connection) -> None:
    from src.db import migrate
    migrate(conn)


@lru_cache(maxsize=1)
def config() -> Dict[str, Any]:
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def parse_reason(reason: str) -> Optional[Tuple[str, str, str]]:
    """(metric, status, note) of a DATA_QUALITY reason of filter.json."""
    m = REASON.match(reason.strip())
    if not m:
        return None
    return m["metric"], m["status"], (m["note"] or "").rstrip(")")


def category(metric: str, status: str, note: str) -> str:
    """First rule of config/data_health.json whose metric, status and note match."""
    for rule in config()["categories"]:
        if "metric" in rule and not metric.startswith(rule["metric"]):
            continue
        if "status" in rule and status != rule["status"]:
            continue
        if "note" in rule and not re.search(rule["note"], note):
            continue
        return rule["id"]
    return "other"


def cases(filter_json: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One case per missing metric of each DATA_QUALITY company of a screened run."""
    out = []
    for c in filter_json["companies"]:
        if c["failure_type"] != "DATA_QUALITY":
            continue
        for r in c["reasons"]:
            p = parse_reason(r)
            if p is None:
                continue
            metric, status, note = p
            out.append({"cik": c["cik"], "ticker": c["ticker"], "name": c.get("name", ""), "metric": metric,
                        "status": status, "note": note, "category": category(metric, status, note)})
    return out


def record(conn: sqlite3.Connection, run_dir: str, strategy_id: str) -> int:
    """Stores the DATA_QUALITY cases of a screened run (replacing those of the same run directory)."""
    _ready(conn)
    f = json.loads((Path(run_dir) / "filter.json").read_text(encoding="utf-8"))
    run_dir = stored_path(run_dir)
    rows = cases(f)
    measured = sorted(c["cik"] for c in f["companies"] if c["failure_type"] in ("", "ECONOMIC"))
    missing = sorted({r["cik"] for r in rows})
    cats = {k: len({r["cik"] for r in rows if r["category"] == k}) for k in {r["category"] for r in rows}}
    with conn:
        conn.execute("DELETE FROM data_quality_case WHERE run_dir = ?", (run_dir,))
        conn.executemany("INSERT OR REPLACE INTO data_quality_case (run_dir, strategy_id, cutoff, cik, ticker, metric, status, "
                         "category, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [(run_dir, strategy_id, f["data_cutoff"], r["cik"], r["ticker"], r["metric"], r["status"],
                           r["category"], r["note"][:300]) for r in rows])
        conn.execute("INSERT OR REPLACE INTO data_quality_run (run_dir, strategy_id, cutoff, measured, missing, categories, "
                     "review, recorded_at) VALUES (?, ?, ?, ?, ?, ?, '', ?)",
                     (run_dir, strategy_id, f["data_cutoff"], json.dumps(measured), json.dumps(missing), json.dumps(cats), _now()))
    return len(rows)


def _run_cases(conn, run_dir: str) -> List[Dict[str, Any]]:
    cur = conn.execute("SELECT cik, ticker, metric, status, category, note FROM data_quality_case WHERE run_dir = ?", (run_dir,))
    return [dict(zip(("cik", "ticker", "metric", "status", "category", "note"), r)) for r in cur]


def report(conn: sqlite3.Connection, run_dir: str) -> Dict[str, Any]:
    """New cases, regressions and categories of a recorded run against the previous recorded run of its strategy."""
    _ready(conn)
    run_dir = stored_path(run_dir)
    row = conn.execute("SELECT strategy_id, cutoff FROM data_quality_run WHERE run_dir = ?", (run_dir,)).fetchone()
    if row is None:
        raise ValueError(f"{run_dir}: not recorded (run `honey_money health --run-dir {run_dir}` after a full screen)")
    strategy_id, cutoff = row
    prev = conn.execute("SELECT run_dir, cutoff, measured, missing, categories FROM data_quality_run WHERE strategy_id = ? "
                        "AND run_dir != ? AND cutoff <= ? ORDER BY cutoff DESC, recorded_at DESC LIMIT 1",
                        (strategy_id, run_dir, cutoff)).fetchone()
    now = _run_cases(conn, run_dir)
    before_ciks = set(json.loads(prev[3])) if prev else set()
    measured_before = set(json.loads(prev[2])) if prev else set()
    cats_now = {k: len({r["cik"] for r in now if r["category"] == k}) for k in {r["category"] for r in now}}
    cats_before = json.loads(prev[4]) if prev else {}
    new = [c for c in now if c["cik"] not in before_ciks]
    regressions = [c for c in now if c["cik"] in measured_before]
    rw = config()["review_when"]
    reasons = []
    if prev and len({c["cik"] for c in regressions}) >= rw["regressions"]:
        reasons.append(f"{len({c['cik'] for c in regressions})} regressions (>= {rw['regressions']})")
    if prev and len({c["cik"] for c in new}) >= rw["new_cases"]:
        reasons.append(f"{len({c['cik'] for c in new})} new companies left out for missing data (>= {rw['new_cases']})")
    for k, n in cats_now.items():
        b = cats_before.get(k, 0)
        if prev and n >= rw["category_growth_min_cases"] and n > b * (1 + rw["category_growth"]):
            reasons.append(f"category {k}: {b} -> {n} companies")
    return {"run_dir": run_dir, "strategy_id": strategy_id, "cutoff": cutoff, "previous": prev[0] if prev else None,
            "previous_cutoff": prev[1] if prev else None, "companies": len({c["cik"] for c in now}),
            "categories": cats_now, "categories_before": cats_before, "cases": now, "new": new, "regressions": regressions,
            "review_due": bool(reasons), "review_reasons": reasons,
            "splits": splits_report(ciks=set(json.loads(
                conn.execute("SELECT measured FROM data_quality_run WHERE run_dir = ?", (run_dir,)).fetchone()[0]
            )) | {c["cik"] for c in now})}


def splits_report(ciks: Optional[set] = None) -> Dict[str, Any]:
    """Summary of corporate split discrepancies from the unified splits registry (no automatic blocking)."""
    from src.financials import splits

    reg = splits.load_registry()
    items = splits.all_discrepancies(ciks=sorted(ciks) if ciks is not None else None)
    by_kind: Dict[str, int] = {}
    for d in items:
        k = str(d.get("kind") or "other")
        by_kind[k] = by_kind.get(k, 0) + 1
    return {
        "registry_present": splits.registry_path().is_file(),
        "updated_at": reg.get("updated_at"),
        "stats": reg.get("stats") or {},
        "discrepancy_count": len(items),
        "by_kind": by_kind,
        "items": items,
    }


def render_splits(sp_rep: Dict[str, Any], limit: int = 40) -> str:
    if not sp_rep.get("registry_present"):
        return "## Desdoblamientos\n\nRegistro de desdoblamientos no encontrado (`honey_money fetch splits`).\n"
    st = sp_rep.get("stats") or {}
    lines = [
        "## Desdoblamientos (registro único)",
        "",
        f"Actualizado: {sp_rep.get('updated_at') or 'n/d'} · Eventos SEC: {st.get('sec_events', 0)} · "
        f"Escisiones excluidas: {st.get('excluded_spinoffs', 0)} · IPOs: {st.get('ipos_detected', 0)} · "
        f"Discrepancias en alcance: {sp_rep.get('discrepancy_count', 0)}.",
    ]
    if sp_rep.get("by_kind"):
        lines += ["", "| Tipo de discrepancia | Casos |", "|---|---:|"]
        for k, n in sorted(sp_rep["by_kind"].items(), key=lambda kv: -kv[1]):
            lines.append(f"| {k} | {n} |")
    items = sp_rep.get("items") or []
    if items:
        lines.append("")
        for d in items[:limit]:
            who = d.get("ticker") or d.get("cik") or "?"
            lines.append(f"- **{who}** ({d.get('date', '')}) [{d.get('kind', '')}]: {d.get('detail', '')}")
        if len(items) > limit:
            lines.append(f"- … y {len(items) - limit} discrepancias más.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# LLM review
# ---------------------------------------------------------------------------

def _concept_of(case: Dict[str, Any]) -> str:
    """The concept the case is missing: the first word of the note when it is a concept, else the metric's."""
    from src.financials.config import load_config

    concepts = load_config().concepts
    head = case["note"].split(":")[0].strip()
    if head in concepts:
        return head
    for name in sorted(concepts, key=len, reverse=True):
        if case["metric"].startswith(name):
            return name
    return case["metric"]


def evidence(case: Dict[str, Any], cutoff: str) -> List[Dict[str, Any]]:
    """Tags of the company's latest reports (companyfacts + XBRL of its reports) whose names contain a keyword of the
    missing concept and that the catalog does not use for it: the only tags the LLM may propose."""
    from src.fetch import sec_xbrl
    from src.financials.config import load_config
    from src.screening.config.settings import settings
    from src.screening.facts_cache import read_company_facts

    rv = config()["review"]
    concept = _concept_of(case)
    words = rv["evidence_keywords"].get(concept) or rv["evidence_keywords"].get(case["metric"].split("_ttm")[0]) or []
    if not words:
        return []
    cfg = load_config().concepts.get(concept)
    used = set(cfg.tags.get("us-gaap", ())) | set(cfg.parts.get("us-gaap", ())) if cfg else set()
    data = sec_xbrl.merge(read_company_facts(settings.FACTS_ZIP_PATH, case["cik"]) or {}, sec_xbrl.load(case["cik"]))
    found: Dict[str, Dict[str, Any]] = {}
    for tax, nodes in data.get("facts", {}).items():
        if tax not in ("us-gaap", "custom"):
            continue
        for tag, node in nodes.items():
            if tag in used or not any(w.lower() in tag.lower() for w in words):
                continue
            items = [x for u in node.get("units", {}).values() for x in u if x.get("filed", "") <= cutoff]
            if not items:
                continue
            last = max(items, key=lambda x: (x["end"], x.get("filed", "")))
            found[f"{tax}:{tag}"] = {"tag": f"{tax}:{tag}", "last_period_end": last["end"], "value": last["val"],
                                     "form": last.get("form", "")}
    ranked = sorted(found.values(), key=lambda x: x["last_period_end"], reverse=True)
    return ranked[: rv["evidence_tags_per_case"]]


def review_request(rep: Dict[str, Any]) -> Tuple[str, str, Dict[str, set]]:
    """(system prompt, user prompt, {ticker: allowed tags}) of the LLM review of a report."""
    from src import i18n

    prompts = CONFIG_FILE.parent / "health_prompts"
    system = i18n.render_prompt(prompts, "review_system.md")
    template = i18n.render_prompt(prompts, "review_user.md")
    labels = {r["id"]: i18n.pick(r, "label") for r in config()["categories"]}
    picked, seen = [], set()
    for c in (rep["regressions"] + rep["new"]) or rep["cases"]:   # asked for without new cases: the current ones
        if c["cik"] in seen:
            continue
        seen.add(c["cik"])
        picked.append(c)
        if len(picked) >= config()["review"]["max_cases"]:
            break
    allowed, blocks = {}, []
    for c in picked:
        ev = evidence(c, rep["cutoff"])
        allowed[c["ticker"]] = {e["tag"] for e in ev}
        kind = "regression" if c in rep["regressions"] else "new"
        blocks.append({"ticker": c["ticker"], "kind": kind, "metric": c["metric"], "status": c["status"], "note": c["note"],
                       "category": c["category"], "evidence_tags": ev})
    user = template.format(categories=json.dumps(labels, ensure_ascii=False), cases=json.dumps(blocks, ensure_ascii=False, indent=1))
    return system, user, allowed


def validate_review(answer: Dict[str, Any], allowed: Dict[str, set]) -> List[str]:
    """A proposal may only cite tags of its case's evidence; categories must be those of the config."""
    ids = {r["id"] for r in config()["categories"]}
    errors = []
    for x in answer.get("cases", []):
        t = x.get("ticker")
        if t not in allowed:
            errors.append(f"{t}: not a case of the request")
            continue
        if x.get("category") not in ids:
            errors.append(f"{t}: unknown category {x.get('category')!r}")
        tag = (x.get("proposal") or {}).get("tag")
        if tag and tag not in allowed[t]:
            errors.append(f"{t}: tag {tag} is not in its evidence")
    return errors


def render(rep: Dict[str, Any], review: Optional[Dict[str, Any]] = None) -> str:
    from src import i18n

    labels = {r["id"]: i18n.pick(r, "label") for r in config()["categories"]}
    lines = [f"# Calidad de datos: {rep['strategy_id']} a {rep['cutoff']}", "",
             f"Ejecución anterior: {rep['previous_cutoff'] or 'ninguna'}. Empresas sin dato: {rep['companies']}.", "",
             "| Categoría | Ahora | Antes |", "|---|---:|---:|"]
    for k in sorted(set(rep["categories"]) | set(rep["categories_before"]), key=lambda k: -rep["categories"].get(k, 0)):
        lines.append(f"| {labels.get(k, k)} | {rep['categories'].get(k, 0)} | {rep['categories_before'].get(k, 0)} |")
    lines += ["", f"Regresiones (se medían en la ejecución anterior): {len({c['cik'] for c in rep['regressions']})}"]
    lines += [f"- {c['ticker']}: {c['metric']} ({c['status']}: {c['note'][:120]})" for c in rep["regressions"]]
    lines += ["", f"Revisión con LLM: {'sí — ' + '; '.join(rep['review_reasons']) if rep['review_due'] else 'no hace falta'}"]
    if review:
        lines += ["", "## Propuestas del LLM (pendientes: se aceptan o rechazan en los ajustes de la aplicación o con "
                  "`honey_money health --accept/--reject ID`)", ""]
        for x in review.get("proposals", []):
            p = x.get("proposal") or {}
            lines.append(f"- **{x['ticker']}** [{labels.get(x.get('category'), x.get('category'))}] {x.get('cause', '')} "
                         f"→ {p.get('type', '')} {p.get('concept', '')} {p.get('tag', '')}".rstrip())
        for g in review.get("patterns", []):
            lines.append(f"- Patrón común: {g}")
    if rep.get("splits"):
        lines += ["", render_splits(rep["splits"]).rstrip()]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Review, proposals and their decision
# ---------------------------------------------------------------------------

def review(conn: sqlite3.Connection, rep: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """Runs the LLM review of a report when it is due (or forced): {"status", "detail", "proposals"}.
    status: not_due | skipped (no model, or disabled) | waiting (skill queue) | rejected (cites what is not in the
    evidence) | done (proposals stored as pending, case rows of earlier runs deleted)."""
    from src.deep import llm

    if not (rep["review_due"] or force):
        return {"status": "not_due", "detail": "", "proposals": []}
    why = no_model(conn)
    if why:
        _set_review(conn, rep, f"skipped: {why}")
        return {"status": "skipped", "detail": why, "proposals": []}
    system, user, allowed = review_request(rep)
    try:
        key, answer = llm.ask(conn, f"health:{rep['strategy_id']}:{rep['cutoff']}", system, user)
    except llm.Unavailable as e:
        _set_review(conn, rep, f"skipped: {e}")
        return {"status": "skipped", "detail": str(e), "proposals": []}
    if answer is None:
        _set_review(conn, rep, "waiting")
        return {"status": "waiting", "detail": f"data/deep/queue/{key}.request.json", "proposals": []}
    errors = validate_review(answer, allowed)
    if errors:
        return {"status": "rejected", "detail": "; ".join(errors), "proposals": []}
    stored = _store_proposals(conn, rep, answer)
    _set_review(conn, rep, "done")
    purge(conn, rep)
    return {"status": "done", "detail": f"{stored} new proposals pending", "proposals": answer.get("cases", []),
            "patterns": answer.get("patterns", [])}


def no_model(conn: Optional[sqlite3.Connection] = None) -> str:
    """Why there is no model to review with ("" if there is one): the review disabled in config/data_health.json
    or the mechanical mode (no LLM). With the LLM, the queue answered by the user's assistant always has one."""
    from src.deep import llm

    if not config()["review"].get("enabled", True):
        return "the review is disabled (config/data_health.json: review.enabled)"
    if not llm.is_llm_enabled(conn):
        from src import i18n
        return i18n.choose(
            "modo mecánico (sin LLM) elegido en Ajustes",
            "mechanical mode (no LLM) selected in Settings",
        )
    return ""


def _set_review(conn, rep, status: str) -> None:
    with conn:
        conn.execute("UPDATE data_quality_run SET review = ? WHERE run_dir = ?", (status, rep["run_dir"]))


def _store_proposals(conn, rep, answer) -> int:
    ciks = {c["ticker"]: c["cik"] for c in rep["cases"]}
    n = 0
    with conn:
        for x in answer.get("cases", []):
            p = x.get("proposal") or {}
            cur = conn.execute(
                "INSERT OR IGNORE INTO data_quality_proposal (run_dir, strategy_id, cutoff, ticker, cik, category, cause, type, "
                "concept, tag, how, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (rep["run_dir"], rep["strategy_id"], rep["cutoff"], x["ticker"], ciks.get(x["ticker"], ""), x.get("category"),
                 x.get("cause", ""), p.get("type", ""), p.get("concept", ""), p.get("tag", ""), p.get("how", ""), _now()))
            n += cur.rowcount
    return n


def purge(conn: sqlite3.Connection, rep: Dict[str, Any]) -> int:
    """Deletes the case rows of the earlier runs of the strategy (their summary per run stays for the comparison)."""
    with conn:
        cur = conn.execute("DELETE FROM data_quality_case WHERE strategy_id = ? AND run_dir != ? AND cutoff <= ?",
                           (rep["strategy_id"], rep["run_dir"], rep["cutoff"]))
    return cur.rowcount


def proposals(conn: sqlite3.Connection, status: Optional[str] = "pending") -> List[Dict[str, Any]]:
    """The proposals of the LLM reviews (pending by default), latest first: what the application's settings show."""
    _ready(conn)
    sql = "SELECT * FROM data_quality_proposal" + (" WHERE status = ?" if status else "") + " ORDER BY created_at DESC, id"
    cur = conn.execute(sql, (status,) if status else ())
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur]


def decide(conn: sqlite3.Connection, proposal_id: int, accept: bool, path: Path = FINANCIAL_DATA,
           override: Optional[Dict[str, str]] = None) -> str:
    """Accepts or rejects one proposal (with optional user adjustment of type/concept/tag before accepting).
    Accepting an extra standard tag or an own tag pattern writes it into config/financial_data.json (raising
    its version, so every company is extracted again at the next run); an imputation or leaving the company
    out is only recorded. Returns what was done."""
    _ready(conn)
    cur = conn.execute("SELECT * FROM data_quality_proposal WHERE id = ?", (proposal_id,))
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"proposal {proposal_id} does not exist")
    p = dict(zip([d[0] for d in cur.description], row))
    if p["status"] != "pending":
        raise ValueError(f"proposal {proposal_id} is already {p['status']}")
    if accept and override:
        for k in ("type", "concept", "tag"):
            if override.get(k) is not None and str(override[k]).strip() != "":
                p[k] = str(override[k]).strip()
    done = "rejected"
    if accept:
        done = _apply(p, path) if p["type"] in ("add_tag", "custom_pattern") else f"accepted ({p['type']}: no configuration change)"
    with conn:
        conn.execute(
            "UPDATE data_quality_proposal SET type = ?, concept = ?, tag = ?, status = ?, decided_at = ? WHERE id = ?",
            (p["type"], p["concept"], p["tag"], "accepted" if accept else "rejected", _now(), proposal_id),
        )
    return done


def _apply(p: Dict[str, Any], path: Path) -> str:
    """Adds the proposal's tag to its concept in config/financial_data.json and raises the version."""
    data = json.loads(path.read_text(encoding="utf-8"))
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
    data["version"] = str(int(data["version"]) + 1)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    from src.financials.config import load_config
    load_config.cache_clear()
    return f"{what} (financial_data.json version {data['version']})"
