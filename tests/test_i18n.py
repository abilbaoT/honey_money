"""Tests for i18n infrastructure, ES/EN catalogs, locale-aware formatting, and UI switching."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import i18n, labels, user_settings
from src.db import connect
from src.deep import fmt as deep_fmt
from src.paths import config_dir
from src.screening.config.settings import settings
from src.ui.app import create_app
from src.ui.registry import get_module, nav_blocks


def _bind_temp_db(tmp_path: Path, monkeypatch) -> Path:
    db_file = tmp_path / "federales.db"
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(user_settings, "db_path", lambda: db_file)
    monkeypatch.delenv("HONEY_MONEY_LANG", raising=False)
    user_settings.clear_caches()
    return db_file


def _flatten_json(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))

    def walk(node: dict, prefix: str = "") -> dict[str, str]:
        out: dict[str, str] = {}
        for k, v in node.items():
            full = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(walk(v, full))
            else:
                out[full] = str(v)
        return out

    return walk(raw)


def test_i18n_catalogs_have_exact_key_parity():
    i18n_dir = config_dir() / "i18n"
    es = _flatten_json(i18n_dir / "es.json")
    en = _flatten_json(i18n_dir / "en.json")

    assert es, "es.json must not be empty"
    assert set(es.keys()) == set(en.keys()), (
        f"Missing in en: {sorted(set(es) - set(en))}; missing in es: {sorted(set(en) - set(es))}"
    )
    for k in es:
        assert es[k].strip(), f"Empty value in es.json for {k}"
        assert en[k].strip(), f"Empty value in en.json for {k}"


def test_active_lang_resolution_and_t_fallbacks(tmp_path, monkeypatch):
    _bind_temp_db(tmp_path, monkeypatch)
    conn = connect()

    try:
        assert i18n.active_lang() == "es"
        assert i18n.active_lang("en-US") == "en"
        assert i18n.active_lang("ES_es") == "es"

        monkeypatch.setenv("HONEY_MONEY_LANG", "en")
        assert i18n.active_lang() == "en"
        with i18n.language_context("es"):
            assert i18n.active_lang() == "es"
        assert i18n.active_lang() == "en"

        monkeypatch.delenv("HONEY_MONEY_LANG", raising=False)
        user_settings.save(conn, {"ui_language": "en"})
        assert i18n.active_lang() == "en"

        assert i18n.t("app.tagline", lang="es") == "Análisis · Cartera"
        assert i18n.t("app.tagline", lang="en") == "Research · Portfolio"
        assert i18n.t("app.demo_badge", lang="en") == "DEMO MODE"
        assert i18n.t("nonexistent.key", default="Fallback") == "Fallback"
        assert i18n.t("nonexistent.key") == "nonexistent.key"
        assert i18n.choose("Inicio", "Home", lang="es") == "Inicio"
        assert i18n.choose("Inicio", "Home", lang="en") == "Home"
    finally:
        conn.close()


def test_locale_formatting_es_vs_en():
    # Numbers
    assert i18n.fmt_num(1234.56, 2, lang="es") == "1.234,56"
    assert i18n.fmt_num(1234.56, 2, lang="en") == "1,234.56"
    assert i18n.fmt_num(-0.0001, 2, lang="en") == "0.00"

    # Percentages
    assert i18n.fmt_pct(0.125, 1, lang="es") == "12,5 %"
    assert i18n.fmt_pct(0.125, 1, lang="en") == "12.5%"
    assert i18n.fmt_pct(0.125, 1, sign=True, lang="en") == "+12.5%"

    # Points
    assert i18n.fmt_pts(0.01, 0, lang="es") == "1 punto"
    assert i18n.fmt_pts(0.01, 0, lang="en") == "1 point"
    assert i18n.fmt_pts(0.032, 1, lang="es") == "3,2 puntos"
    assert i18n.fmt_pts(0.032, 1, lang="en") == "3.2 points"

    # Currencies
    assert i18n.fmt_usd_m(5_577_000_000, 0, lang="es") == "5.577 M$"
    assert i18n.fmt_usd_m(5_577_000_000, 0, lang="en") == "$5,577M"
    assert i18n.fmt_usd_m(-250_000_000, 0, lang="en") == "-$250M"
    assert i18n.fmt_price_usd(77.94, 2, lang="es") == "77,94 $"
    assert i18n.fmt_price_usd(77.94, 2, lang="en") == "$77.94"
    assert i18n.fmt_money_eur(1234.5, 2, lang="es") == "1.234,50\u00a0€"
    assert i18n.fmt_money_eur(1234.5, 2, lang="en") == "€1,234.50"
    assert i18n.fmt_money_usd(-50.25, 2, lang="en") == "-$50.25"

    # Dates
    assert i18n.fmt_date_short("2026-12-15", lang="es") == "15 dic 2026"
    assert i18n.fmt_date_short("2026-12-15", lang="en") == "Dec 15, 2026"
    assert i18n.fmt_date_short("2026-03", lang="en") == "Mar 2026"


def test_deep_fmt_and_labels_respect_active_language():
    with i18n.language_context("es"):
        assert deep_fmt.num(1234.5, 1) == "1.234,5"
        assert deep_fmt.pct(0.063, 1) == "6,3 %"
        assert deep_fmt.usd(5_577_000_000) == "5.577 M$"
        assert deep_fmt.clean_text("Margen de 12.5% en 2025") == "Margen de 12,5 % en 2025"
        assert labels.thesis_state_label("intact") == "Tesis intacta"
        assert labels.action_label("run_deep") == "Analizar DEEP"
        assert labels.confidence_label("high") == "Alta"
        assert get_module("portfolio").title == "Cartera"

    with i18n.language_context("en"):
        assert deep_fmt.num(1234.5, 1) == "1,234.5"
        assert deep_fmt.pct(0.063, 1) == "6.3%"
        assert deep_fmt.usd(5_577_000_000) == "$5,577M"
        assert deep_fmt.clean_text("Margin of 12.5% in 2025") == "Margin of 12.5% in 2025"
        assert labels.thesis_state_label("intact") == "Thesis intact"
        assert labels.action_label("run_deep") == "Run DEEP"
        assert labels.confidence_label("high") == "High"
        assert get_module("portfolio").title == "Portfolio"
        blocks = [b["name"] for b in nav_blocks()]
        assert blocks == ["General", "Research", "Tracking", "Control"]


def test_user_settings_parses_es_and_en_numbers():
    assert user_settings.validate("cash_eur", "10.000,50") == 10000.5
    assert user_settings.validate("cash_eur", "10,000.50") == 10000.5
    assert user_settings.validate("cash_eur", "$10,000.50") == 10000.5
    assert user_settings.validate("ui_language", "en") == "en"
    with pytest.raises(ValueError):
        user_settings.validate("ui_language", "fr")


def test_ui_language_toggle_and_query_override(tmp_path, monkeypatch):
    _bind_temp_db(tmp_path, monkeypatch)
    connect().close()

    client = TestClient(create_app())

    # Default is Spanish
    r_es = client.get("/")
    assert r_es.status_code == 200
    assert '<html lang="es">' in r_es.text
    assert "No es asesoramiento financiero" in r_es.text
    assert "Cartera" in r_es.text

    # Query-string override switches immediately without persisting
    r_q = client.get("/?lang=en")
    assert r_q.status_code == 200
    assert '<html lang="en">' in r_q.text
    assert "Not financial advice" in r_q.text
    assert "Portfolio" in r_q.text
    assert user_settings.stored().get("ui_language") is None

    # POST /settings/language persists ui_language in SQLite
    r_post = client.post(
        "/settings/language",
        data={"lang": "en", "next_url": "/settings"},
        follow_redirects=False,
    )
    assert r_post.status_code == 303
    assert r_post.headers["location"] == "/settings"
    assert user_settings.stored().get("ui_language") == "en"

    # Subsequent requests render in English without query param
    r_en = client.get("/settings")
    assert r_en.status_code == 200
    assert '<html lang="en">' in r_en.text
    assert "Application language" in r_en.text
    assert "Interface" in r_en.text

    # Toggle back to Spanish (returns to default -> removes override)
    r_back = client.post(
        "/settings/language",
        data={"lang": "es", "next_url": "/"},
        follow_redirects=False,
    )
    assert r_back.status_code == 303
    assert i18n.active_lang() == "es"
    r_es2 = client.get("/")
    assert '<html lang="es">' in r_es2.text


def test_all_web_routes_render_cleanly_in_english_without_spanish_leaks(tmp_path, monkeypatch):
    from html.parser import HTMLParser
    import re

    _bind_temp_db(tmp_path, monkeypatch)
    connect().close()
    client = TestClient(create_app())

    class _TextExtractor(HTMLParser):
        def __init__(self):
            super().__init__()
            self.skip = False
            self.chunks: list[str] = []

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip = True

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self.skip = False

        def handle_data(self, data):
            if not self.skip:
                s = data.strip()
                if s:
                    self.chunks.append(s)

    accent_re = re.compile(r"[áéíóúñü¿¡ÁÉÍÓÚÑ]")
    routes = (
        "/",
        "/macro",
        "/fast",
        "/deep",
        "/lab",
        "/technical",
        "/watchlist",
        "/portfolio",
        "/portfolio?tab=dinero-nuevo",
        "/portfolio?tab=dividendos",
        "/journal",
        "/journal?tab=calendario",
        "/journal?tab=diario",
        "/track-record",
        "/settings",
        "/settings?tab=datos",
        "/jobs",
    )
    for url in routes:
        sep = "&" if "?" in url else "?"
        r = client.get(f"{url}{sep}lang=en")
        assert r.status_code == 200, f"{url} returned {r.status_code}"
        assert '<html lang="en">' in r.text, f"{url} missing <html lang=\"en\">"
        p = _TextExtractor()
        p.feed(r.text)
        leaks = [c for c in p.chunks if accent_re.search(c) and c not in ("Español", "—")]
        assert not leaks, f"Untranslated Spanish leak(s) on {url} (EN): {leaks}"

