"""Base rates of our own universe: what happened next to companies that were where this one is.

From every company of companyfacts.zip (about 20,000, including those that stopped filing), with the
yearly figures of their 10-Ks filed on or before the cutoff:
- growth: compound revenue growth of the next `horizon_years`, by bucket of the growth of the year;
- growth_sized (Round 7 A4): same, stratified by revenue size bucket (<1B, 1-10B, 10-100B, >100B)
  and finer upper growth buckets (25-50%, 50-100%, >100%), merging adjacent buckets when <30 cases;
- margin: change of the (FCF − SBC) margin in those years, by bucket of the starting margin;
- reacceleration: share of companies that grew more than 10 % a year in the next 3 years, by bucket of
  the growth of the year before and of the year.

Companies that stopped filing before the end of the horizon have no outcome: their share is stored
with every bucket, so the bias of looking only at survivors is visible (`stopped`).

Round 7 A3: base rates are a check, not a ceiling for growth (`reject_growth: false`). Above
`justify_percentile` (p90) a cited justification is required; growth is no longer auto-rejected
above p97.
"""
import bisect
import json
import logging
import sqlite3
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from src.deep.config import load

logger = logging.getLogger(__name__)
REVENUE = None
PCTS = (0.10, 0.25, 0.50, 0.75, 0.90, 0.97)


def _fiscal_key(end: str) -> str:
    """One key per fiscal year (src.deep.growth_model.fiscal_year_of): a 52/53-week year ending on 1 January
    2022 and the next one ending on 31 December 2022 are two years, not one."""
    from src.deep.growth_model import fiscal_year_of

    return str(fiscal_year_of(end))


def _yearly(facts: Dict[str, Any], tags: List[str], cutoff: str) -> Dict[str, float]:
    """{fiscal year: value} of yearly 10-K flows; with several tags in a year, the largest."""
    out: Dict[str, Tuple[str, float]] = {}
    for tag in tags:
        for f in facts.get(tag, {}).get("units", {}).get("USD", []):
            if f.get("form") not in ("10-K", "10-K/A") or f["filed"] > cutoff or not f.get("start"):
                continue
            if not 350 <= (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days <= 380:
                continue
            key = _fiscal_key(f["end"])
            prev = out.get(key)
            if prev is None or f["filed"] > prev[0] or (f["filed"] == prev[0] and f["val"] > prev[1]):
                out[key] = (f["filed"], f["val"])
    return {k: v for k, (_, v) in out.items()}


_ZIP: Dict[str, zipfile.ZipFile] = {}


def _zip_of(zip_path: str) -> zipfile.ZipFile:
    z = _ZIP.get(zip_path)
    if z is None:
        z = zipfile.ZipFile(zip_path)
        _ZIP[zip_path] = z
    return z


def company_rows(args) -> List[Dict[str, Any]]:
    """Observations of one company: one per year with revenue above the minimum."""
    zip_path, name, cutoff, cfg, revenue_tags = args
    try:
        facts = json.loads(_zip_of(zip_path).read(name)).get("facts", {}).get("us-gaap", {})
    except (KeyError, ValueError):
        return []
    rev = _yearly(facts, revenue_tags, cutoff)
    if len(rev) < 2:
        return []
    ocf = _yearly(facts, ["NetCashProvidedByUsedInOperatingActivities"], cutoff)
    capex = _yearly(facts, ["PaymentsToAcquirePropertyPlantAndEquipment"], cutoff)
    sbc = _yearly(facts, ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"], cutoff)
    years = {int(k): (k, v) for k, v in rev.items()}
    last = max(years)

    def margin(y: int) -> Optional[float]:
        k, r = years[y]
        return (ocf[k] - capex.get(k, 0.0) - sbc.get(k, 0.0)) / r if k in ocf and r > 0 else None

    h = cfg["horizon_years"]
    cut_year = int(cutoff[:4])
    out = []
    for y, (k, r) in years.items():
        if y < cfg["first_year"] or r < cfg["min_revenue_usd"] or y - 1 not in years or years[y - 1][1] <= 0:
            continue
        if y + h > cut_year - 1:              # the horizon has not closed yet
            continue
        g0 = r / years[y - 1][1] - 1
        row = {"g0": g0, "r0": r,
               "g_prev": (years[y - 1][1] / years[y - 2][1] - 1) if y - 2 in years and years[y - 2][1] > 0 else None,
               "m0": margin(y), "stopped": last < y + h}
        if y + h in years and years[y + h][1] > 0:
            row["g5"] = (years[y + h][1] / r) ** (1 / h) - 1
            m5, m0 = margin(y + h), row["m0"]
            row["dm5"] = m5 - m0 if m5 is not None and m0 is not None else None
        if y + 3 in years and years[y + 3][1] > 0:
            row["g3"] = (years[y + 3][1] / r) ** (1 / 3) - 1
        out.append(row)
    return out


def bucket_index(value: Optional[float], edges: List[float]) -> Optional[int]:
    if value is None:
        return None
    i = bisect.bisect_right(edges, value) - 1
    return min(max(i, 0), len(edges) - 2)


def bucket(value: Optional[float], edges: List[float]) -> Optional[str]:
    i = bucket_index(value, edges)
    return f"[{edges[i]:g}, {edges[i + 1]:g})" if i is not None else None


def size_label(edges: List[float], idx: int) -> str:
    lo, hi = edges[idx], edges[idx + 1]
    if lo <= 0:
        return f"< {hi / 1e6:,.0f} M$".replace(",", ".")
    if hi >= 1e14:
        return f"> {lo / 1e6:,.0f} M$".replace(",", ".")
    return f"{lo / 1e6:,.0f}–{hi / 1e6:,.0f} M$".replace(",", ".")


def _dist(values: List[float]) -> Dict[str, float]:
    v = sorted(values)
    return {f"p{round(p * 100)}": v[min(len(v) - 1, int(p * len(v)))] for p in PCTS}


def compute(rows: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Tuple[str, str, int, Dict[str, Any]]]:
    out = []
    gb, mb = cfg["growth_buckets"], cfg["margin_buckets"]
    sb = cfg.get("size_buckets")
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in rows:
        g_b = bucket(r["g0"], gb)
        groups.setdefault(("growth", g_b), []).append(r)
        if sb and r.get("r0") is not None:
            s_b = bucket(r["r0"], sb)
            groups.setdefault(("growth_sized", f"{s_b} | {g_b}"), []).append(r)
        if r["m0"] is not None:
            groups.setdefault(("margin", bucket(r["m0"], mb)), []).append(r)
        if r["g_prev"] is not None:
            groups.setdefault(("reacceleration", f"{bucket(r['g_prev'], gb)} → {g_b}"), []).append(r)
    for (name, b), rs in sorted(groups.items()):
        stopped = sum(r["stopped"] for r in rs) / len(rs)
        if name in ("growth", "growth_sized"):
            vals = [r["g5"] for r in rs if "g5" in r]
            content = {"stopped": stopped, "total": len(rs), **(_dist(vals) if vals else {})}
        elif name == "margin":
            vals = [r["dm5"] for r in rs if r.get("dm5") is not None]
            content = {"stopped": stopped, **(_dist(vals) if vals else {})}
        else:
            vals = [r["g3"] for r in rs if "g3" in r]
            content = {"stopped": stopped, "share_above_10pct": sum(v > 0.10 for v in vals) / len(vals) if vals else None}
        # Keep every growth_sized cell (even < min_observations) so lookup_growth can merge adjacent cells exactly
        if name == "growth_sized":
            if vals:
                out.append((name, b, len(vals), {"values": sorted(vals)[:: max(1, len(vals) // 400)], **content}))
        elif len(vals) >= cfg["min_observations"]:
            out.append((name, b, len(vals), {"values": sorted(vals)[:: max(1, len(vals) // 400)], **content}))
    return out


def run(conn: sqlite3.Connection, cutoff: str, workers: int = 6) -> Dict[str, int]:
    from src.financials.config import load_config
    from src.screening.config.settings import settings

    cfg = load()["base_rates"]
    tags = list(load_config().concepts["revenue"].tags["us-gaap"])
    with zipfile.ZipFile(settings.FACTS_ZIP_PATH) as z:
        names = [n for n in z.namelist() if n.endswith(".json")]
    rows: List[Dict[str, Any]] = []
    args = [(str(settings.FACTS_ZIP_PATH), n, cutoff, cfg, tags) for n in names]
    with ProcessPoolExecutor(workers) as ex:
        for i, r in enumerate(ex.map(company_rows, args, chunksize=200)):
            rows += r
            if i % 5000 == 0:
                logger.info(f"  base rates: {i}/{len(names)} companies, {len(rows)} observations")
    conn.execute("DELETE FROM base_rate WHERE cutoff=?", (cutoff,))
    stats = compute(rows, cfg)
    for name, b, n, content in stats:
        conn.execute("INSERT INTO base_rate VALUES (?,?,?,?,?)", (cutoff, name, b, n, json.dumps(content)))
    conn.commit()
    return {"companies": len(names), "observations": len(rows), "buckets": len(stats)}


def lookup(conn: sqlite3.Connection, cutoff: str, name: str, b: Optional[str]) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM base_rate WHERE name=? AND bucket=? AND cutoff<=? ORDER BY cutoff DESC LIMIT 1",
                       (name, b, cutoff)).fetchone()
    return dict(json.loads(row["content"]), n=row["n"], bucket=b, cutoff=row["cutoff"]) if row else None


def _merge_growth_grid(
    grid: Dict[Tuple[int, int], Dict[str, Any]],
    si: int,
    gi: int,
    growth_now: float,
    cfg: Dict[str, Any],
    ref_cut: str,
) -> Optional[Dict[str, Any]]:
    gb = cfg["growth_buckets"]
    sb = cfg["size_buckets"]
    exact = grid.get((si, gi))
    exact_n = exact["n"] if exact else 0
    exact_lbl = f"tamaño {size_label(sb, si)} y crecimiento {bucket(growth_now, gb)}"
    min_obs = cfg["min_observations"]
    if exact and exact_n >= min_obs:
        return {**exact, "cutoff": ref_cut, "bucket": exact_lbl, "exact_n": exact_n, "merged": False, "note": None}
    # Merge adjacent cells in order of closeness (prefer adjacent size, then adjacent growth)
    candidates = sorted(
        grid.keys(),
        key=lambda k: (abs(k[0] - si) + abs(k[1] - gi), abs(k[1] - gi), abs(k[0] - si)),
    )
    vals: List[float] = []
    total_n, stopped_num, total_obs = 0, 0.0, 0
    used_s, used_g = set(), set()
    for k in candidates:
        cell = grid[k]
        c_vals = cell.get("values") or []
        if c_vals:
            rep = max(1, round(cell["n"] / len(c_vals)))
            vals.extend(c_vals * rep)
        total_n += cell["n"]
        obs = cell.get("total") or cell["n"]
        stopped_num += cell.get("stopped", 0.0) * obs
        total_obs += obs
        used_s.add(k[0])
        used_g.add(k[1])
        if total_n >= min_obs:
            break
    if vals and total_n >= min_obs:
        s_lo, s_hi = min(used_s), max(used_s)
        g_lo, g_hi = min(used_g), max(used_g)
        s_span = size_label(sb, s_lo) if s_lo == s_hi else f"{size_label(sb, s_lo)} a {size_label(sb, s_hi)}"
        g_span = f"[{gb[g_lo]:g}, {gb[g_hi + 1]:g})"
        merged_lbl = f"tamaño {s_span} y crecimiento {g_span}"
        vals.sort()
        note = (f"sin comparables históricos suficientes en {exact_lbl} ({exact_n} casos); "
                f"se usa el tramo más cercano ({merged_lbl}, {total_n} casos)")
        return {
            "values": vals[:: max(1, len(vals) // 400)],
            "stopped": stopped_num / total_obs if total_obs else 0.0,
            **_dist(vals),
            "n": total_n, "cutoff": ref_cut, "bucket": merged_lbl,
            "exact_n": exact_n, "merged": True, "note": note,
        }
    return None


def _grid_from_buckets(sized: Dict[str, Dict[str, Any]], sb: List[float], gb: List[float]) -> Dict[Tuple[int, int], Dict[str, Any]]:
    sb_map = {f"[{sb[i]:g}, {sb[i + 1]:g})": i for i in range(len(sb) - 1)}
    gb_map = {f"[{gb[j]:g}, {gb[j + 1]:g})": j for j in range(len(gb) - 1)}
    grid: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for b_key, cell in sized.items():
        parts = b_key.split(" | ")
        if len(parts) == 2 and parts[0] in sb_map and parts[1] in gb_map:
            grid[(sb_map[parts[0]], gb_map[parts[1]])] = cell
    return grid


def lookup_growth_memory(tables: Dict[str, Dict[str, Dict[str, Dict[str, Any]]]], cutoff: str,
                         growth_now: Optional[float], revenue_now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Point-in-time in-memory growth base-rate lookup matching `lookup_growth` (no SQLite needed)."""
    if growth_now is None or not tables:
        return None
    avail = [c for c in tables if c <= cutoff]
    if not avail:
        return None
    ref_cut = max(avail)
    tab = tables[ref_cut]
    cfg = load()["base_rates"]
    gb = cfg["growth_buckets"]
    sb = cfg.get("size_buckets")
    gi = bucket_index(growth_now, gb)
    if sb and revenue_now is not None and tab.get("growth_sized"):
        si = bucket_index(revenue_now, sb)
        grid = _grid_from_buckets(tab["growth_sized"], sb, gb)
        merged = _merge_growth_grid(grid, si, gi, growth_now, cfg, ref_cut)
        if merged is not None:
            return merged
    b_key = bucket(growth_now, gb)
    cell = (tab.get("growth") or {}).get(b_key) if b_key else None
    return {**cell, "bucket": b_key, "cutoff": ref_cut} if cell else None


def _pit_company_chunk(args) -> Dict[str, List[Dict[str, Any]]]:
    zip_path, names, cutoffs, cfg, revenue_tags = args
    z = _zip_of(zip_path)
    out: Dict[str, List[Dict[str, Any]]] = {c: [] for c in cutoffs}
    h = cfg["horizon_years"]
    first_y = cfg["first_year"]
    min_rev = cfg["min_revenue_usd"]
    max_cut = cutoffs[-1]
    for name in names:
        try:
            facts = json.loads(z.read(name)).get("facts", {}).get("us-gaap", {})
        except (KeyError, ValueError):
            continue
        # Collect candidate annual 10-K revenue items once per company.
        items: List[Tuple[str, str, float]] = []
        for tag in revenue_tags:
            for f in facts.get(tag, {}).get("units", {}).get("USD", []):
                filed = str(f.get("filed") or "")[:10]
                if f.get("form") not in ("10-K", "10-K/A") or not filed or filed > max_cut or not f.get("start"):
                    continue
                if 350 <= (date.fromisoformat(f["end"][:10]) - date.fromisoformat(f["start"][:10])).days <= 380:
                    items.append((filed, _fiscal_key(f["end"]), float(f["val"])))
        if len(items) < 2:
            continue
        items.sort(key=lambda x: (x[0], x[2]))
        cur: Dict[str, Tuple[str, float]] = {}
        idx = 0
        n_items = len(items)
        for cut in cutoffs:
            while idx < n_items and items[idx][0] <= cut:
                filed, ym, val = items[idx]
                prev = cur.get(ym)
                if prev is None or filed > prev[0] or (filed == prev[0] and val > prev[1]):
                    cur[ym] = (filed, val)
                idx += 1
            if len(cur) < 2:
                continue
            years = {int(k): v for k, (_, v) in cur.items()}
            last = max(years)
            cut_year = int(cut[:4])
            rows_c = out[cut]
            for y, r in years.items():
                if y < first_y or r < min_rev or (y - 1) not in years or years[y - 1] <= 0:
                    continue
                if y + h > cut_year - 1:
                    continue
                row: Dict[str, Any] = {"g0": r / years[y - 1] - 1.0, "r0": r, "g_prev": None, "m0": None,
                                       "stopped": last < y + h}
                if (y + h) in years and years[y + h] > 0:
                    row["g5"] = (years[y + h] / r) ** (1.0 / h) - 1.0
                rows_c.append(row)
    return out


def build_pit_growth_tables(zip_path: str, cutoffs: List[str], workers: int = 6) -> Dict[str, Dict[str, Dict[str, Dict[str, Any]]]]:
    """Build point-in-time `growth` and `growth_sized` base-rate tables for multiple cutoffs in a single pass over companyfacts.zip."""
    from src.financials.config import load_config
    from src.screening.parallel import chunked

    ordered = sorted(set(cutoffs))
    cfg = load()["base_rates"]
    tags = list(load_config().concepts["revenue"].tags["us-gaap"])
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if n.endswith(".json")]
    by_cut: Dict[str, List[Dict[str, Any]]] = {c: [] for c in ordered}
    tasks = [(str(zip_path), ch, ordered, cfg, tags) for ch in chunked(names, max_chunk=300)]
    if workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(workers) as ex:
            for part in ex.map(_pit_company_chunk, tasks):
                for c, rs in part.items():
                    by_cut[c].extend(rs)
    else:
        for t in tasks:
            part = _pit_company_chunk(t)
            for c, rs in part.items():
                by_cut[c].extend(rs)
    tables: Dict[str, Dict[str, Dict[str, Dict[str, Any]]]] = {}
    for c in ordered:
        tab: Dict[str, Dict[str, Dict[str, Any]]] = {"growth": {}, "growth_sized": {}}
        if by_cut[c]:
            for name, b, n, content in compute(by_cut[c], cfg):
                if name in tab:
                    tab[name][b] = dict(content, n=n, bucket=b)
        tables[c] = tab
    return tables


def lookup_growth(conn: sqlite3.Connection, cutoff: str, growth_now: Optional[float],
                  revenue_now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Growth base rate stratified by size & growth (Round 7 A4), merging adjacent cells when < min_observations.
    Falls back to unstratified growth bucket if `growth_sized` has not been built yet."""
    cfg = load()["base_rates"]
    gb = cfg["growth_buckets"]
    sb = cfg.get("size_buckets")
    if growth_now is None:
        return None
    gi = bucket_index(growth_now, gb)
    if sb and revenue_now is not None:
        si = bucket_index(revenue_now, sb)
        cut_row = conn.execute("SELECT MAX(cutoff) c FROM base_rate WHERE name='growth_sized' AND cutoff<=?", (cutoff,)).fetchone()
        if cut_row and cut_row["c"]:
            ref_cut = cut_row["c"]
            rows = conn.execute("SELECT bucket, n, content FROM base_rate WHERE name='growth_sized' AND cutoff=?", (ref_cut,)).fetchall()
            sized = {r["bucket"]: dict(json.loads(r["content"]), n=r["n"], bucket=r["bucket"]) for r in rows}
            merged = _merge_growth_grid(_grid_from_buckets(sized, sb, gb), si, gi, growth_now, cfg, ref_cut)
            if merged is not None:
                return merged
    return lookup(conn, cutoff, "growth", bucket(growth_now, gb))


def percentile(dist: Dict[str, Any], value: float) -> float:
    vals = dist["values"]
    return bisect.bisect_left(vals, value) / len(vals)


def limits(conn, cutoff: str, growth_now: Optional[float], margin_now: Optional[float],
           revenue_now: Optional[float] = None) -> Dict[str, Any]:
    """The base rates of a company: {growth: dist, margin: dist} by its current buckets."""
    cfg = load()["base_rates"]
    return {"growth": lookup_growth(conn, cutoff, growth_now, revenue_now),
            "margin": lookup(conn, cutoff, "margin", bucket(margin_now, cfg["margin_buckets"]))}


def check_scenario(lim: Dict[str, Any], growth: float, margin_change: float) -> List[Tuple[str, float, str]]:
    """[(variable, percentile, 'justify'|'reject')] of the assumptions above the limits.
    Round 7 A3: when `base_rates.reject_growth` is False, growth above p90 requires citation but is not auto-rejected."""
    cfg = load()["base_rates"]
    reject_growth = cfg.get("reject_growth", True)
    out = []
    for var, dist, v in (("revenue_growth", lim.get("growth"), growth), ("fcf_margin", lim.get("margin"), margin_change)):
        if not dist:
            continue
        p = percentile(dist, v)
        can_reject = reject_growth if var == "revenue_growth" else True
        if can_reject and p > cfg["reject_percentile"]:
            out.append((var, p, "reject"))
        elif p > cfg["justify_percentile"]:
            out.append((var, p, "justify"))
    return out
