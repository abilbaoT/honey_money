"""The local app only accepts changes from its own pages and only answers requests addressed to this computer."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.db import connect
from src.screening.config.settings import settings
from src.ui import security
from src.ui.app import create_app


def _client(tmp_path: Path, monkeypatch, **kw) -> TestClient:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    return TestClient(create_app(**kw), base_url="http://127.0.0.1:8000")


def _language(tmp_path: Path) -> str:
    conn = connect(tmp_path / "federales.db")
    try:
        row = conn.execute("SELECT value FROM user_setting WHERE key = 'ui_language'").fetchone()
        return json.loads(row["value"]) if row else ""
    finally:
        conn.close()


def test_change_from_another_web_page_is_rejected_and_nothing_is_written(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.post("/settings/language", data={"lang": "en"}, headers={"Origin": "https://evil.example"},
               follow_redirects=False)
    assert r.status_code == 403
    assert _language(tmp_path) == ""
    # A form sent by a sandboxed or file:// page carries Origin "null".
    assert c.post("/settings/language", data={"lang": "en"}, headers={"Origin": "null"}).status_code == 403
    # Browsers that omit Origin still say where the request comes from.
    assert c.post("/settings/language", data={"lang": "en"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/settings/language", data={"lang": "en"},
                  headers={"Referer": "http://localhost:3000/attack"}).status_code == 403
    assert _language(tmp_path) == ""


def test_change_from_the_app_itself_is_accepted(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.post("/settings/language", data={"lang": "en", "next_url": "/settings"},
               headers={"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings"
    assert _language(tmp_path) == "en"
    # Command-line clients send no browser headers.
    assert c.post("/settings/language", data={"lang": "es"}, follow_redirects=False).status_code == 303
    assert _language(tmp_path) in ("", "es")  # the default language is not stored


def test_reads_require_a_local_host_name(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    # DNS rebinding: a foreign domain pointing to 127.0.0.1 cannot read the backup.
    assert c.get("/settings/backup", headers={"Host": "rebind.evil.example:8000"}).status_code == 403
    for host in ("127.0.0.1:8000", "localhost:8000", "[::1]:8000", "app.localhost", "192.168.1.20:8000"):
        assert c.get("/jobs/badge", headers={"Host": host}).status_code == 200, host
    allowed = _client(tmp_path, monkeypatch, trusted_hosts=["honey.lan"])
    assert allowed.get("/jobs/badge", headers={"Host": "honey.lan:8000"}).status_code == 200


def test_pages_cannot_be_framed(tmp_path, monkeypatch):
    r = _client(tmp_path, monkeypatch).get("/settings")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_host_and_origin_rules():
    assert security.host_allowed("LOCALHOST:8000", set())
    assert not security.host_allowed("", set())
    assert not security.host_allowed("example.com", set())
    assert security.same_origin("GET", "x", "https://evil.example", "cross-site", None)
    assert security.same_origin("POST", "127.0.0.1:8000", "https://127.0.0.1:8000", None, None)
    assert not security.same_origin("POST", "127.0.0.1:8000", "http://127.0.0.1:8001", None, None)


def test_language_button_wins_over_the_launch_language(tmp_path, monkeypatch):
    """`honey_money ui --lang en` sets the session language; the ES/EN button must still switch it."""
    monkeypatch.setenv("HONEY_MONEY_LANG", "en")
    c = _client(tmp_path, monkeypatch)
    assert "Settings" in c.get("/settings").text
    c.post("/settings/language", data={"lang": "es", "next_url": "/settings"}, follow_redirects=False)
    assert "Ajustes" in c.get("/settings").text


def test_a_ticker_cannot_smuggle_a_command_line_option(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    for bad in ("-H", "--OFFLINE", ".X"):
        r = c.post("/jobs/run", data={"action": "technical", "ticker": bad})
        assert r.status_code == 400, bad
