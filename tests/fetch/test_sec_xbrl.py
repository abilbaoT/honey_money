"""What the XBRL of the reports adds to companyfacts: own tags, cover shares by class, reports companyfacts lacks."""
import pytest

from src.fetch.sec_xbrl import merge, parse
from src.financials.catalog import Company
from src.financials.facts import extract

INSTANCE = b"""<?xml version="1.0" encoding="utf-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
  xmlns:dei="http://xbrl.sec.gov/dei/2024" xmlns:us-gaap="http://fasb.org/us-gaap/2024"
  xmlns:nee="http://www.nexteraenergy.com/20260930" xmlns:iso4217="http://www.xbrl.org/2003/iso4217">
  <xbrli:context id="ytd"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-01-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
  <xbrli:context id="cA"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassAMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:instant>2026-10-26</xbrli:instant></xbrli:period></xbrli:context>
  <xbrli:context id="cB"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassBMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:instant>2026-10-26</xbrli:instant></xbrli:period></xbrli:context>
  <xbrli:context id="seg"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">nee:FPLMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-01-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
  <dei:EntityCommonStockSharesOutstanding contextRef="cA" unitRef="shares" decimals="0">722713745</dei:EntityCommonStockSharesOutstanding>
  <dei:EntityCommonStockSharesOutstanding contextRef="cB" unitRef="shares" decimals="0">380547355</dei:EntityCommonStockSharesOutstanding>
  <dei:TradingSymbol contextRef="cA">CVNA</dei:TradingSymbol>
  <us-gaap:NetCashProvidedByUsedInOperatingActivities contextRef="ytd" unitRef="usd" decimals="-6">9000000000</us-gaap:NetCashProvidedByUsedInOperatingActivities>
  <us-gaap:AdvertisingExpense contextRef="ytd" unitRef="usd" decimals="-6">5</us-gaap:AdvertisingExpense>
  <nee:CapitalExpendituresOfFPL contextRef="ytd" unitRef="usd" decimals="-6">6000000000</nee:CapitalExpendituresOfFPL>
  <nee:OtherCapitalExpenditures contextRef="ytd" unitRef="usd" decimals="-6">500000000</nee:OtherCapitalExpenditures>
  <nee:CapitalExpendituresIncurredButNotYetPaid contextRef="ytd" unitRef="usd" decimals="-6">900000000</nee:CapitalExpendituresIncurredButNotYetPaid>
  <nee:CapitalExpendituresOfFPL contextRef="seg" unitRef="usd" decimals="-6">1</nee:CapitalExpendituresOfFPL>
</xbrli:xbrl>"""


def test_parse_keeps_catalog_tags_own_tags_and_the_cover_by_class():
    p = parse(INSTANCE)
    # standard tags only if the catalog uses them (AdvertisingExpense is not a concept)
    assert {(x["tag"], x["val"]) for x in p["standard"]} == {("NetCashProvidedByUsedInOperatingActivities", 9e9)}
    assert {x["tag"] for x in p["custom"]} == {"CapitalExpendituresOfFPL", "OtherCapitalExpenditures",
                                               "CapitalExpendituresIncurredButNotYetPaid"}   # dimensioned facts left out
    cover = {c["member"]: (c["shares"], c["symbol"]) for c in p["cover"]}
    assert cover == {"us-gaap:CommonClassAMember": (722713745.0, "CVNA"), "us-gaap:CommonClassBMember": (380547355.0, None)}


def _company(cover, price=64.0, class_prices=None, diluted=None, ticker="CVNA"):
    data = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"end": "2026-09-30", "val": 1e9, "form": "10-Q", "filed": "2026-10-28", "accn": "a1"}]}}}}}
    if diluted:
        data["facts"]["us-gaap"]["WeightedAverageNumberOfDilutedSharesOutstanding"] = {"units": {"shares": [
            {"start": "2026-07-01", "end": "2026-09-30", "val": diluted, "form": "10-Q", "filed": "2026-10-28", "accn": "a1"}]}}
    supp = {"filings": [{"accn": "a1", "form": "10-Q", "filed": "2026-10-28", "standard": [], "custom": [],
                         "cover": [{"member": m, "shares": s, "date": "2026-10-26", "symbol": sym} for m, s, sym in cover]}]}
    facts = extract(merge(data, supp), "2026-11-22", "0000000001")
    return Company(facts, {"price": price, "class_prices": class_prices or {}, "classes_included": [ticker]}, ticker, "2026-11-22")


def test_market_cap_adds_every_class_of_the_cover():
    # CVNA: class B (exchangeable LLC units) has no price of its own: valued at the class A price, 1:1
    c = _company([("us-gaap:CommonClassAMember", 722.7e6, "CVNA"), ("us-gaap:CommonClassBMember", 380.5e6, None)])
    v = c.get("market_cap")
    assert v.value == pytest.approx((722.7e6 + 380.5e6) * 64.0) and "CommonClassB valued at the price of CVNA" in v.note
    # LEN: both classes are listed, each at its own price
    c = _company([("us-gaap:CommonClassAMember", 207.9e6, "LEN"), ("us-gaap:CommonClassBMember", 30.0e6, "LEN.B")],
                 price=80.74, class_prices={"LEN-B": 78.42}, ticker="LEN")
    assert c.get("market_cap").value == pytest.approx(207.9e6 * 80.74 + 30.0e6 * 78.42)


def test_a_total_row_of_the_cover_is_not_added_and_an_implausible_cover_is_refused():
    # BLK: "fully diluted shares" = common + exchangeable units
    c = _company([("us-gaap:CommonStockMember", 154.4e6, "BLK"), ("blk:FullyDilutedSharesMember", 162.0e6, None),
                  ("blk:ExchangeableUnitsMember", 7.6e6, None)], price=1100.0, ticker="BLK")
    assert c.get("market_cap").value == pytest.approx(162.0e6 * 1100.0)
    # SKYD: 5,013 M listed shares on the cover against 1,125 M diluted shares -> tagging error, cover not used
    c = _company([("us-gaap:CommonClassAMember", 31.5e6, None), ("us-gaap:CommonClassBMember", 5012.7e6, "SKYD")],
                 price=6.2, diluted=1125e6, ticker="SKYD")
    assert c.get("market_cap").status != "OK" or "cover" not in c.get("market_cap").note


def test_own_capex_lines_of_one_report_are_added_and_accruals_left_out():
    # NEE has no standard capex tag: its own lines (FPL + other) are added; "incurred but not yet paid" is not capex
    data = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"end": "2026-09-30", "val": 1e9, "form": "10-Q", "filed": "2026-10-28", "accn": "a1"}]}}}}}
    p = parse(INSTANCE)
    supp = {"filings": [{"accn": "a1", "form": "10-Q", "filed": "2026-10-28", **p}]}
    f = extract(merge(data, supp), "2026-11-22", "0000000001")
    ytd = [x for x in f.periods["capex"] if x.end == "2026-09-30"]
    assert ytd and ytd[0].val == pytest.approx(6.5e9) and ytd[0].how == "parts"
    assert "IncurredButNotYetPaid" not in ytd[0].tag


def _registry(tmp_path, monkeypatch, cik, events):
    import json
    from src.financials import splits

    path = tmp_path / "splits.json"
    path.write_text(json.dumps({"version": 1, "complete": True, "by_cik": {cik: {
        "ticker": "", "ipo_date": None, "discrepancies": [],
        "events": [dict(e, event_type="split", source="yahoo+xbrl") for e in events]}}}), encoding="utf-8")
    monkeypatch.setenv("FEDERALES_SPLITS_PATH", str(path))
    splits.clear_cache()


def test_cover_shares_follow_a_split_after_the_report(tmp_path, monkeypatch):
    # SENEA at 2026-12-08: cover of the 10-Q filed 2026-11-04 (6.0 M class A + 0.8 M class B), 5:1 split effective
    # 2026-11-17, price already post-split. Before the fix the capitalization was a fifth of the real one.
    _registry(tmp_path, monkeypatch, "0000000001", [{"effective_date": "2026-11-17", "ratio": 5.0}])
    data = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"end": "2026-09-27", "val": 1e9, "form": "10-Q", "filed": "2026-11-04", "accn": "a1"}]}}}}}
    supp = {"filings": [{"accn": "a1", "form": "10-Q", "filed": "2026-11-04", "standard": [], "custom": [], "cover": [
        {"member": "us-gaap:CommonClassAMember", "shares": 6.0e6, "date": "2026-10-31", "symbol": "SENEA"},
        {"member": "us-gaap:CommonClassBMember", "shares": 0.8e6, "date": "2026-10-31", "symbol": "SENEB"}]}]}
    after = extract(merge(data, supp), "2026-12-08", "0000000001")
    c = Company(after, {"price": 36.64, "class_prices": {"SENEB": 36.42}, "classes_included": ["SENEA"]}, "SENEA", "2026-12-08")
    assert c.get("market_cap").value == pytest.approx(30.0e6 * 36.64 + 4.0e6 * 36.42)
    assert [x["shares_raw"] for x in after.cover_classes] == [6.0e6, 0.8e6]
    # the day before the split the cover is already in the basis of the cutoff
    before = extract(merge(data, supp), "2026-11-16", "0000000001")
    assert [x["shares"] for x in before.cover_classes] == [6.0e6, 0.8e6]
    from src.financials import splits
    splits.clear_cache()
