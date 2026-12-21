"""Block 2 of the consolidation: reading control before the thesis, traceability of every citation,
one permission rule, cash that cannot be isolated, the approved one-off rule and period alignment.

The MELI case of 18/12/2026 is the regression: readings that came back as structurally valid empty
lists for chunks that do hold relevant content, next to a chunk that rightly holds nothing."""
import json
from datetime import date, timedelta

import pytest

from src import db
from src.deep import llm, read
from src.financials.facts import CompanyFacts, Fact

CIK = "0001099590"
# Short public excerpts of the MELI 10-K (25/02/2026) used as chunk text.
MDA = ("Item 7. Management's Discussion and Analysis\n(In millions)\n"
       "Net revenues and financial income $ 28,893 $ 20,777\n"
       "Net revenues and financial income grew 39.1% driven by Fintech and Commerce.")
LEGAL = "Item 3. Legal Proceedings\nSee Note 12 - Commitments and Contingencies."


def _docs(conn, tmp_path):
    for sec, text in ((":7", MDA), (":3", LEGAL)):
        path = tmp_path / f"{sec[1:]}.txt"
        path.write_text(text, encoding="utf-8")
        conn.execute("INSERT INTO document (id, cik, form, accession, section, items, filed_at, period_end, url, text_path, "
                     "text_sha256, tokens) VALUES (?,?,'10-K','0001099590-26-000006',?,'', '2026-02-25','2025-12-31','u',?,'h',10)",
                     (f"0001099590-26-000006{sec}", CIK, sec[1:], str(path)))
    conn.commit()
    return ["0001099590-26-000006:7", "0001099590-26-000006:3"]


class _Assistant:
    """Answers like the assistant did for MELI: empty lists first, then the targeted re-read."""

    def __init__(self):
        self.asked = []

    def __call__(self, conn, stage, system, user):
        key = llm._key(stage, system, user)
        self.asked.append((stage, key, user))
        if ":targeted" not in stage:
            return key, {"facts": [], "data": []}
        if stage.startswith("reading:0001099590-26-000006:7"):
            return key, {"facts": [{"topic": "resultados", "type": "hecho",
                                    "statement": "Los ingresos crecieron un 39.1 %.",
                                    "quote": "Net revenues and financial income grew 39.1% driven by Fintech and Commerce."}],
                         "data": [], "empty_reason": None}
        return key, {"facts": [], "data": [], "empty_reason": "remite a la nota 12 sin dar cifras"}


@pytest.fixture
def reading_db(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "r.db")
    ids = _docs(conn, tmp_path)
    fake = _Assistant()
    monkeypatch.setattr(llm, "backend", lambda conn=None: "skill")
    monkeypatch.setattr(llm, "ask", fake)
    return conn, ids, fake


def test_empty_readings_get_one_targeted_reread_with_their_own_key(reading_db):
    conn, ids, fake = reading_db
    for d in ids:
        assert read.read_document(conn, d, "MercadoLibre") == (1, 0)
    st = read.status(conn, ids)
    # The set has nothing verified: both sections count, the material one and the irrelevant one.
    assert st["confirmed"] == 0 and sorted(st["unsupported"]) == sorted(ids)
    assert {c["outcome"] for x in st["documents"].values() for c in x["chunks"]} == {"empty"}

    first_keys = {k for _, k, _ in fake.asked}
    for d in st["unsupported"]:
        assert read.reread(conn, d, "MercadoLibre", why="conjunto sin respaldo") == (1, 0)
    targeted = [(s, k, u) for s, k, u in fake.asked if ":targeted" in s]
    assert len(targeted) == 2 and not {k for _, k, _ in targeted} & first_keys
    assert all("intento 1" in u and read.reading_version() in u and "Contexto de tabla" in u for _, _, u in targeted)
    assert "(In millions)" in targeted[0][2] or "(In millions)" in targeted[1][2]

    st = read.status(conn, ids)
    assert st["confirmed"] == 1 and st["unsupported"] == [] and st["exhausted"] == []
    assert st["confirmed_empty"] == ["0001099590-26-000006:3"]
    row = conn.execute("SELECT * FROM fact WHERE verified=1").fetchone()
    assert row["heading"] and "Management" in row["heading"] and "39.1%" in row["excerpt"]
    # Earlier answers stay in the cache; nothing is asked again, neither the first reading nor the re-read.
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE attempt=1").fetchone()[0] == 2
    asked = len(fake.asked)
    for d in ids:
        assert read.read_document(conn, d, "MercadoLibre") == (1, 0)
        assert read.reread(conn, d, "MercadoLibre") == (0, 0)
    assert len(fake.asked) == asked


def test_spent_retries_leave_the_section_exhausted_and_a_failed_retry_keeps_old_citations(reading_db, monkeypatch):
    conn, ids, fake = reading_db
    for d in ids:
        read.read_document(conn, d, "MercadoLibre")
    conn.execute("INSERT INTO fact (document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
                 "VALUES (?,?,0,'other','fact','previa','Net revenues and financial income grew 39.1% driven by Fintech',1)",
                 (ids[0], read.reading_version()))
    kept = conn.execute("SELECT id FROM fact WHERE verified=1").fetchone()["id"]
    monkeypatch.setattr(llm, "ask", lambda c, s, sy, u: (llm._key(s, sy, u), {"facts": [{"statement": "x", "quote": "not in the chunk at all"}],
                                                                              "data": []}))
    conn.execute("UPDATE reading SET outcome='empty'")
    assert read.reread(conn, ids[1], "MercadoLibre") == (1, 0)
    st = read.status(conn, ids)
    assert ids[1] in st["exhausted"]                      # the re-read came back with nothing verifiable
    assert conn.execute("SELECT verified FROM fact WHERE id=?", (kept,)).fetchone()[0] == 1


def test_a_failed_reading_is_not_fixed_by_retrying_the_writing(tmp_path):
    from src.deep import permission as P

    conn = db.connect(tmp_path / "p.db")
    _analysis(conn, 1, evidence={"facts": [], "data": [], "documents": [], "missing": ["0001-26-000006:7"]})
    conn.execute("INSERT INTO narrative (analysis_id, part, template, text, valid) VALUES (1,'q1','Texto','Texto',1)")
    perm = P.evaluate(conn, 1)
    assert perm["blocks_entry"] and perm["status"] == "evidence_missing"
    # A new, valid writing attempt changes nothing: the evidence is what is missing.
    conn.execute("UPDATE narrative SET template='Otro texto', valid=1")
    assert P.evaluate(conn, 1)["blocks_entry"]


# ---------------------------------------------------------------------------
# Traceability and permissions
# ---------------------------------------------------------------------------

def _analysis(conn, aid, *, cik=CIK, mode="llm", stage="done", facts_as_of="2026-09-30", evidence=None, sid="VALUE_INVESTING"):
    conn.execute("INSERT OR IGNORE INTO company (cik, ticker, name) VALUES (?, 'MELI', 'MercadoLibre')", (cik,))
    conn.execute("INSERT OR IGNORE INTO fast_run (id, run_dir, strategy_id, data_cutoff) VALUES (1, 'r', ?, '2026-12-18')", (sid,))
    conn.execute("INSERT INTO analysis (id, cik, fast_run_id, strategy_id, cutoff, facts_as_of, stage, mode, inputs_key, price) "
                 "VALUES (?,?,1,?,'2026-12-18',?,?,?,?,100)", (aid, cik, sid, facts_as_of, stage, mode, f"k{aid}"))
    if evidence is not None:
        conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (?, 'evidence', ?)", (aid, json.dumps(evidence)))
    conn.commit()


def _fact(conn, fid, doc, *, cik=CIK, filed="2026-02-25", statement="Ingresos +39.1 %", quote="revenues grew 39.1% in 2025"):
    conn.execute("INSERT OR IGNORE INTO document (id, cik, form, section, filed_at, url) VALUES (?,?,'10-K','7',?,'u')", (doc, cik, filed))
    conn.execute("INSERT INTO fact (id, document_id, questionnaire_version, chunk, topic, type, statement, quote, verified) "
                 "VALUES (?,?,'3',0,'results','fact',?,?,1)", (fid, doc, statement, quote))


def test_reopening_detects_each_invalidated_reference_even_one_written_only_in_prose(tmp_path):
    """MELI F2533 (cited as evidence) and F2896 (only in the summary prose), invalidated one at a time."""
    from src.deep import report

    conn = db.connect(tmp_path / "t.db")
    _fact(conn, 2533, "d1")
    _fact(conn, 2896, "d1")
    _analysis(conn, 41, evidence={"facts": [2533, 2896], "data": [], "documents": ["d1"], "missing": []})
    thesis = {"summary": "La caja ajustada cayó (F2896).", "moat": {"why": "Ingresos +39.1 %", "evidence": ["F2533"]}}
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (41,'thesis',?,1,'[]')", (json.dumps(thesis),))
    conn.commit()

    def unconfirmed():
        d = report._load(conn, 41)
        return d["unconfirmed"], d["permission"]

    assert unconfirmed() == ([], unconfirmed()[1]) and not unconfirmed()[1]["blocks_entry"]
    for ref in (2533, 2896):
        conn.execute("UPDATE fact SET verified=0 WHERE id=?", (ref,))
        refs, perm = unconfirmed()
        assert refs == [f"F{ref}"] and perm["blocks_entry"] and perm["status"] == "evidence_unresolved"
        conn.execute("UPDATE fact SET verified=1 WHERE id=?", (ref,))


@pytest.mark.parametrize("change", ["other_issuer", "future", "other_run"])
def test_a_reference_of_another_issuer_run_or_a_later_filing_fails(tmp_path, change):
    from src.deep import trace as T

    conn = db.connect(tmp_path / "t.db")
    _fact(conn, 1, "d1", cik="0000000001" if change == "other_issuer" else CIK,
          filed="2026-12-30" if change == "future" else "2026-02-25")
    _analysis(conn, 7, evidence={"facts": [] if change == "other_run" else [1], "data": [], "documents": ["d1"], "missing": []})
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (7,'thesis',?,1,'[]')",
                 (json.dumps({"moat": {"why": "Ingresos +39.1 %", "evidence": ["F1"]}}),))
    t = T.trace(conn, 7)
    expected = {"other_issuer": "de otro emisor", "future": "publicada después del corte",
                "other_run": "fuera de la evidencia de esta ejecución"}[change]
    assert expected in t["problems"]["F1"] and t["blocking"]


def test_an_old_sheet_without_evidence_inventory_is_not_blocked_for_lacking_it(tmp_path):
    from src.deep import permission as P

    conn = db.connect(tmp_path / "o.db")
    _analysis(conn, 40)                                   # stored before the inventory existed
    conn.execute("INSERT INTO argument (analysis_id, kind, content, valid, errors) VALUES (40,'thesis','{\"summary\":\"x\"}',1,'[]')")
    perm = P.evaluate(conn, 40)
    assert not perm["blocks_entry"] and perm["status"] == "first_analysis"


def test_permission_classes(tmp_path):
    from src.deep import permission as P

    conn = db.connect(tmp_path / "c.db")
    ok = {"facts": [1], "data": [], "documents": ["d1"], "missing": [], "confirmed_empty": ["x:3"]}
    _fact(conn, 1, "d1")
    _analysis(conn, 1, evidence=ok)
    assert P.evaluate(conn, 1)["status"] == "first_analysis" and P.evaluate(conn, 1)["gaps"]
    _analysis(conn, 2, mode="mechanical", sid="MID_LARGE_COMPOUNDER")
    assert P.evaluate(conn, 2)["status"] == "mechanical_voluntary" and not P.evaluate(conn, 2)["blocks_entry"]
    # A failed re-run on the same accounts is reported; one on newer accounts leaves the sheet historical.
    _analysis(conn, 3, stage="thesis", facts_as_of="2026-09-30")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (3,'failure','{}')")
    perm = P.evaluate(conn, 1)
    assert perm["status"] == "retry_incomplete" and not perm["blocks_entry"]
    conn.execute("UPDATE analysis SET facts_as_of='2026-12-31' WHERE id=3")
    assert P.evaluate(conn, 1)["blocks_entry"]
    conn.execute("DELETE FROM result WHERE analysis_id=3")
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1,'cash_quality',?)",
                 (json.dumps({"valuable": False, "reason_es": "caja no aislable", "reason_en": "cash not isolable"}),))
    perm = P.evaluate(conn, 1)
    assert perm["status"] == "not_valuable" and perm["blocks_entry"]
    _analysis(conn, 4, stage="reading", sid="SMALL_CAP_ASYMMETRY")
    assert P.evaluate(conn, 4)["status"] == "state_error"


def test_every_path_reads_the_same_block(tmp_path):
    """Technical, New money and Watchlist read the DEEP context through `load_deep_context`."""
    from src.technical import bridge, planner

    conn = db.connect(tmp_path / "b.db")
    _analysis(conn, 1, evidence={"facts": [], "data": [], "documents": [], "missing": ["d:7"]})
    for name, low, mid in (("bear", 80, 90), ("base", 100, 110), ("bull", 130, 140)):
        conn.execute("INSERT INTO scenario (analysis_id, name, probability, value_low, value_mid, value_high) VALUES (1,?,?,?,?,?)",
                     (name, .25 if name != "base" else .5, low, mid, mid + 10))
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1,'numbers',?)",
                 (json.dumps({"comparison": {"weighted_value": 112.5}, "weighted_return": .12}),))
    conn.commit()
    for lang in ("es", "en"):
        from src import i18n
        with i18n.language_context(lang):
            ctx = bridge.load_deep_context(conn, 1, "2026-12-19")
            rev = ctx["review"]
            assert rev["pending_deep_review"] and rev["permission"]["blocks_entry"]
            gate = planner.evaluate_thesis_entry_gate(rev["thesis_state"], rev["alert_level"], rev["alert_cause"], True)
            assert gate["thesis_alert_blocked"] or gate.get("blocked") or gate.get("pending_review", True)
    conn.close()
    again = db.connect(tmp_path / "b.db")                   # reopen: same answer after a restart
    assert bridge.load_deep_context(again, 1, "2026-12-19")["review"]["pending_deep_review"]


# ---------------------------------------------------------------------------
# Cash of the operating business
# ---------------------------------------------------------------------------

TENK_TABLE = """The following table shows a reconciliation of Net cash provided by operating activities to Adjusted free cash flow:
Year Ended December 31,
2025 2024 (3)
2023 (3)
(In millions)
Net cash provided by operating activities ("CFO") $ 12,116 $ 7,918 $ 5,140
Adjustments to reconcile CFO to Adjusted free cash flow (1)
(15) 211 70
Increase in cash and cash equivalents and investments related to customer funds due to regulatory requirements (4,986) (3,072) (1,463)
Investments in property and equipment and intangible assets (1,327) (860) (509)
Changes in loans receivable, net (6,659) (4,688) (2,047)
Proceeds from loans payable and other financial liabilities related to our Fintech solutions, net 2,352 1,706 248
Adjusted free cash flow 1,481 1,215 1,439
"""
TENQ_TABLE = """following table shows a reconciliation of Net cash provided by operating activities to Adjusted free cash flow:
Nine Months Ended September 30,
2026 2025
(In millions)
Net cash provided by operating activities ("CFO") $ 8,687 $ 6,907
Adjustments to reconcile CFO to Adjusted free cash flow (1)
38 70
Increase in cash and cash equivalents and investments related to customer funds due to regulatory requirements (3,574) (2,528)
Investments in property and equipment and intangible assets (1,215) (900)
Changes in loans receivable, net (6,212) (4,586)
Proceeds from loans payable and other financial liabilities related to our Fintech solutions, net 2,719 1,755
Adjusted free cash flow 443 718
"""


def test_meli_reconciliation_row_by_row_without_adopting_either_flow(tmp_path):
    from src.deep import cash_quality as CQ

    conn = db.connect(tmp_path / "c.db")
    for doc, text, filed in (("k:7", TENK_TABLE, "2026-02-25"), ("q:MDA", TENQ_TABLE, "2026-11-05")):
        p = tmp_path / f"{doc.replace(':', '_')}.txt"
        p.write_text(text, encoding="utf-8")
        conn.execute("INSERT INTO document (id, cik, form, section, filed_at, url, text_path) VALUES (?,?,?,?,?,'u',?)",
                     (doc, CIK, "10-K" if doc.startswith("k") else "10-Q", doc.split(":")[1], filed, str(p)))
    raw = {"NotesAndLoansReceivableNetCurrent": {"units": {"USD": [{"end": "2026-09-30", "filed": "2026-11-05", "val": 15.7e9}]}}}
    r = CQ.assess(conn, CIK, "2026-12-18", ["k:7", "q:MDA"], revenue_ttm=38_523e6, ocf_ttm=13_896e6, capex_ttm=1_642e6, raw=raw)
    rows = [round(x["value"]) for x in r["reconciliation"]["rows"]]
    assert rows == [13_896, -47, -6_032, -1_642, -8_285, 3_316, 1_206]
    assert r["reconciliation"]["balanced"] and r["conventional_fcf"] == 12_254e6
    assert round(r["conventional_margin"], 4) == .3181 and round(r["issuer_adjusted_margin"], 4) == .0313
    assert r["financial_activity"] and r["valuable"] is False and "12,254" in r["reason_es"]


def test_non_financial_issuer_stays_valuable():
    from src.deep import cash_quality as CQ

    raw = {"RestrictedCashCurrent": {"units": {"USD": [{"end": "2026-09-30", "filed": "2026-11-05", "val": 1e6}]}}}
    r = CQ.assess(None, "0000910521", "2026-12-18", [], revenue_ttm=5e9, ocf_ttm=1e9, capex_ttm=1e8, raw=raw)
    assert not r["financial_activity"] and r["valuable"]


# ---------------------------------------------------------------------------
# One-offs: only cash actually paid
# ---------------------------------------------------------------------------

def _cf():
    d = date(2026, 9, 30)
    ends = [(d - timedelta(days=91 * i)).isoformat() for i in range(8)]
    return CompanyFacts(cik="1", standard="us-gaap", currency="USD", filer_category="DOMESTIC_SEC_FILER",
                        latest_period_end=ends[0], fiscal_years=[],
                        quarters={"revenue": [Fact(1e9, e) for e in ends], "operating_cash_flow": [Fact(2e8, e) for e in ends],
                                  "capex": [Fact(2e7, e) for e in ends],
                                  "stock_based_compensation": [Fact(1e7, e) for e in ends[4:]],
                                  "income_tax_expense": [Fact(2.5e7, e) for e in ends],
                                  "pretax_income": [Fact(1e8, e) for e in ends]})


@pytest.mark.parametrize("concept,quote,expected", [
    # MELI D467: the reversal of a provision proves no payment.
    ("Reversión de la provisión ICMS-DIFAL", "we recorded a reversal on the $ 33 million provision related to ICMS-DIFAL", 0.0),
    ("Acuerdo legal", "In the quarter we paid $50 million to settle the claim.", 50e6 * .75),
    ("Pago del acuerdo con la FTC", "El pago de $50 millones se realizó en el trimestre.", 50e6 * .75),
    ("Acuerdo legal", "We paid $20 million of the $50 million settlement.", 20e6 * .75),
    ("Impuesto extraordinario ICMS", "We paid $10 million of ICMS tax assessments.", 10e6),
    ("Ganancia por venta de edificio", "We received $8 million of proceeds from the sale.", -8e6 * .75),
    ("Ganancia por venta de edificio", "A gain of $8 million on the sale was recognized.", 0.0),
])
def test_one_off_adjusts_only_cash_paid_or_received(tmp_path, concept, quote, expected):
    from src.deep import stated

    conn = db.connect(tmp_path / "o.db")
    conn.execute("INSERT INTO document (id, cik, form, section, filed_at, period_end, url) "
                 "VALUES ('d','1','10-Q','MDA','2026-11-01','2026-09-30','u')")
    amount = 8e6 if "8 million" in quote else 10e6 if "ICMS tax" in quote else 33e6 if "33" in quote else 50e6
    conn.execute("INSERT INTO datum (document_id, questionnaire_version, kind, fields, quote, verified) VALUES ('d',?,'one_off',?,?,1)",
                 (read.reading_version(), json.dumps({"concept": concept, "amount_usd": amount, "months": 3, "period_end": "2026-09-30"}), quote))
    res = stated.one_offs(conn, ["d"], _cf(), "2026-09-30")
    assert res["after_tax"] == pytest.approx(expected)
    if expected == 0.0:
        assert res["sensitivity"] and res["items"] == []


def test_stock_pay_absent_is_not_a_declared_zero_and_ratios_use_one_period():
    from src.deep import numbers as N, signals as S

    cf = _cf()
    sigs = S.company_signals(cf)
    assert "sbc_to_fcf_ttm" not in {s.name for s in sigs}        # 2024 stock pay never divides 2026 cash
    b, extra = N.base(cf, 10.0, 1e8, 0.0, {"items": [], "after_tax": 0, "tax_rate": .25}, 0.0, .25)
    names = {s.name: s for s in extra}
    assert "sbc_missing_margin_effect" in names and names["sbc_missing_margin_effect"].value < 0
    assert "dato ausente" in names["fcf_after_sbc_margin_ttm"].detail
    cf.quarters["stock_based_compensation"] = [Fact(0.0, q.end) for q in cf.quarters["revenue"]]
    sigs = {s.name: s.value for s in S.company_signals(cf)}
    assert sigs["sbc_to_fcf_ttm"] == 0.0                         # declared zero
    _, extra = N.base(cf, 10.0, 1e8, 0.0, {"items": [], "after_tax": 0, "tax_rate": .25}, 0.0, .25)
    assert "sbc_missing_margin_effect" not in {s.name for s in extra}


# ---------------------------------------------------------------------------
# Per-share figures across splits; mechanical scenarios
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ratio", [2.0, 0.1])          # a 2:1 split and a 1:10 reverse split
def test_eps_and_its_guidance_share_one_basis_after_a_split(tmp_path, ratio):
    from src.deep import signals as S, stated

    cf = _cf()
    cf.split_events = [{"effective_date": "2026-03-01", "ratio": ratio, "event_type": "split"}]
    cf.annual["eps_diluted"] = {"2025-12-31": Fact(4.0, "2025-12-31", filed="2026-02-10"),        # before the split
                                "2024-12-31": Fact(3.0 / ratio, "2024-12-31", filed="2026-06-01")}  # restated after it
    eps = dict(S.series(cf)["eps_diluted_fy"])
    assert eps["2025-12-31"] == pytest.approx(4.0 / ratio) and eps["2024-12-31"] == pytest.approx(3.0 / ratio)
    conn = db.connect(tmp_path / "g.db")
    conn.execute("INSERT INTO document (id, cik, form, section, filed_at, url) VALUES ('g','1','8-K','EX99','2025-01-20','u')")
    conn.execute("INSERT INTO datum (document_id, questionnaire_version, kind, fields, quote, verified) VALUES ('g',?,'guidance',?,'q',1)",
                 (read.reading_version(), json.dumps({"metric": "eps_gaap", "fiscal_year": 2025, "fiscal_quarter": 0, "low": 3.8, "high": 4.2})))
    import src.deep.stated as st
    orig = st.fiscal_years
    st.fiscal_years = lambda cik, cutoff: {2025: "2025-12-31"}
    try:
        g = stated.guidance_check(conn, ["g"], cf, "1", "2026-12-18")[0]
    finally:
        st.fiscal_years = orig
    assert g["reported_low"] == 3.8 and g["split_factor"] == ratio
    assert g["low"] == pytest.approx(3.8 / ratio) and g["high"] == pytest.approx(4.2 / ratio)
    assert g["result"] == "dentro"                         # both ends and the actual on the same basis


def test_mechanical_uses_the_llm_terminal_anchors_and_no_scenarios_with_a_negative_margin():
    from src.deep import numbers as N, valuation as V

    b = V.Base(revenue=1e9, margin=.12, net_debt=0, shares=1e8, price=20, as_of="2026-09-30")
    pol = V.Policy(.10, .025, 5, 5)
    cal = {"cagr_5y_p25": .02, "cagr_5y_p50": .05, "cagr_5y_p75": .09, "terminal_hint": .035,
           "terminal_bear": .035, "terminal_bull": .035}
    anchors = {"bear": .005, "base": .025, "bull": .032}
    sc = N.mechanical_scenarios(None, b, pol, calibrated=cal, anchors=anchors, terminal_bounds=[-.03, .03])
    assert [sc[k]["terminal_growth"] for k in ("bear", "base", "bull")] == [.005, .025, .03]
    fixed = N.mechanical_scenarios(None, b, pol, calibrated=cal, anchors=anchors, profile_terminal=.02)
    assert all("terminal_growth" not in fixed[k] for k in ("bear", "base", "bull"))   # the profile's own value
    assert N.mechanical_scenarios(None, V.Base(1e9, -.05, 0, 1e8, 20), pol, calibrated=cal) is None


def test_a_sheet_not_valuable_renders_its_ranges_as_a_diagnostic_without_scenario_rows():
    """Real MELI run of 19/12: the written report assumed scenario rows and stopped the analysis with KeyError."""
    from src.deep import html_report as H, report as R

    rng = {"low": 1, "mid": 2, "high": 3}
    num = {"valuation_status": "diagnostic", "policy": {"discount_rate": .09, "terminal_growth": .025}, "reverse_by_rate": {},
           "scenarios": {k: {"range": rng, "probability": .25, "revenue_growth": .1, "fcf_margin": .1} for k in ("bear", "base", "bull")}}
    d = {"res": {"numbers": num}, "proj": {}, "scen": {}, "a": {"price": 10.0}}
    table = R._scenario_table(d)
    assert "diagnóstico" in table[0].lower() or "diagnostic" in table[0].lower()
    assert any("**2**" in row for row in table)
    assert H._scenario_table_html(d)


def test_a_diagnostic_sheet_never_yields_a_ceiling_in_any_path(tmp_path):
    """Real MELI run of 19/12: Watchlist read the weighted value of the diagnostic ranges as a ceiling."""
    from src.deep import numbers as N
    from src.deep.valuation import maximum_acceptable_price
    from src.technical import bridge

    res = {"comparison": {"weighted_value": 2246.24}, "margin_of_safety": {"weighted": .3}, "weighted_return": .2, "scenarios": {}}
    N.as_diagnostic(res, {"valuable": False})
    assert "comparison" not in res and res["diagnostic"]["comparison"]["weighted_value"] == 2246.24
    assert maximum_acceptable_price(None, (res.get("comparison") or {}).get("weighted_value")) is None
    conn = db.connect(tmp_path / "d.db")
    _analysis(conn, 1, evidence={"facts": [1], "data": [], "documents": [], "missing": []})
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1,'numbers',?)", (json.dumps(res),))
    conn.execute("INSERT INTO result (analysis_id, name, content) VALUES (1,'cash_quality','{\"valuable\": false}')")
    with pytest.raises(ValueError):
        bridge.load_deep_context(conn, 1, "2026-12-19")


def test_cash_quality_without_the_companyfacts_file_declares_the_gap(monkeypatch):
    """A clean installation without companyfacts.zip stopped every DEEP analysis with FileNotFoundError."""
    from src.deep import capital, cash_quality as CQ

    def missing(cik):
        raise FileNotFoundError("companyfacts.zip")

    monkeypatch.setattr(capital, "raw_facts", missing)
    r = CQ.assess(None, CIK, "2026-12-18", [], revenue_ttm=1e9, ocf_ttm=2e8, capex_ttm=2e7)
    assert r["xbrl_balances_unavailable"] and r["valuable"] and not r["financial_activity"]
