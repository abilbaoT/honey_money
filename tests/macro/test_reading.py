"""The Macro reading names each marker's instrument and cannot swap nominal and real yields or directions."""
from datetime import date, timedelta

from src import i18n
from src.macro import config as macro_cfg, engine, explain


def _series(values, end="2026-11-27"):
    d0 = date.fromisoformat(end)
    return [((d0 - timedelta(days=len(values) - 1 - i)).isoformat(), float(v)) for i, v in enumerate(values)]


def _snap():
    n = 260
    series = {
        "us2y": _series([4.0] * n), "us10y": _series([4.9] * 220 + [4.3] * 40),
        "us10y_real": _series([2.0] * n), "curve_10y_2y": _series([0.3] * n),
        "hy_oas": _series([3.2] * n), "bbb_oas": _series([1.2] * n),
        "vix": _series([18.0] * n), "vix3m": _series([19.0] * n), "spy": _series([600.0] * n),
    }
    return engine.evaluate(series, "2026-11-27", internal={}, cfg=macro_cfg.load())


def _answer(text):
    return {"plain_reading": text, "events_and_risks": [],
            "scenario_triggers": ["Si el VIX supera {M:th_vix_panic}.", "Si el crédito pasa de {M:th_hy_tense}."]}


def test_legend_identifies_nominal_and_real_ten_year_in_both_languages():
    snap = _snap()
    for lang, nominal_word in (("es", "nominal"), ("en", "nominal")):
        with i18n.language_context(lang):
            meta = explain.marker_meta(snap)
            assert meta["M:us10y"]["kind"] == nominal_word and meta["M:us10y_real"]["kind"] == "real"
            assert meta["M:us10y_chg_3m"]["direction"] == "down" and meta["M:us10y"]["as_of"] == "2026-11-27"
            prompt = explain.build_user_prompt(snap, explain.markers(snap), [])
            line = next(ln for ln in prompt.splitlines() if ln.startswith("- {M:us10y} ="))
            assert "nominal" in line and "2026-11-27" in line
    # The basis that protects a published reading does not depend on the legend
    assert explain.basis(snap) == explain.basis(_snap())


def test_reading_that_swaps_instruments_or_directions_is_rejected():
    snap = _snap()
    vals, meta = explain.markers(snap), explain.marker_meta(snap)
    good = _answer("El bono nominal a 10 años está en {M:us10y} y baja {M:us10y_chg_3m}; el tipo real está en {M:us10y_real}.")
    assert explain.validate_explanation(good, vals, set(), meta=meta) == []
    swapped = _answer("El tipo real a 10 años está en {M:us10y}, y el nominal en {M:us10y_real}.")
    errs = explain.validate_explanation(swapped, vals, set(), meta=meta)
    assert len(errs) == 2 and "nominal" in errs[0] and "real" in errs[1]
    wrong_way = _answer("El bono a 10 años sube {M:us10y_chg_3m} en tres meses.")
    assert any("bajada" in e for e in explain.validate_explanation(wrong_way, vals, set(), meta=meta))
    with i18n.language_context("en"):
        meta_en = explain.marker_meta(snap)
        en_bad = _answer("The real 10-year yield stands at {M:us10y}.")
        assert explain.validate_explanation(en_bad, vals, set(), meta=meta_en)
        en_ok = _answer("The nominal 10-year yield stands at {M:us10y} and fell {M:us10y_chg_3m}.")
        assert explain.validate_explanation(en_ok, vals, set(), meta=meta_en) == []


def test_retry_fixes_the_swap_without_touching_the_computed_level(monkeypatch):
    snap = _snap()
    level = snap["tactical"]["alert_level"]
    answers = iter([
        _answer("El tipo real a 10 años está en {M:us10y}."),
        _answer("El bono nominal a 10 años está en {M:us10y}; el tipo real en {M:us10y_real}."),
    ])
    asked = []

    def fake_ask(conn, stage, system, user):
        asked.append(stage)
        return f"k{len(asked)}", next(answers)

    monkeypatch.setattr(explain.deep_llm, "ask", fake_ask)
    key, filled, errors = explain.run_explain(None, snap, [])
    assert errors == [] and asked == ["macro:2026-11-27", "macro:2026-11-27:retry1"]
    assert "nominal" in filled["plain_reading"] and snap["tactical"]["alert_level"] == level


def test_opposite_fast_rate_moves_keep_the_fall_and_show_the_contradiction():
    cfg = macro_cfg.load()
    snap = _snap()
    rates = {**snap["rates"], "level": "normales", "us2y_trend_3m": "subiendo", "trend_3m": "bajando",
             "real_trend_3m": "estables"}
    credit, tactical = snap["credit"], snap["tactical"]
    alloc = engine.suggest_allocation(rates, credit, tactical, {}, cfg)
    falling_only = engine.suggest_allocation({**rates, "us2y_trend_3m": "estables"}, credit, tactical, {}, cfg)
    assert alloc["rate_direction_conflict"] is True and not falling_only["rate_direction_conflict"]
    assert alloc["suggested_weights"] == falling_only["suggested_weights"]
    assert any("opuestas" in r and "bajada" in r for r in alloc["reasons"])
