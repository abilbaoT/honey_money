import os
import tempfile
from pathlib import Path

import pytest

# Per-company caches go to a temporary folder, never into data/.
os.environ.setdefault("FEDERALES_CACHE_DIR", tempfile.mkdtemp(prefix="federales_cache_"))
# Starlette's TestClient addresses the app as http://testserver.
os.environ.setdefault("HONEY_MONEY_ALLOWED_HOSTS", "testserver")

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
LOCAL_SNAPSHOTS = [
    DATA_DIR / "sec_edgar" / "companyfacts.zip",
    DATA_DIR / "market_data" / "preliminary_market_data_snapshot_2026-10-08.parquet",
]


def pytest_addoption(parser):
    parser.addoption("--slow", action="store_true", default=False,
                     help="Also run the exhaustive slow tests (phase-closing audit).")


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "local_data: needs the local SEC / market snapshots in data/ (skipped when absent)"
    )
    config.addinivalue_line(
        "markers", "slow: exhaustive test of minutes; only runs with --slow (phase-closing audit)"
    )


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--slow"):
        skip_slow = pytest.mark.skip(reason="slow test: run with --slow")
        for item in items:
            if "slow" in item.keywords:
                item.add_marker(skip_slow)
    if all(p.exists() for p in LOCAL_SNAPSHOTS):
        return
    skip = pytest.mark.skip(reason="local data snapshots not present in data/")
    for item in items:
        if "local_data" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _never_the_real_database(monkeypatch, tmp_path_factory):
    """No test may open data/federales.db through the app's paths: a test that runs the real
    pipeline (FAST import, state sync) gets an empty database of its own instead."""
    from src import db, strategy_registry
    from src.ui import jobs

    real = (DATA_DIR / "federales.db").resolve()
    original = db.db_path
    stand_in = tmp_path_factory.mktemp("no_real_db") / "federales.db"

    def guarded():
        path = original()
        return stand_in if path.resolve() == real else path

    for module in (db, jobs, strategy_registry):
        monkeypatch.setattr(module, "db_path", guarded)
    yield


@pytest.fixture(autouse=True)
def _no_user_settings(monkeypatch, tmp_path_factory):
    """Tests read the defaults of config/, never the choices saved in Ajustes on this machine."""
    from src import user_settings
    missing = tmp_path_factory.mktemp("no_user_settings") / "federales.db"
    monkeypatch.setattr(user_settings, "db_path", lambda: missing)
    user_settings.clear_caches()
    yield
    user_settings.clear_caches()
