"""Form 4 parsing (open-market purchases and discretionary sales) and revenue by segment from XBRL."""
from src.deep import insiders, segments

FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
 <reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
  <reportingOwnerRelationship><isDirector>0</isDirector><isOfficer>1</isOfficer><officerTitle>CFO</officerTitle></reportingOwnerRelationship>
 </reportingOwner>
 <aff10b5One>0</aff10b5One>
 <nonDerivativeTable>
  <nonDerivativeTransaction><transactionDate><value>2026-05-01</value></transactionDate>
   <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
   <transactionAmounts><transactionShares><value>100</value><footnoteId id="F1"/></transactionShares>
    <transactionPricePerShare><value>50</value></transactionPricePerShare></transactionAmounts></nonDerivativeTransaction>
  <nonDerivativeTransaction><transactionDate><value>2026-05-02</value></transactionDate>
   <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
   <transactionAmounts><transactionShares><value>10</value></transactionShares>
    <transactionPricePerShare><value>50</value></transactionPricePerShare></transactionAmounts></nonDerivativeTransaction>
  <nonDerivativeTransaction><transactionDate><value>2026-05-03</value></transactionDate>
   <transactionCoding><transactionCode>F</transactionCode></transactionCoding>
   <transactionAmounts><transactionShares><value>7</value></transactionShares>
    <transactionPricePerShare><value>50</value></transactionPricePerShare></transactionAmounts></nonDerivativeTransaction>
 </nonDerivativeTable>
 <footnotes><footnote id="F1">Sold under a Rule 10b5-1 trading plan adopted on March 1, 2026.</footnote></footnotes>
</ownershipDocument>"""


def test_form4_keeps_open_market_trades_and_spots_the_plan():
    tx = insiders.parse_form4(FORM4)
    assert [(t["code"], t["value"], t["planned"]) for t in tx] == [("S", 5000.0, True), ("S", 500.0, False)]
    assert tx[0]["title"] == "CFO"


XBRL = b"""<?xml version="1.0"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
 xmlns:us-gaap="http://fasb.org/us-gaap/2025" xmlns:x="http://x.com">
 <xbrli:context id="a"><xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="srt:ConsolidationItemsAxis">us-gaap:OperatingSegmentsMember</xbrldi:explicitMember>
   <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">x:HokaBrandMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
 <xbrli:context id="b"><xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">x:HokaBrandMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2025-07-01</xbrli:startDate><xbrli:endDate>2025-09-30</xbrli:endDate></xbrli:period></xbrli:context>
 <xbrli:context id="c"><xbrli:entity><xbrli:segment>
   <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">x:UggBrandMember</xbrldi:explicitMember>
  </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
 <us-gaap:Revenues contextRef="a" unitRef="usd">110</us-gaap:Revenues>
 <us-gaap:Revenues contextRef="b" unitRef="usd">100</us-gaap:Revenues>
 <us-gaap:Revenues contextRef="c" unitRef="usd">90</us-gaap:Revenues>
</xbrli:xbrl>"""


def test_segment_growth_within_one_report():
    rows = {r["label"]: r for r in segments.parse(XBRL, ["Revenues"], ["StatementBusinessSegmentsAxis"])}
    assert rows["Hoka Brand"]["value"] == 110 and rows["Hoka Brand"]["prior"] == 100
    assert abs(rows["Hoka Brand"]["share"] - 110 / 200) < 1e-9
    assert rows["Ugg Brand"]["prior"] is None


def test_partial_form4_and_passive_filings_are_not_open_market_activity(monkeypatch):
    from src.deep import insiders

    rows = [{"filingDate": "2026-01-02", "form": f} for f in ("4", "SC 13D", "SCHEDULE 13D/A", "SC 13G")]
    rows.append({"filingDate": "2026-01-03", "form": "SC 13D"})
    monkeypatch.setattr(insiders, "filings", lambda *a, **k: rows)
    monkeypatch.setattr(insiders, "_form4_raw", lambda *a: None)
    signals = {s.name: s.value for s in insiders.signals("1", "2026-01-02", False)}
    assert signals == {"insider_net_open_market": None, "activist_13d": 2}


def test_news_after_the_cutoff_and_repeated_headlines_are_dropped(tmp_path, monkeypatch):
    import json
    from datetime import date, datetime

    from src.deep import news

    monkeypatch.setattr(news, "cache_dir", lambda: tmp_path)
    ts = lambda d: int(datetime.fromisoformat(d + "T12:00:00").timestamp())
    rows = [{"datetime": ts("2026-11-30"), "headline": "After the cutoff", "source": "x"},
            {"datetime": ts("2026-10-01"), "headline": "Hoka sales slow", "source": "x"},
            {"datetime": ts("2026-09-01"), "headline": "HOKA SALES SLOW", "source": "y"},
            {"datetime": ts("2026-08-01"), "headline": "New CEO named", "source": "z"}]
    monkeypatch.setattr(news, "_month", lambda t, a, b, k, o: [r for r in rows if a <= date.fromtimestamp(r["datetime"]).isoformat() <= b]
                        or ([r for r in rows if date.fromtimestamp(r["datetime"]).isoformat() > "2026-11-22"] if b == "2026-11-22" else []))
    got = news.headlines("DECK", "2026-11-22", online=False)
    assert [(h["id"], h["headline"]) for h in got] == [("N1", "Hoka sales slow"), ("N2", "New CEO named")]
    assert news.check({"themes": [{"tone": "negativo", "headlines": ["N1", "N9"]}]}, {"N1", "N2"})


def test_ex99_from_index_html_picks_official_type_without_ex99_in_filename():
    from src.deep import collect
    html = """<table>
      <tr><td>2</td><td>EX-99.1</td><td><a href="/Archives/edgar/data/1045810/000104581026000088/q3fy27pr.htm">q3fy27pr.htm</a></td><td>EX-99.1</td></tr>
      <tr><td>3</td><td>EX-99.2</td><td><a href="/Archives/edgar/data/1045810/000104581026000088/q3fy27cfocommentary.htm">q3fy27cfocommentary.htm</a></td><td>EX-99.2</td></tr>
    </table>"""
    assert collect._ex99_from_index_html(html) == "q3fy27pr.htm"


def test_segments_detects_hierarchy_and_uses_total_revenue_as_denominator():
    xml = b"""<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
        xmlns:us-gaap="http://fasb.org/us-gaap/2025" xmlns:srt="http://fasb.org/srt/2025">
      <context id="tot"><period><startDate>2026-04-27</startDate><endDate>2026-07-26</endDate></period></context>
      <context id="dc"><entity><segment><xbrldi:explicitMember dimension="srt:ProductOrServiceAxis">co:DataCenterMember</xbrldi:explicitMember></segment></entity>
        <period><startDate>2026-04-27</startDate><endDate>2026-07-26</endDate></period></context>
      <context id="hs"><entity><segment><xbrldi:explicitMember dimension="srt:ProductOrServiceAxis">co:HyperscaleMember</xbrldi:explicitMember></segment></entity>
        <period><startDate>2026-04-27</startDate><endDate>2026-07-26</endDate></period></context>
      <context id="ai"><entity><segment><xbrldi:explicitMember dimension="srt:ProductOrServiceAxis">co:AICloudsMember</xbrldi:explicitMember></segment></entity>
        <period><startDate>2026-04-27</startDate><endDate>2026-07-26</endDate></period></context>
      <context id="ed"><entity><segment><xbrldi:explicitMember dimension="srt:ProductOrServiceAxis">co:EdgeMember</xbrldi:explicitMember></segment></entity>
        <period><startDate>2026-04-27</startDate><endDate>2026-07-26</endDate></period></context>
      <us-gaap:Revenues contextRef="tot" unitRef="usd">1000</us-gaap:Revenues>
      <us-gaap:Revenues contextRef="dc" unitRef="usd">900</us-gaap:Revenues>
      <us-gaap:Revenues contextRef="hs" unitRef="usd">500</us-gaap:Revenues>
      <us-gaap:Revenues contextRef="ai" unitRef="usd">400</us-gaap:Revenues>
      <us-gaap:Revenues contextRef="ed" unitRef="usd">100</us-gaap:Revenues>
    </xbrl>"""
    rows = {r["label"]: r for r in segments.parse(xml, ["Revenues"], ["ProductOrServiceAxis"])}
    assert round(rows["Data Center"]["share"], 2) == 0.90 and rows["Data Center"]["parent"] is None
    assert round(rows["Hyperscale"]["share"], 2) == 0.50 and rows["Hyperscale"]["parent"] == "Data Center"
    assert round(rows["AIClouds"]["share"], 2) == 0.40 and rows["AIClouds"]["parent"] == "Data Center"
    assert round(rows["Edge"]["share"], 2) == 0.10 and rows["Edge"]["parent"] is None


def test_customer_concentration_discards_regions_and_aggregates():
    from src.deep import capital
    xml = b"""<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
        xmlns:us-gaap="http://fasb.org/us-gaap/2025" xmlns:srt="http://fasb.org/srt/2025">
      <context id="geo_agg"><entity><segment>
        <xbrldi:explicitMember dimension="srt:MajorCustomersAxis">co:UnitedStatesAndEuropeBasedEndCustomersMember</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="srt:StatementGeographicalAxis">country:TW</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByBenchmarkAxis">us-gaap:SalesRevenueNetMember</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByTypeAxis">us-gaap:CustomerConcentrationRiskMember</xbrldi:explicitMember>
      </segment></entity><period><endDate>2026-01-25</endDate></period></context>
      <context id="nonus"><entity><segment>
        <xbrldi:explicitMember dimension="srt:StatementGeographicalAxis">co:NonUsMember</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByBenchmarkAxis">us-gaap:SalesRevenueNetMember</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByTypeAxis">us-gaap:CustomerConcentrationRiskMember</xbrldi:explicitMember>
      </segment></entity><period><endDate>2026-01-25</endDate></period></context>
      <context id="c1"><entity><segment>
        <xbrldi:explicitMember dimension="srt:MajorCustomersAxis">co:CustomerOneMember</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByBenchmarkAxis">us-gaap:SalesRevenueNetMember</xbrldi:explicitMember>
        <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByTypeAxis">us-gaap:CustomerConcentrationRiskMember</xbrldi:explicitMember>
      </segment></entity><period><endDate>2026-01-25</endDate></period></context>
      <us-gaap:ConcentrationRiskPercentage1 contextRef="geo_agg">0.76</us-gaap:ConcentrationRiskPercentage1>
      <us-gaap:ConcentrationRiskPercentage1 contextRef="nonus">0.31</us-gaap:ConcentrationRiskPercentage1>
      <us-gaap:ConcentrationRiskPercentage1 contextRef="c1">0.22</us-gaap:ConcentrationRiskPercentage1>
    </xbrl>"""
    rows = capital.concentration(xml)
    assert len(rows) == 1 and rows[0]["customer"] == "Customer One" and rows[0]["share"] == 0.22


def test_split_factor_and_quarterly_buybacks():
    from src.deep import capital
    facts = {
        "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [
            {"start": "2024-01-29", "end": "2024-04-28", "filed": "2024-05-29", "val": 2489e6},
            {"start": "2024-01-29", "end": "2024-04-28", "filed": "2025-05-28", "val": 24890e6},
            {"start": "2025-01-27", "end": "2025-04-27", "filed": "2025-05-28", "val": 24611e6},
        ]}},
        "PaymentsForRepurchaseOfCommonStock": {"units": {"USD": [
            {"start": "2025-01-27", "end": "2025-04-27", "filed": "2025-05-28", "val": 100.0},
            {"start": "2025-01-27", "end": "2025-07-27", "filed": "2025-08-27", "val": 250.0},
            {"start": "2025-01-27", "end": "2025-10-26", "filed": "2025-11-19", "val": 450.0},
            {"start": "2025-01-27", "end": "2026-01-25", "filed": "2026-02-25", "val": 700.0},
        ]}},
    }
    assert capital._split_factor(facts, "2024-05-29", "2026-11-22") == 10.0
    assert capital._split_factor(facts, "2025-05-28", "2026-11-22") == 1.0
    qb = dict(capital.quarterly_buybacks(facts, "2026-11-22"))
    assert qb == {"2025-04-27": 100.0, "2025-07-27": 150.0, "2025-10-26": 200.0, "2026-01-25": 250.0}

