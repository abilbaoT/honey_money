"""Tests for i18n infrastructure, ES/EN catalogs, locale-aware formatting, and UI switching."""
from __future__ import annotations

import json
import re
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


def test_bilingual_config_json_metadata_completeness():
    cdir = config_dir()

    # Portfolio exit reasons & note tags
    pf = json.loads((cdir / "portfolio.json").read_text(encoding="utf-8"))
    for row in pf["journal"]["exit_reasons"] + pf["journal"]["note_tags"]:
        assert row.get("label_en", "").strip(), f"Missing label_en in portfolio.json: {row['id']}"

    # LLM agents
    ag = json.loads((cdir / "llm_agent.json").read_text(encoding="utf-8"))
    for k, v in ag["agents"].items():
        assert v.get("label_en", "").strip(), f"Missing label_en in llm_agent.json: {k}"

    # Data health categories
    dh = json.loads((cdir / "data_health.json").read_text(encoding="utf-8"))
    for cat in dh["categories"]:
        assert cat.get("label_en", "").strip(), f"Missing label_en in data_health.json: {cat['id']}"

    # Monitoring 8-K item labels
    mon = json.loads((cdir / "monitoring.json").read_text(encoding="utf-8"))
    sec = mon["triggers"]["sec_events"]
    assert set(sec["item_labels"]) == set(sec["item_labels_en"])

    # Macro series & forbidden words
    mac = json.loads((cdir / "macro.json").read_text(encoding="utf-8"))
    for grp in (mac["fred"]["series"], mac["yahoo"]["series"]):
        for k, v in grp.items():
            assert v.get("label_en", "").strip(), f"Missing label_en in macro.json: {k}"
    assert mac["explain"].get("forbidden_words_en")

    # Technical forbidden words
    tech = json.loads((cdir / "technical.json").read_text(encoding="utf-8"))
    assert tech["explain"].get("forbidden_words_en")

    # DEEP alert levels, forbidden words & reassuring phrases
    dp = json.loads((cdir / "deep.json").read_text(encoding="utf-8"))
    assert set(dp["tracking"]["alert_levels"]) == set(dp["tracking"]["alert_levels_en"])
    assert dp["writing"].get("forbidden_words_en")
    assert dp["writing"].get("reassuring_phrases_en")

    # DEEP strategy profiles
    for spath in sorted((cdir / "deep_strategies").glob("*.json")):
        prof = json.loads(spath.read_text(encoding="utf-8"))
        fr = prof["framing"]
        for k in ("danger_title_en", "danger_short_label_en", "danger_case_label_en"):
            assert fr.get(k, "").strip(), f"Missing {k} in {spath.name}"
        for tid, t in prof["checklist"]["tests"].items():
            assert t.get("label_en", "").strip(), f"Missing label_en for test {tid} in {spath.name}"
        for st in prof["strengths"]:
            assert st.get("label_en", "").strip(), f"Missing label_en for strength {st['id']} in {spath.name}"
        for q in prof["questions"]:
            assert q.get("title_en", "").strip(), f"Missing title_en for question {q['id']} in {spath.name}"


def test_bilingual_prompts_preserve_placeholders_and_switch_language():
    import string
    from src.deep import config as deep_cfg
    from src.macro import config as macro_cfg
    from src.technical import config as tech_cfg

    def _fields(tmpl: str) -> set[str]:
        return {fname for _, fname, _, _ in string.Formatter().parse(tmpl) if fname is not None}

    loaders = [
        (deep_cfg.PROMPTS_DIR, deep_cfg.prompt),
        (macro_cfg.PROMPTS_DIR, macro_cfg.prompt),
        (tech_cfg.PROMPTS_DIR, tech_cfg.prompt),
        (config_dir() / "health_prompts", lambda n: i18n.render_prompt(config_dir() / "health_prompts", n)),
    ]
    checked = 0
    for pdir, loader in loaders:
        for md in sorted(pdir.glob("*.md")):
            if md.name == "deep_llm_skill.md":
                continue
            with i18n.language_context("es"):
                es_txt = loader(md.name)
            with i18n.language_context("en"):
                en_txt = loader(md.name)
            assert es_txt == md.read_text(encoding="utf-8"), f"ES prompt drifted for {md.name}"
            assert en_txt != es_txt, f"EN prompt identical to ES for {md.name}"
            assert "escribe en español" not in en_txt.lower(), f"Spanish directive leaked in EN {md.name}"
            assert "en español llano" not in en_txt.lower(), f"Spanish directive leaked in EN {md.name}"
            # System prompts (except read_system which only has {max_facts}) & user prompts must keep exact format fields
            if not md.name.endswith("_system.md") or md.name == "read_system.md":
                assert _fields(es_txt) == _fields(en_txt), f"Placeholder mismatch in {md.name}"
            checked += 1
    assert checked >= 20


def test_bilingual_forbidden_words_and_english_stray_numbers():
    from src.deep import validate as deep_val
    from src.deep import write as deep_write
    from src.macro import explain as macro_ex
    from src.technical import explain as tech_ex

    # ES rejects 'comprar'
    with i18n.language_context("es"):
        assert deep_val.check_forbidden({"headline": "Recomendamos comprar ahora"})
        assert not deep_val.check_forbidden({"headline": "Cumple los criterios de la estrategia"})

    # EN rejects advice wording but allows legitimate business English ('buybacks', 'sells software')
    with i18n.language_context("en"):
        assert deep_val.check_forbidden({"headline": "This stock is a strong buy today"})
        assert deep_val.check_forbidden({"headline": "We recommend buying shares now"})
        assert not deep_val.check_forbidden({"headline": "The company sells software and funds share buybacks"})

        # English date/tenor labels pass stray_numbers in macro, technical, and DEEP write
        assert macro_ex.stray_numbers("On Jan 15, 2026 the 10-year yield and 52-week S&P 500 stayed calm.") == []
        assert tech_ex.stray_numbers("Level 1 alert on Jan 15, 2026: tranche 1 near support 1 over 52 weeks.") == []
        assert deep_write.stray_numbers("In Item 1A of the 2026 10-K on Jan 15, 2026, Year 1 revenue looks resilient.") == []


def test_demo_mode_renders_all_routes_cleanly_in_english_and_spanish(tmp_path, monkeypatch):
    from html.parser import HTMLParser
    import re
    from src.demo import seed_demo_data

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
        "/company/ALDR",
        "/company/ALDR?tab=escenarios",
        "/company/ALDR?tab=tecnico",
        "/company/ALDR?tab=noticias",
        "/company/ALDR?tab=diario",
        "/company/KSTR",
        "/company/VLTR",
        "/company/BORL",
    )

    # 1. English demo: every route renders HTTP 200 in English with zero Spanish leaks
    en_dir = tmp_path / "demo_en"
    _bind_temp_db(en_dir, monkeypatch)
    info_en = seed_demo_data(en_dir, lang="en")
    assert info_en["lang"] == "en"
    user_settings.clear_caches()
    client_en = TestClient(create_app(demo_mode=True))
    for url in routes:
        r = client_en.get(url)
        assert r.status_code == 200, f"EN demo {url} returned {r.status_code}"
        assert '<html lang="en">' in r.text, f"EN demo {url} missing <html lang=\"en\">"
        p = _TextExtractor()
        p.feed(r.text)
        leaks = [c for c in p.chunks if accent_re.search(c) and c not in ("Español", "—")]
        assert not leaks, f"Spanish leak(s) on EN demo {url}: {leaks}"

    # 2. Spanish demo: key routes render HTTP 200 in Spanish
    es_dir = tmp_path / "demo_es"
    _bind_temp_db(es_dir, monkeypatch)
    info_es = seed_demo_data(es_dir, lang="es")
    assert info_es["lang"] == "es"
    user_settings.clear_caches()
    client_es = TestClient(create_app(demo_mode=True))
    for url in ("/", "/macro", "/portfolio", "/technical", "/company/ALDR", "/company/ALDR?tab=tecnico"):
        r = client_es.get(url)
        assert r.status_code == 200, f"ES demo {url} returned {r.status_code}"
        assert '<html lang="es">' in r.text
        assert "No es asesoramiento financiero" in r.text


def test_stored_spanish_summaries_and_signals_localize_cleanly_in_english():
    from src import i18n, labels, state
    from src.deep import report as DR
    from src.macro import engine as ME

    with i18n.language_context("en"):
        # 1. Stored Spanish FAST statistical bias summary translates cleanly
        sample_es = (
            "<p>Umbrales activos: calidad mínima 55 · selección automática ≥ 85 · zona manual ≥ 75.</p>"
            "<table><thead><tr><th>Indicador</th><th>Todas las puntuadas</th><th>Puerta automática</th></tr></thead>"
            "<tbody><tr><td>Capitalización mediana</td><td class='num'>1.500 M$</td><td class='num'>8.400 M$</td></tr>"
            "<tr><td>ROIC mediana</td><td class='num'>14,8 %</td><td class='num'>22,3 %</td></tr></tbody></table>"
            "<div>Empresas seleccionables (automáticas y manuales)</div>"
            "<table><thead><tr><th>Empresa</th><th>Puerta</th><th class='text-end'>Combinada</th><th class='text-end'>Calidad</th></tr></thead>"
            "<tbody><tr><td>ACME</td><td>Automática</td><td class='num'>88,5</td><td class='num'>90,1</td></tr></tbody></table>"
        )
        en_html = state.localize_bias_html(sample_es, lang="en")
        assert "Active thresholds: minimum quality 55" in en_html
        assert "<th>Indicator</th>" in en_html
        assert ">Automatic<" in en_html
        assert "Eligible companies (automatic and manual)" in en_html
        assert "$1,500M" in en_html
        assert "14.8%" in en_html
        assert "Umbrales activos" not in en_html

        # 2. Stored Spanish Macro allocation reasons translate cleanly
        snap = {
            "allocation": {
                "reasons": [
                    "Tipos reales altos → algo más de peso a Value y disciplina en Small Caps que aún no ganan dinero (sin penalizar Compounders que se financian solos).",
                    "Crédito (HY/CCC) ensanchándose o condiciones financieras en estrés → cautela en Small Caps y prioridad a caja neta.",
                ]
            }
        }
        loc_snap = ME.localize_macro_snapshot(snap, lang="en")
        reasons_en = loc_snap["allocation"]["reasons"]
        assert any("High real yields" in r for r in reasons_en)
        assert any("Credit spreads (HY/CCC) widening" in r for r in reasons_en)
        assert not any("Tipos reales" in r or "Crédito" in r for r in reasons_en)

        # 3. Risk level & DEEP risk detail localize cleanly
        assert labels.risk_level_label("moderado") == "moderate"
        detail = DR._risk_detail({"critical_reds": 1, "warning_reds": 1})
        assert "1 critical red of" in detail and "1 warning red" in detail

    # 4. Bidirectional EN -> ES Macro snapshot localization (alerts, rates & credit implications)
    en_snap = {
        "rates": {
            "implication": (
                "High real yields demand valuation discipline in pre-profitable small caps and favor value; "
                "self-funded compounders with net cash are less sensitive to the level than to rapid yield spikes."
            )
        },
        "credit": {
            "implication": (
                "Credit sits in a normal absolute range: corporate financing shows no stress. "
                "Watch out: the weakest tier (CCC) shows tension, an early warning for fragile small/micro caps. "
                "Early warning: credit spreads (HY/CCC) widened rapidly over the past 3 months; "
                "avoid leveraged firms and review the Watchlist."
            )
        },
        "tactical": {
            "alert_level": 2,
            "alert_label": "Tension",
            "alert_reasons": ["rapid HY and CCC spread widening", "pullback in Russell 2000"],
            "note": (
                "Rapid HY and CCC spread widening; pullback in Russell 2000. "
                "Review the Watchlist: companies with intact DEEP theses may be pulled down with the market. "
                "Entries switch to prudent tranches to preserve cash for deeper pullbacks."
            ),
        },
    }
    loc_es = ME.localize_macro_snapshot(en_snap, lang="es")
    assert loc_es["tactical"]["alert_label"] == "Tensión"
    assert "Revisa la Watchlist" in loc_es["tactical"]["note"]
    assert "Rapid HY" not in loc_es["tactical"]["note"]
    assert "Los tipos reales altos" in loc_es["rates"]["implication"]
    assert "Crédito en zona normal" in loc_es["credit"]["implication"]
    assert "Alerta temprana:" in loc_es["credit"]["implication"]






def test_fast_cohort_table_is_written_in_the_active_language():
    """The FAST cohort table stored at import follows the interface language, numbers included."""
    from src import state

    bias = {"universe": {"count": 1234, "market_cap_usd_median": 5.5e9, "dividend_payers_share": 0.125},
            "selected": {"count": 10, "market_cap_usd_median": 2.0e9, "dividend_payers_share": 0.5}}
    scores = {"companies": [{"ticker": "AAA", "name": "A", "selection": {"gate": "auto", "combined": 91.25},
                             "quality": {"score": 80.0}}]}
    sel = {"auto_threshold": 90, "manual_threshold": 80, "min_quality": 70}
    with i18n.language_context("es"):
        es = state._render_bias_html(bias, scores, sel)
    with i18n.language_context("en"):
        en = state._render_bias_html(bias, scores, sel)
    assert "Número de empresas" in es and "1.234" in es and "12,5 %" in es and "Automática" in es
    assert "Number of companies" in en and "1,234" in en and "12.5%" in en and "$5,500M" in en
    assert state.localize_bias_html(es, lang="en") == en
    assert state.localize_bias_html(en, lang="es") == es
    assert state.localize_bias_html(en, lang="en") == en
    assert state.localize_bias_html(es, lang="es") == es
    assert not re.search(r"[áéíóúñ]", re.sub(r"<[^>]+>", "", en))
