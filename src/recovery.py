"""Portable backups. Only data owned by the application crosses the archive boundary."""
from contextlib import closing, contextmanager
from datetime import datetime
import io
import json
from pathlib import Path, PureWindowsPath
from functools import lru_cache
import re
import sqlite3
import stat
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

from src import db, strategy_registry as registry, user_settings
from src.financials.config import catalog, load_config
from src.paths import exclusive_access
from src.screening.facts_cache import code_signature

FORMAT = 1
MAX_BYTES = 512 * 1024**2
MAX_JSON = 64 * 1024**2
DB = "federales.db"
GROUPS = ("custom_strategies", "custom_deep_strategies", "lab", "studies")
FILES = re.compile(r"(?:(?:custom_(?:deep_)?strategies|lab)/[a-zA-Z0-9_-]+|studies/[a-zA-Z0-9_-]+/(?:results|backtest))\.json")


def _safe(root, name):
    if not FILES.fullmatch(name) or any(
        re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)", part.split(".")[0])
        for part in name.split("/")
    ):
        raise ValueError(f"Invalid path: {name}")
    path = root / name
    if path.resolve() != root.resolve() / name or any(
        p.is_symlink() or p.is_junction() for p in (path, path.parent, path.parent.parent) if p != root
    ):
        raise ValueError(f"Linked path: {name}")
    return path


def resources(root):
    for group in GROUPS:
        folder = root / group
        if folder.is_symlink() or folder.is_junction():
            raise ValueError(f"Linked folder: {group}")
        for path in sorted(folder.glob("*/*.json" if group == "studies" else "*.json")):
            name = path.relative_to(root).as_posix()
            if group == "studies" and path.name not in ("results.json", "backtest.json"):
                continue
            yield name, _safe(root, name)


def inventory(root):
    files = {name: p.stat().st_size for name, p in resources(root)}
    if (root / DB).is_file():
        with closing(sqlite3.connect((root / DB).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            files[DB] = conn.execute("PRAGMA page_size").fetchone()[0] * conn.execute("PRAGMA page_count").fetchone()[0]
            accepted = conn.execute("SELECT COUNT(*) FROM data_quality_proposal WHERE status='accepted'").fetchone()[0]
    else:
        accepted = 0
    return {"files": files, "accepted": accepted,
            "missing": [g for g in GROUPS if not any(n.startswith(g + "/") for n in files)]}


def old_copies():
    root = db.db_path().parent
    return {p.name: {"size": p.stat().st_size, "date": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
            for p in sorted(root.glob("federales.*"), reverse=True)
            if re.fullmatch(r"federales\.(?:pre_restore_[\d-]+\.(?:bak|zip)|pre_migration_v\d+\.bak|(?:db\.)?antes_de_[\w-]+\.bak)", p.name)
            and p.is_file() and not p.is_symlink()}


def delete_copy(name):
    if name not in old_copies():
        raise ValueError("Invalid backup")
    db.db_path().with_name(name).unlink()


def _backup(source, target):
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def _archive(snapshot, root, stream):
    with closing(sqlite3.connect(snapshot)) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("DELETE FROM background_task")
        conn.commit()
        conn.execute("VACUUM")
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as z:
        z.writestr("format.json", json.dumps({"format": FORMAT, "schema": schema}))
        z.write(snapshot, DB)
        for name, path in resources(root):
            z.write(path, name)
        _check_members(z)


def portable():
    root = db.db_path().parent
    stream = io.BytesIO()
    with exclusive_access(root / ".restore.lock"), TemporaryDirectory() as folder:
        snapshot = Path(folder) / DB
        with closing(db.connect()) as conn, closing(sqlite3.connect(snapshot)) as dest:
            conn.backup(dest)
        _archive(snapshot, root, stream)
    return stream.getvalue()


def _check_members(z):
    seen = set()
    total = 0
    for entry in z.infolist():
        name = entry.filename
        total += entry.file_size
        if (len(seen) >= 5000 or total > MAX_BYTES or entry.file_size > (MAX_BYTES if name == DB else MAX_JSON)
                or (z.mode == "r" and name != entry.orig_filename) or name.casefold() in seen or entry.flag_bits & 1
                or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or entry.external_attr & 0x400 or PureWindowsPath(name).drive
                or (name not in (DB, "format.json") and not FILES.fullmatch(name))):
            raise ValueError(f"Invalid ZIP entry: {name}")
        seen.add(name.casefold())
    if not {DB, "format.json"} <= seen:
        raise ValueError("Incomplete ZIP")


def _validate_resources(root, conn):
    from src import lab
    strategies, profiles = {}, {}
    for name, path in resources(root):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(name)
        group = name.split("/")[0]
        if group == "lab":
            slug = data.get("slug", "")
            if not lab._SLUG_RE.fullmatch(slug) or path.stem not in (slug, slug + "_eval", slug + "_backtest"):
                raise ValueError(name)
            if path.stem == slug:
                if not all(isinstance(data.get(key), dict) for key in ("strategy", "deep_profile")):
                    raise ValueError(name)
            elif not (root / "lab" / (slug + ".json")).is_file() or (
                "funnel" if path.stem.endswith("_eval") else "escalones"
            ) not in data:
                raise ValueError(name)
        if group == "studies" and not data:
            raise ValueError(name)
        if group.startswith("custom_"):
            sid = data.get("strategy_id")
            if not isinstance(sid, str) or not re.fullmatch(r"[A-Z0-9_-]+", sid) or sid in ("UNASSIGNED", "EXTERNAL"):
                raise ValueError(name)
            (strategies if group == "custom_strategies" else profiles)[path.name] = data
    if not profiles.keys() <= strategies.keys():
        raise ValueError("Unpaired custom strategy")
    for filename, strategy in strategies.items():
        if filename not in profiles:
            from src import strategy as fast
            fast._check(strategy, filename)
            continue
        result = lab.validate_draft({"strategy": strategy, "deep_profile": profiles[filename]})
        if not result["valid"]:
            raise ValueError(f"{filename}: {result['errors']}")
    specs = registry._load_specs((registry.STRATEGIES_DIR, root / GROUPS[0]),
                                 (registry.DEEP_STRATEGIES_DIR, root / GROUPS[1]))
    by_id = {s.strategy_id: s for s in specs}
    archived = set()
    for sid, key, filename, active, needs_profile in conn.execute("SELECT strategy_id, cli_key, config_file, active, has_deep_profile FROM strategy_registry"):
        if sid in by_id:
            spec = by_id[sid]
            if (spec.config_file, spec.cli_key) != (filename, key) or (needs_profile and not spec.has_deep_profile):
                raise ValueError(f"Strategy mismatch: {sid}")
        elif active:
            raise ValueError(f"Missing active strategy: {sid}")
        else:
            archived.add(sid)
    for (sid,) in conn.execute("SELECT strategy_id FROM portfolio_position UNION SELECT strategy_id FROM watchlist_item"):
        if sid not in by_id and sid not in archived and sid != registry.EXTERNAL_STRATEGY_ID:
            raise ValueError(f"Unknown strategy: {sid}")


def _structure(conn):
    """Compare actual columns and executable objects, allowing historical SQL formatting."""
    tables = {}
    objects = {}
    for kind, name, sql in conn.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND type!='index'"
    ):
        if kind == "table":
            tables[name] = tuple(r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?)", (name,)))
        else:
            objects[name] = " ".join(sql.split())
    return tables, objects


@lru_cache(maxsize=1)
def _expected_structure():
    with closing(sqlite3.connect(":memory:")) as reference:
        for script in db.MIGRATIONS:
            reference.executescript(script)
        return _structure(reference)


def _validate_database(path, schema):
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        if schema is not None and schema != conn.execute("PRAGMA user_version").fetchone()[0]:
            raise ValueError("Schema mismatch")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity_check")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"company", "analysis", "portfolio_position", "watchlist_item"} <= tables:
            raise ValueError("Invalid Honey Money database")
        db.migrate(conn)
        if _structure(conn) != _expected_structure():
            raise ValueError("Incomplete or unexpected SQLite schema")
        if conn.execute("PRAGMA foreign_key_check").fetchone() or conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity / foreign keys")
        catalog(conn)
        if schema is not None:
            _validate_resources(path.parent, conn)
            conn.execute("DELETE FROM background_task")
        else:
            conn.execute("DELETE FROM background_task WHERE status='running'")
        conn.commit()


@contextmanager
def _stage(raw, parent=None):
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Invalid size")
    with TemporaryDirectory(dir=parent, prefix="hm_restore_") as folder:
        stage = Path(folder)
        schema = None
        if raw.startswith(b"SQLite format 3\x00"):
            (stage / DB).write_bytes(raw)
        else:
            with ZipFile(io.BytesIO(raw)) as z:
                _check_members(z)
                meta = json.loads(z.read("format.json"))
                schema = meta["schema"]
                if meta["format"] != FORMAT or not isinstance(schema, int):
                    raise ValueError("Unsupported backup")
                for name in z.namelist():
                    if name != "format.json":
                        target = stage / DB if name == DB else _safe(stage, name)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(z.read(name))
        _validate_database(stage / DB, schema)
        yield stage, schema is not None


def preview(raw):
    with _stage(raw) as (stage, package):
        return dict(inventory(stage), portable=package)


def _install_database(snapshot):
    _backup(snapshot, db.db_path())


def _reset():
    db.reset_migration_cache()
    user_settings.clear_caches()
    registry.clear_cache()
    load_config.cache_clear()
    code_signature.cache_clear()


def restore(raw, busy):
    """Stage on the same volume. Keep a recoverable snapshot and undo every replacement on error."""
    target = db.db_path()
    root = target.parent
    root.mkdir(exist_ok=True, parents=True)
    with exclusive_access(root / ".restore.lock"), _stage(raw, root) as (stage, package):
        if busy():
            raise ValueError("Active task")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        safety = root / f"federales.pre_restore_{stamp}.bak"
        with closing(db.connect()) as live, closing(sqlite3.connect(safety)) as dest:
            if live.execute("SELECT 1 FROM background_task WHERE status='running'").fetchone():
                raise ValueError("Active task")
            live.backup(dest)
        undo = stage / "undo"
        undo.mkdir()
        changed = []
        installed = False
        try:
            if package:
                _backup(safety, undo / DB)
                _archive(undo / DB, root, safety.with_suffix(".zip"))
                incoming = dict(resources(stage))
                for name in sorted(set(incoming) | dict(resources(root)).keys()):
                    dest = _safe(root, name)
                    old = undo / name
                    if dest.exists():
                        old.parent.mkdir(parents=True, exist_ok=True)
                        dest.replace(old)
                    changed.append((dest, old))
                    if name in incoming:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        incoming[name].replace(dest)
            _install_database(stage / DB)
            installed = True
            _reset()
            with closing(db.connect()) as live:
                registry.sync_strategy_registry(live)
        except BaseException:
            for dest, old in reversed(changed):
                if old.exists():
                    old.replace(dest)
                else:
                    dest.unlink(missing_ok=True)
            if installed:
                _backup(safety, target)
            _reset()
            raise
        return safety.name
