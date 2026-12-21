"""Behavioral tests for `honey_money demo` and `src/demo.py`."""
import hashlib
import os
from pathlib import Path
import time

from fastapi.testclient import TestClient

from src.db import connect
from src.demo import seed_demo_data
from src.screening.config.settings import settings
from src.ui.app import create_app


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_simultaneous_first_open_migrates_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from src.db import MIGRATIONS

    ready = Barrier(4)

    def open_new(_):
        ready.wait(timeout=10)
        conn = connect(tmp_path / "new.db")
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=4) as threads:
        assert list(threads.map(open_new, range(4))) == [len(MIGRATIONS)] * 4


def test_demo_will_not_replace_an_existing_database(tmp_path):
    import pytest
    path = tmp_path / "federales.db"
    with connect(path) as conn:
        conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000320193', 'REAL', 'Previous')")
    conn.close()
    with pytest.raises(FileExistsError):
        seed_demo_data(tmp_path)
    with connect(path) as conn:
        assert conn.execute("SELECT ticker FROM company").fetchone()[0] == "REAL"
    conn.close()


def test_demo_seed_integrity_speed_and_all_routes(tmp_path: Path, monkeypatch):
    # Ensure no API keys or network are needed
    for env_key in ("SEC_USER_AGENT", "FINNHUB_API_KEY", "TWELVE_DATA_API_KEY", "MASSIVE_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)

    demo_dir = tmp_path / "demo_run"
    t0 = time.monotonic()
    # The demo is dated like `honey_money demo` (today): News and Calendar filter by the real date, so a fixed
    # cutoff made this test fail once its news were older than the display window
    info = seed_demo_data(demo_dir)
    elapsed = time.monotonic() - t0

    assert elapsed < 15.0, f"Demo seeding took too long: {elapsed:.2f}s"
    assert info["tickers"] == ["ALDR", "VLTR", "KSTR", "BORL"]

    db_file = Path(info["db_path"])
    assert db_file.is_file()

    # SQLite integrity and foreign-key checks
    with connect(db_file) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM macro_snapshot").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM fast_run").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM analysis WHERE stage='done'").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM technical_plan").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM portfolio_position WHERE status='open'").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM portfolio_position WHERE status='closed'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM watchlist_item WHERE status='active'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM calendar_event").fetchone()[0] >= 5
        assert conn.execute("SELECT COUNT(*) FROM company_news").fetchone()[0] >= 5
        assert conn.execute("SELECT COUNT(*) FROM journal_note").fetchone()[0] >= 3
        assert conn.execute("SELECT COUNT(*) FROM journal_trade_snapshot").fetchone()[0] >= 4

    monkeypatch.setattr(settings, "DATA_DIR", demo_dir)
    monkeypatch.setattr(settings, "CACHE_DIR", demo_dir / "cache")
    monkeypatch.setattr(settings, "SEC_DIR", demo_dir / "sec_edgar")

    client = TestClient(create_app(auto_update=False, demo_mode=True))

    routes = [
        ("/", ["MODO DEMO", "ALDR", "VLTR", "KSTR", "No es asesoramiento financiero"]),
        ("/macro", ["MODO DEMO", "Entorno de mercado en calma relativa", "Bono EE. UU. 10A"]),
        ("/fast", ["MODO DEMO", "ALDR"]),
        ("/deep", ["MODO DEMO", "ALDR", "VLTR", "KSTR", "BORL"]),
        ("/technical", ["MODO DEMO", "ALDR"]),
        ("/watchlist", ["MODO DEMO", "BORL"]),
        ("/portfolio", ["MODO DEMO", "ALDR", "VLTR", "KSTR"]),
        ("/portfolio?tab=rentabilidad", ["MODO DEMO", "chart-opportunity"]),
        ("/portfolio?tab=dinero", ["MODO DEMO", "BORL"]),
        ("/allocate?amount=2000", ["MODO DEMO", "BORL"]),
        ("/news", ["MODO DEMO", "Alder Precision"]),
        ("/news?tab=calendario", ["MODO DEMO", "federales-calendar"]),
        ("/news?tab=diario", ["MODO DEMO", "BORL"]),
        ("/journal", ["MODO DEMO", "BORL"]),
        ("/track-record?tab=forward", ["MODO DEMO", "ALDR"]),
        ("/settings", ["MODO DEMO"]),
        ("/company/ALDR", ["MODO DEMO", "Alder Precision Tools"]),
        ("/company/ALDR?tab=deep", ["MODO DEMO", "Alder Precision Tools"]),
        ("/company/ALDR?tab=seguimiento", ["MODO DEMO", "Margen bruto"]),
        ("/company/ALDR?tab=tecnico", ["MODO DEMO", "ALDR"]),
        ("/company/ALDR?tab=novedades", ["MODO DEMO", "Alder Precision"]),
        ("/company/ALDR?tab=resumen", ["MODO DEMO", "Línea temporal completa"]),
        ("/company/KSTR?tab=seguimiento", ["MODO DEMO", "inventarios"]),
    ]

    for url, expected_snippets in routes:
        resp = client.get(url)
        assert resp.status_code == 200, f"GET {url} failed with {resp.status_code}"
        body = resp.text
        for snippet in expected_snippets:
            assert snippet in body, f"Expected {snippet!r} in {url}"

    # Calendar API returns demo events
    cal_resp = client.get("/api/calendar/events")
    assert cal_resp.status_code == 200
    assert len(cal_resp.json()) >= 5

    # Network jobs are cleanly blocked in demo mode
    job_resp = client.post("/jobs/run", data={"action": "update_full"})
    assert job_resp.status_code == 200
    assert "Modo demo" in job_resp.text


def test_demo_leaves_existing_real_db_untouched(tmp_path: Path, monkeypatch):
    # Prepare a fake "real" database in settings.DATA_DIR
    real_dir = tmp_path / "real_data"
    real_dir.mkdir()
    real_db = real_dir / "federales.db"
    with connect(real_db) as conn:
        conn.execute("INSERT INTO company (cik, ticker, name) VALUES ('0000320193', 'REAL', 'Real Preexisting Corp')")
        conn.commit()
    before_hash = _sha256(real_db)
    before_mtime = real_db.stat().st_mtime_ns

    monkeypatch.setattr(settings, "DATA_DIR", real_dir)
    monkeypatch.setattr(settings, "CACHE_DIR", real_dir / "cache")
    monkeypatch.setattr(settings, "SEC_DIR", real_dir / "sec_edgar")

    # Run `honey_money demo` with a stubbed uvicorn.Server so we test the real CLI wiring without blocking
    import uvicorn

    captured: dict = {}

    class _FakeServer:
        def __init__(self, config):
            captured["demo_db"] = settings.DATA_DIR / "federales.db"
            captured["app"] = config.app
            captured["demo_env"] = os.environ.get("HONEY_MONEY_DEMO")
            self.should_exit = False

        def run(self):
            client = TestClient(captured["app"])
            resp = client.get("/")
            captured["status"] = resp.status_code
            captured["has_banner"] = "MODO DEMO" in resp.text
            captured["has_aldr"] = "ALDR" in resp.text
            captured["has_real"] = "REAL" in resp.text

    monkeypatch.setattr(uvicorn, "Server", _FakeServer)

    from src.cli import main

    rc = main(["demo", "--no-open", "--no-auto-shutdown", "--port", "8765"])
    assert rc == 0
    assert captured["status"] == 200
    assert captured["has_banner"] is True
    assert captured["has_aldr"] is True
    assert captured["has_real"] is False
    assert captured["demo_env"] == "1"
    # Temporary demo directory cleaned up on exit
    assert not captured["demo_db"].exists()
    # Original settings restored and real DB completely untouched
    assert settings.DATA_DIR == real_dir
    assert _sha256(real_db) == before_hash
    assert real_db.stat().st_mtime_ns == before_mtime
