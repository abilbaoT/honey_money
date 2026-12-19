"""Dynamic strategy registry: `config/strategies/*.json` is the single source of truth.

Every strategy JSON in `config/strategies/` (and any matching DEEP profile in
`config/deep_strategies/`) is discovered automatically at runtime and synced into
SQLite's `strategy_registry` table so historical positions, journal entries and
track-record views retain display names even if a strategy file is later archived.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.db import db_path
from src.paths import config_dir, user_deep_strategies_dir, user_strategies_dir

STRATEGIES_DIR = config_dir() / "strategies"
DEEP_STRATEGIES_DIR = config_dir() / "deep_strategies"

EXTERNAL_STRATEGY_ID = "EXTERNAL"
EXTERNAL_LABEL = "Externa (sin análisis)"
MACRO_PROFILES = ("defensive_value", "quality_growth", "small_asymmetry", "neutral")
_DEFAULT_PALETTE = (
    "#2563eb",
    "#059669",
    "#d97706",
    "#7c3aed",
    "#0891b2",
    "#db2777",
    "#65a30d",
    "#ea580c",
)


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    cli_key: str
    config_file: str
    config_path: Path
    display_name: str
    short: str
    aliases: Tuple[str, ...]
    color: str
    benchmark: str
    macro_profile: str
    order: int
    active: bool
    fast_version: str
    deep_version: str
    has_deep_profile: bool
    description: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "cli_key": self.cli_key,
            "key": self.cli_key,
            "config_file": self.config_file,
            "file": self.config_file,
            "default_label": self.display_name,
            "label": self.display_name,
            "display_name": self.display_name,
            "short": self.short,
            "color": self.color,
            "benchmark": self.benchmark,
            "macro_profile": self.macro_profile,
            "order": self.order,
            "active": self.active,
            "version": self.fast_version,
            "fast_version": self.fast_version,
            "deep_version": self.deep_version,
            "has_deep_profile": self.has_deep_profile,
            "description": self.description,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_token(raw: str) -> str:
    return raw.strip().lower().replace("_", "-")


def _default_display_name(strategy_id: str) -> str:
    return strategy_id.replace("_", " ").title()


def _default_cli_key(path: Path) -> str:
    return path.stem.lower().replace("_", "-")


def _default_short(cli_key: str) -> str:
    return cli_key.lower().replace("-", "_")


def migrate_checkout_strategies():
    """Relocate untracked Lab publications from old local checkouts, never tracked defaults."""
    import subprocess
    from src.paths import is_repo_checkout, repo_root, exclusive_access

    if not is_repo_checkout() or config_dir() != repo_root() / "config" or not (repo_root() / ".git").exists():
        return
    root = db_path().parent
    if root.resolve() != (repo_root() / "data").resolve():
        return
    try:
        extra = subprocess.check_output(
            ["git", "ls-files", "--others", "--", "config/strategies", "config/deep_strategies"],
            cwd=repo_root(), text=True, stderr=subprocess.DEVNULL,
        ).splitlines()
    except (OSError, subprocess.SubprocessError):
        return
    moves = []
    for rel in extra:
        src = repo_root() / rel
        if src.suffix != ".json" or src.is_symlink() or src.parent not in (STRATEGIES_DIR, DEEP_STRATEGIES_DIR):
            continue
        dest = (user_strategies_dir() if src.parent == STRATEGIES_DIR else user_deep_strategies_dir()) / src.name
        moves.append((src, dest))
    if not moves:
        return
    with exclusive_access(root / ".restore.lock"):
        clear_cache()
        all_strategies(include_inactive=True)
        moved = []
        try:
            for src, dest in moves:
                if dest.exists():
                    raise ValueError(f"Duplicate strategy file: {dest.name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dest)
                moved.append((src, dest))
            clear_cache()
            all_strategies(include_inactive=True)
        except BaseException:
            for src, dest in reversed(moved):
                dest.rename(src)
            clear_cache()
            raise


def strategy_dirs() -> Tuple[Path, ...]:
    """Bundled strategy dir plus writable user dir when running from a packaged install."""
    user_dir = user_strategies_dir()
    if user_dir != config_dir() / "strategies" and user_dir != STRATEGIES_DIR:
        return (STRATEGIES_DIR, user_dir)
    return (STRATEGIES_DIR,)


def deep_strategy_dirs() -> Tuple[Path, ...]:
    """Bundled DEEP profile dir plus writable user dir when running from a packaged install."""
    user_dir = user_deep_strategies_dir()
    if user_dir != config_dir() / "deep_strategies" and user_dir != DEEP_STRATEGIES_DIR:
        return (DEEP_STRATEGIES_DIR, user_dir)
    return (DEEP_STRATEGIES_DIR,)


def _scan_deep_profiles(deep_dirs: Tuple[Path, ...]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for deep_dir in deep_dirs:
        if not deep_dir.is_dir():
            continue
        for p in sorted(deep_dir.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            sid = str(raw.get("strategy_id") or "").strip().upper()
            if sid:
                if sid in out:
                    raise ValueError(f"Duplicate DEEP profile: {sid} ({p.name})")
                out[sid] = str(raw.get("version") or "")
    return out


@lru_cache(maxsize=4)
def _load_specs(s_dirs: Tuple[Path, ...], d_dirs: Tuple[Path, ...]) -> Tuple[StrategySpec, ...]:
    deep_versions = _scan_deep_profiles(d_dirs)
    by_id: Dict[str, StrategySpec] = {}
    owners = {}
    idx = 0
    for strategies_dir in s_dirs:
        if not strategies_dir.is_dir():
            continue
        for p in sorted(strategies_dir.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            sid = str(raw.get("strategy_id") or "").strip().upper()
            if not sid or sid in (EXTERNAL_STRATEGY_ID, "UNASSIGNED"):
                continue
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            cli_key = str(meta.get("cli_key") or _default_cli_key(p)).strip().lower()
            display_name = str(meta.get("display_name") or _default_display_name(sid)).strip()
            short = str(meta.get("short") or _default_short(cli_key)).strip().lower()
            raw_aliases = meta.get("aliases") if isinstance(meta.get("aliases"), list) else []
            aliases = tuple(
                dict.fromkeys(
                    t
                    for t in (
                        cli_key,
                        p.stem.lower(),
                        sid.lower(),
                        sid.lower().replace("_", "-"),
                        short,
                        *(str(a).strip().lower() for a in raw_aliases if str(a).strip()),
                    )
                    if t
                )
            )
            color = str(meta.get("color") or _DEFAULT_PALETTE[idx % len(_DEFAULT_PALETTE)]).strip()
            benchmark = str(meta.get("benchmark") or "SPY").strip().upper()
            macro_profile = str(meta.get("macro_profile") or "neutral").strip().lower()
            if macro_profile not in MACRO_PROFILES:
                macro_profile = "neutral"
            order_raw = meta.get("order")
            order = int(order_raw) if isinstance(order_raw, int) and not isinstance(order_raw, bool) else 100
            active = bool(meta.get("active", True))
            deep_ver = deep_versions.get(sid, "")
            for alias in aliases:
                token = _norm_token(alias)
                if token in owners and owners[token] != p:
                    raise ValueError(f"Duplicate strategy identifier {alias}: {owners[token].name}, {p.name}")
                owners[token] = p
            by_id[sid] = StrategySpec(
                strategy_id=sid,
                cli_key=cli_key,
                config_file=p.name,
                config_path=p.resolve(),
                display_name=display_name,
                short=short,
                aliases=aliases,
                color=color,
                benchmark=benchmark,
                macro_profile=macro_profile,
                order=order,
                active=active,
                fast_version=str(raw.get("strategy_version") or ""),
                deep_version=deep_ver,
                has_deep_profile=sid in deep_versions,
                description=str(raw.get("description") or "").strip(),
            )
            idx += 1
    specs = sorted(by_id.values(), key=lambda s: (s.order, s.strategy_id))
    return tuple(specs)


_CACHE_CLEAR_HOOKS: List[Any] = []


def register_cache_clear(fn: Any) -> None:
    """Register a zero-arg cache clearer called by `clear_cache()` (avoids reverse module imports)."""
    if fn not in _CACHE_CLEAR_HOOKS:
        _CACHE_CLEAR_HOOKS.append(fn)


def clear_cache() -> None:
    """Clear dynamic strategy discovery caches (used after adding/editing a strategy JSON)."""
    _load_specs.cache_clear()
    _db_registry_labels.cache_clear()
    for fn in list(_CACHE_CLEAR_HOOKS):
        try:
            fn()
        except Exception:
            pass


def all_strategies(include_inactive: bool = False) -> Tuple[StrategySpec, ...]:
    specs = _load_specs(strategy_dirs(), deep_strategy_dirs())
    if include_inactive:
        return specs
    return tuple(s for s in specs if s.active)


def valid_strategy_ids(include_inactive: bool = False) -> Tuple[str, ...]:
    return tuple(s.strategy_id for s in all_strategies(include_inactive=include_inactive))


def default_strategy_id() -> str:
    ids = valid_strategy_ids()
    return ids[0] if ids else "VALUE_INVESTING"


def default_cli_key() -> str:
    specs = all_strategies()
    return specs[0].cli_key if specs else "value-investing"


def get_strategy(key_or_id: Optional[str], include_inactive: bool = True) -> Optional[StrategySpec]:
    if not key_or_id or not str(key_or_id).strip():
        return None
    raw = str(key_or_id).strip()
    up = raw.upper().replace("-", "_")
    low = raw.lower()
    norm = _norm_token(raw)
    stem = Path(raw).stem.lower() if raw.lower().endswith(".json") else ""

    for s in all_strategies(include_inactive=include_inactive):
        if s.strategy_id == up or s.cli_key == low or _norm_token(s.cli_key) == norm:
            return s
        if s.config_file.lower() == low or (stem and Path(s.config_file).stem.lower() == stem):
            return s
        if any(a == low or _norm_token(a) == norm for a in s.aliases):
            return s
    return None


def resolve_strategy_id(raw: Optional[str], allow_external: bool = True) -> str:
    """Normalize any strategy ID, CLI key, file stem or alias into its canonical uppercase ID."""
    if not raw or not str(raw).strip():
        return EXTERNAL_STRATEGY_ID if allow_external else ""
    low = str(raw).strip().lower()
    if low in ("external", "externa", "unassigned", "sin_tesis", "sin_analisis"):
        return EXTERNAL_STRATEGY_ID if allow_external else ""
    spec = get_strategy(raw, include_inactive=True)
    if spec is not None:
        return spec.strategy_id
    return str(raw).strip().upper().replace("-", "_")


def strategy_cli_key(key_or_id: Optional[str]) -> str:
    raw = str(key_or_id or "").strip()
    if not raw:
        return default_cli_key()
    spec = get_strategy(raw, include_inactive=True)
    if spec is not None:
        return spec.cli_key
    return raw.lower().replace("_", "-")


def has_deep_profile(strategy_id: Optional[str]) -> bool:
    spec = get_strategy(strategy_id, include_inactive=True)
    return bool(spec and spec.has_deep_profile)


def macro_profile_of(strategy_id: Optional[str]) -> str:
    spec = get_strategy(strategy_id, include_inactive=True)
    return spec.macro_profile if spec is not None else "neutral"


@lru_cache(maxsize=8)
def _db_registry_labels(db_file: str) -> Dict[str, str]:
    p = Path(db_file)
    if not p.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute("SELECT strategy_id, display_name FROM strategy_registry").fetchall()
            return {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def strategy_label(strategy_id: Optional[str], conn: Optional[sqlite3.Connection] = None) -> str:
    """User-facing display name of a strategy (config JSON -> SQLite registry -> title fallback)."""
    raw = (strategy_id or "").strip().upper().replace("-", "_")
    if not raw or raw in ("UNASSIGNED", EXTERNAL_STRATEGY_ID):
        from src import i18n
        return i18n.choose(EXTERNAL_LABEL, "External (no analysis)")
    spec = get_strategy(raw, include_inactive=True)
    if spec is not None:
        return spec.display_name
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT display_name FROM strategy_registry WHERE strategy_id = ?",
                (raw,),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
        except sqlite3.Error:
            pass
    else:
        db_lbl = _db_registry_labels(str(db_path())).get(raw)
        if db_lbl:
            return db_lbl
    return _default_display_name(raw)


def strategy_choices(
    include_external: bool = False,
    include_inactive: bool = False,
    conn: Optional[sqlite3.Connection] = None,
) -> List[Tuple[str, str]]:
    """Ordered `(strategy_id, display_name)` pairs for dropdowns and filters."""
    out: List[Tuple[str, str]] = []
    seen: set[str] = set()
    for s in all_strategies(include_inactive=include_inactive):
        out.append((s.strategy_id, s.display_name))
        seen.add(s.strategy_id)
    if include_inactive and conn is not None:
        try:
            rows = conn.execute(
                "SELECT strategy_id, display_name FROM strategy_registry ORDER BY sort_order, strategy_id"
            ).fetchall()
            for r in rows:
                sid = str(r[0] or "")
                if sid and sid not in seen:
                    out.append((sid, str(r[1] or _default_display_name(sid))))
                    seen.add(sid)
        except sqlite3.Error:
            pass
    if include_external:
        out.append((EXTERNAL_STRATEGY_ID, strategy_label(EXTERNAL_STRATEGY_ID)))
    return out


def known_strategy_ids(conn: Optional[sqlite3.Connection] = None) -> List[str]:
    """Active config strategies plus any non-external strategy_id already recorded in SQLite."""
    out = list(valid_strategy_ids(include_inactive=True))
    seen = set(out)
    if conn is not None:
        for sql in (
            "SELECT strategy_id FROM strategy_registry",
            "SELECT DISTINCT strategy_id FROM fast_run",
            "SELECT DISTINCT strategy_id FROM analysis",
            "SELECT DISTINCT strategy_id FROM watchlist_item",
            "SELECT DISTINCT strategy_id FROM portfolio_position",
        ):
            try:
                rows = conn.execute(sql).fetchall()
            except sqlite3.Error:
                continue
            for r in rows:
                sid = str(r[0] or "").strip().upper()
                if sid and sid not in (EXTERNAL_STRATEGY_ID, "UNASSIGNED") and sid not in seen:
                    out.append(sid)
                    seen.add(sid)
    return out


def sync_strategy_registry(conn: sqlite3.Connection, commit: bool = True) -> int:
    """Sync all strategies in `config/strategies/*.json` into SQLite `strategy_registry`.

    Strategies removed from `config/strategies/` are kept with `active = 0` so historical
    records still display their human-readable name and color.
    """
    specs = all_strategies(include_inactive=True)
    now = _now_iso()
    present_ids: set[str] = set()
    for s in specs:
        present_ids.add(s.strategy_id)
        conn.execute(
            "INSERT INTO strategy_registry ("
            "  strategy_id, cli_key, display_name, config_file, fast_version, deep_version, "
            "  has_deep_profile, active, benchmark, color, macro_profile, sort_order, synced_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(strategy_id) DO UPDATE SET "
            "  cli_key=excluded.cli_key, display_name=excluded.display_name, "
            "  config_file=excluded.config_file, fast_version=excluded.fast_version, "
            "  deep_version=excluded.deep_version, has_deep_profile=excluded.has_deep_profile, "
            "  active=excluded.active, benchmark=excluded.benchmark, color=excluded.color, "
            "  macro_profile=excluded.macro_profile, sort_order=excluded.sort_order, "
            "  synced_at=excluded.synced_at",
            (
                s.strategy_id,
                s.cli_key,
                s.display_name,
                s.config_file,
                s.fast_version,
                s.deep_version,
                1 if s.has_deep_profile else 0,
                1 if s.active else 0,
                s.benchmark,
                s.color,
                s.macro_profile,
                s.order,
                now,
            ),
        )
    if present_ids:
        placeholders = ",".join("?" for _ in present_ids)
        conn.execute(
            f"UPDATE strategy_registry SET active = 0, synced_at = ? "
            f"WHERE active = 1 AND strategy_id NOT IN ({placeholders})",
            (now, *sorted(present_ids)),
        )
    if commit:
        conn.commit()
    _db_registry_labels.cache_clear()
    return len(specs)
