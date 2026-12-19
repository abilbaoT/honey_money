"""Automatic disk cache maintenance (LRU with active-position protection) and smart FAST refresh proposal.

Design guarantees:
- NEVER touches `federales.db`, `sec_edgar/companyfacts.zip`, `lab/`, `studies/`, `corporate_actions/`,
  `universe/`, or `market_data/`.
- Prunes ONLY recomputable caches inside `settings.CACHE_DIR` and stale run folders in `data/runs/`
  (always preserving at least the latest run per strategy). Never prunes the inputs that an offline run
  reads and cannot download again (`INPUT_CACHE_PATHS`, `INPUT_CACHE_GLOBS`): without them a repeated FAST would
  give other results, and a repeated study or Lab backtest would have no prices.
- Preserves recent files and files identified as belonging to Portfolio or Watchlist companies,
  even if the remaining cache exceeds its size target.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import logging
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from src import i18n
from src.monitoring.config import load as load_mon_cfg
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

_SEASON_LABELS: Dict[str, str] = {
    "03-15": "temporada anual 10-K (Q4)",
    "05-31": "temporada trimestral Q1",
    "08-31": "temporada trimestral Q2",
    "11-30": "temporada trimestral Q3",
}

_SEASON_LABELS_EN: Dict[str, str] = {
    "03-15": "annual 10-K season (Q4)",
    "05-31": "Q1 quarterly season",
    "08-31": "Q2 quarterly season",
    "11-30": "Q3 quarterly season",
}


def _protected_tokens(conn: Optional[sqlite3.Connection]) -> Set[str]:
    """CIKs (with & without leading zeros) and tickers of open Portfolio / active Watchlist companies."""
    if conn is None:
        return set()
    out: Set[str] = set()
    try:
        for tbl, st in (("portfolio_position", "open"), ("watchlist_item", "active")):
            for r in conn.execute(f"SELECT cik, ticker FROM {tbl} WHERE status = ?", (st,)).fetchall():
                cik = str(r["cik"] or "").strip()
                tk = str(r["ticker"] or "").strip().upper()
                if cik:
                    out.add(cik.zfill(10))
                    out.add(cik.lstrip("0") or "0")
                if tk:
                    out.add(tk)
                    out.add(tk.replace(".", "-"))
        for cik, ticker in conn.execute("SELECT DISTINCT cik, ticker FROM technical_plan"):
            out.update((str(cik).zfill(10), str(ticker).upper().replace(".", "-")))
    except sqlite3.OperationalError:
        pass
    return out


def _is_protected_file(p: Path, tokens: Set[str]) -> bool:
    if not tokens:
        return False
    # Match whole ticker fields (including V or MA), never a substring of another ticker.
    for field in p.stem.upper().split("_"):
        if field in tokens:
            return True
    # SEC submissions and accessions may use a CIK prefix or an accession directory.
    for name in (p.stem, p.parent.name):
        prefix = name.upper().split("-", 1)[0].removeprefix("CIK")
        if prefix.isdigit() and prefix in tokens:
            return True
    return False


# Inside the cache folder but inputs of the extraction, the 10-K contrast and the splits registry (src/fetch/sec_xbrl.py,
# sec_statements.py, splits.py): small, and only recoverable online, so they are never pruned.
INPUT_CACHE_PATHS = ("sec_xbrl", "sec_statements", "sec_documents", "splits_yahoo.parquet", "macro", "portfolio", "monitoring")
# Daily prices downloaded for the historical studies and the Laboratory (src/study/prices.py, technical_study.py):
# without them a repeated study, or a Lab backtest, has no listed company.
INPUT_CACHE_GLOBS = ("study/prices_*.parquet", "study/ohlcv_technical_*.parquet", "study/spy_close.csv")


def _is_input(p: Path, cache_root: Path) -> bool:
    try:
        rel = p.relative_to(cache_root)
        first = rel.parts[0]
    except (ValueError, IndexError):
        return False
    return (first in INPUT_CACHE_PATHS or (first == "deep" and len(rel.parts) > 1 and rel.parts[1] != "companyfacts")
            or any(rel.match(g) for g in INPUT_CACHE_GLOBS))


def _dir_files(root: Path) -> List[Tuple[Path, int, float]]:
    if not root.is_dir():
        return []
    cache_root = settings.CACHE_DIR
    out: List[Tuple[Path, int, float]] = []
    for p in root.rglob("*"):
        if not p.is_file() or p.name.startswith(".") or _is_input(p, cache_root):
            continue
        try:
            st = p.stat()
            out.append((p, int(st.st_size), float(st.st_mtime)))
        except OSError:
            continue
    return out


def _prune_file_list(
    entries: List[Tuple[Path, int, float]],
    limit_bytes: int,
    min_age_secs: float,
    now_ts: float,
    protected: Set[str],
) -> Tuple[int, int]:
    """Evict the oldest eligible files until the limit is met or only protected/recent files remain."""
    total = sum(sz for _, sz, _ in entries)
    if total <= limit_bytes:
        return 0, 0
    from src.financials.config import load_config
    facts = settings.CACHE_DIR / "sec_facts"
    current = facts / f"financial_data_v{load_config().version}"

    def priority(entry):
        path, _, modified = entry
        generation = 2 if current in path.parents else 0 if facts in path.parents else 1
        return generation, modified

    ordered = sorted(entries, key=priority)
    deleted_cnt = 0
    freed_bytes = 0
    for p, sz, mtime in ordered:
        if total <= limit_bytes:
            break
        if (now_ts - mtime) < min_age_secs or _is_protected_file(p, protected):
            continue
        try:
            p.unlink()
            total -= sz
            deleted_cnt += 1
            freed_bytes += sz
        except OSError:
            continue
    return deleted_cnt, freed_bytes


def _prune_old_runs(runs_dir: Path, as_of: date, retention_days: int, keep_per_strategy: int) -> Tuple[int, int]:
    """Prunes stale `data/runs/YYYY-MM-DD_<strategy>` folders while always keeping the latest per strategy."""
    if not runs_dir.is_dir():
        return 0, 0
    by_strat: Dict[str, List[Tuple[date, Path]]] = {}
    for child in runs_dir.iterdir():
        if not child.is_dir():
            continue
        parts = child.name.split("_", 1)
        if len(parts) != 2 or len(parts[0]) != 10:
            continue
        try:
            d = date.fromisoformat(parts[0])
        except ValueError:
            continue
        by_strat.setdefault(parts[1], []).append((d, child))

    deleted_runs = 0
    freed = 0
    for _strat_key, items in by_strat.items():
        items.sort(key=lambda x: x[0], reverse=True)
        for idx, (d, folder) in enumerate(items):
            if idx < keep_per_strategy:
                continue
            if (as_of - d).days <= retention_days:
                continue
            try:
                sz = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
                shutil.rmtree(folder)
                deleted_runs += 1
                freed += sz
            except OSError:
                continue
    return deleted_runs, freed


def last_maintenance():
    try:
        return json.loads((settings.CACHE_DIR / ".last_maintenance.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def prune_disk_caches(conn=None, as_of=None, force=False, cfg=None):
    from src.paths import exclusive_access

    with exclusive_access(settings.CACHE_DIR / ".maintenance.lock"):
        return _prune(conn, as_of, force, cfg)


def _prune(
    conn: Optional[sqlite3.Connection] = None,
    as_of: Optional[str] = None,
    force: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Runs automatic weekly LRU pruning over `settings.CACHE_DIR` and stale `data/runs/` folders."""
    c = cfg or load_mon_cfg()
    mc = c.get("cache_maintenance") or {}
    if not mc.get("enabled", True) and not force:
        return {"ran": False, "skipped_reason": "disabled", "files_deleted": 0, "runs_deleted": 0, "freed_mb": 0.0}

    today = date.fromisoformat((as_of or date.today().isoformat())[:10])
    cache_root = settings.CACHE_DIR
    cache_root.mkdir(parents=True, exist_ok=True)
    stamp_path = cache_root / ".last_maintenance.json"
    interval_days = int(mc.get("interval_days", 7))

    if not force and stamp_path.is_file():
        try:
            st_data = json.loads(stamp_path.read_text(encoding="utf-8"))
            last_d = date.fromisoformat(str(st_data.get("last_run_date") or "")[:10])
            if (today - last_d).days < interval_days:
                return {
                    "ran": False,
                    "skipped_reason": "interval_not_elapsed",
                    "last_run_date": last_d.isoformat(),
                    "files_deleted": 0,
                    "runs_deleted": 0,
                    "freed_mb": 0.0,
                }
        except Exception:
            pass

    now_ts = time.time()
    min_age_secs = float(mc.get("min_age_days", 7)) * 86400.0
    protected = _protected_tokens(conn)

    total_deleted = 0
    total_freed = 0

    # 1. Per-subdirectory caps
    for sub_name, limit_mb in (mc.get("subdir_limits_mb") or {}).items():
        sub_dir = cache_root / str(sub_name)
        if not sub_dir.is_dir():
            continue
        dcnt, fbytes = _prune_file_list(
            _dir_files(sub_dir), int(float(limit_mb) * 1024 * 1024), min_age_secs, now_ts, protected
        )
        total_deleted += dcnt
        total_freed += fbytes

    # 2. Global cache cap across settings.CACHE_DIR
    max_total_mb = float(mc.get("max_total_cache_mb", 2500))
    dcnt_g, fbytes_g = _prune_file_list(
        _dir_files(cache_root), int(max_total_mb * 1024 * 1024), min_age_secs, now_ts, protected
    )
    total_deleted += dcnt_g
    total_freed += fbytes_g

    # 3. Old `data/runs/` folders (always preserving latest per strategy)
    runs_deleted, runs_freed = _prune_old_runs(
        settings.DATA_DIR / "runs",
        today,
        int(mc.get("runs_retention_days", 45)),
        int(mc.get("keep_latest_runs_per_strategy", 1)),
    )
    total_freed += runs_freed

    remaining_bytes = sum(sz for _, sz, _ in _dir_files(cache_root))
    summary = {
        "ran": True,
        "last_run_date": today.isoformat(),
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files_deleted": total_deleted,
        "runs_deleted": runs_deleted,
        "freed_mb": round(total_freed / (1024 * 1024), 1),
        "protected_excess_mb": round(max(0, remaining_bytes / (1024 * 1024) - max_total_mb), 2),
        "remaining_cache_mb": round(remaining_bytes / (1024 * 1024), 1),
    }
    try:
        temp = stamp_path.with_suffix(".tmp")
        temp.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        temp.replace(stamp_path)
    except OSError:
        pass
    if total_deleted > 0 or runs_deleted > 0:
        logger.info(
            "Limpieza automática de caché: eliminados %d ficheros y %d cortes antiguos (%.1f MB liberados; caché restante %.1f MB).",
            total_deleted, runs_deleted, summary["freed_mb"], summary["remaining_cache_mb"],
        )
    return summary


# ---------------------------------------------------------------------------
# 7.3 Smart FAST re-run recommendation (Macro level change or Earnings Season)
# ---------------------------------------------------------------------------

def _latest_completed_season(today: date, close_dates: List[str]) -> Tuple[Optional[date], str]:
    """Returns `(close_date, label)` of the most recent US earnings-season close date <= `today`."""
    cands: List[Tuple[date, str]] = []
    for yr in (today.year - 1, today.year):
        for mmdd in close_dates:
            try:
                m, d = (int(x) for x in str(mmdd).split("-"))
                dt = date(yr, m, d)
                if dt <= today:
                    lbl_map = _SEASON_LABELS_EN if i18n.active_lang() == "en" else _SEASON_LABELS
                    cands.append((dt, lbl_map.get(mmdd, i18n.choose(f"temporada ({mmdd})", f"season ({mmdd})"))))
            except Exception:
                continue
    if not cands:
        return None, ""
    cands.sort(key=lambda x: x[0])
    return cands[-1]


def fast_refresh_recommendation(
    conn: Optional[sqlite3.Connection],
    as_of: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Proposes re-running FAST on the Dashboard when Macro alert level changed since the last FAST cut,
    after a US earnings season closes, or when a strategy's latest FAST run is older than `max_fast_age_days`."""
    from src import strategy_registry as SR

    empty = {"recommended": False, "reasons": [], "strategies": [], "macro_level": None, "last_season_close": None}
    if conn is None:
        return empty

    c = cfg or load_mon_cfg()
    fr = c.get("fast_refresh") or {}
    today = date.fromisoformat((as_of or date.today().isoformat())[:10])
    use_macro = bool(fr.get("propose_on_macro_level_change", True))
    use_season = bool(fr.get("propose_after_earnings_season", True))
    max_age = int(fr.get("max_fast_age_days", 45))
    close_dates = list(fr.get("earnings_season_close_dates") or ["03-15", "05-31", "08-31", "11-30"])

    last_season_d, last_season_lbl = _latest_completed_season(today, close_dates)

    # Latest Macro snapshot
    latest_macro = None
    try:
        latest_macro = conn.execute(
            "SELECT cutoff, alert_level, alert_label FROM macro_snapshot WHERE cutoff <= ? AND complete = 1 ORDER BY cutoff DESC LIMIT 1",
            (today.isoformat(),),
        ).fetchone()
    except sqlite3.OperationalError:
        latest_macro = None

    active_strats = SR.all_strategies(include_inactive=False)
    if not active_strats:
        return empty

    pending: List[Dict[str, Any]] = []
    headline_reasons: List[str] = []

    for spec in active_strats:
        try:
            row = conn.execute(
                "SELECT data_cutoff FROM fast_run WHERE strategy_id = ? AND is_control = 0 "
                "ORDER BY data_cutoff DESC, id DESC LIMIT 1",
                (spec.strategy_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            continue
        if row is None or not row["data_cutoff"]:
            continue  # First-steps card already guides users who haven't run FAST yet
        last_cut_s = str(row["data_cutoff"])[:10]
        try:
            last_cut_d = date.fromisoformat(last_cut_s)
        except ValueError:
            continue

        s_reasons: List[str] = []

        # Signal 1: Macro alert level changed since the last FAST cutoff
        if use_macro and latest_macro is not None and str(latest_macro["cutoff"])[:10] > last_cut_s:
            prev_macro = conn.execute(
                "SELECT alert_level, alert_label FROM macro_snapshot WHERE cutoff <= ? AND complete = 1 ORDER BY cutoff DESC LIMIT 1",
                (last_cut_s,),
            ).fetchone()
            cur_lvl = int(latest_macro["alert_level"] or 0)
            prev_lvl = int(prev_macro["alert_level"] or 0) if prev_macro is not None else None
            if prev_lvl is not None and cur_lvl != prev_lvl:
                cur_lbl = latest_macro["alert_label"] or i18n.choose(f"nivel {cur_lvl}", f"level {cur_lvl}")
                msg = i18n.choose(
                    f"Cambió el nivel Macro a «{cur_lbl}» desde el corte FAST del {last_cut_s}",
                    f"Macro level changed to «{cur_lbl}» since FAST cutoff {last_cut_s}",
                )
                s_reasons.append(msg)
                if msg not in headline_reasons:
                    headline_reasons.append(msg)

        # Signal 2: A US earnings season closed after the last FAST cutoff
        if use_season and last_season_d is not None and last_cut_d < last_season_d:
            msg = i18n.choose(
                f"Cerró la {last_season_lbl} ({last_season_d.isoformat()}) con nuevos resultados SEC",
                f"The {last_season_lbl} closed ({last_season_d.isoformat()}) with new SEC filings",
            )
            s_reasons.append(msg)
            if msg not in headline_reasons:
                headline_reasons.append(msg)

        # Signal 3: Age fallback (> max_fast_age_days)
        age_days = (today - last_cut_d).days
        if not s_reasons and age_days > max_age:
            msg = i18n.choose(
                f"Han pasado {age_days} días desde el último corte FAST ({last_cut_s})",
                f"{age_days} days have elapsed since the last FAST cutoff ({last_cut_s})",
            )
            s_reasons.append(msg)
            if msg not in headline_reasons:
                headline_reasons.append(msg)

        if s_reasons:
            pending.append({
                "strategy_id": spec.strategy_id,
                "cli_key": spec.cli_key,
                "label": spec.display_name,
                "short": spec.short,
                "last_cutoff": last_cut_s,
                "age_days": age_days,
                "reasons": s_reasons,
            })

    return {
        "recommended": bool(pending),
        "reasons": headline_reasons,
        "strategies": pending,
        "macro_level": int(latest_macro["alert_level"] or 0) if latest_macro else None,
        "last_season_close": last_season_d.isoformat() if last_season_d else None,
    }
