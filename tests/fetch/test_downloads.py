"""Downloads that feed the extraction: what is kept when a source fails, is damaged or only partly answers."""
import io
import json
import urllib.error
import zipfile

import pandas as pd
import pytest

from src.fetch import sec_http, sec_statements, sec_xbrl
from src.fetch import splits as fetch_splits
from src.screening.config.settings import settings


def _yahoo_rows(rows):
    return pd.DataFrame(rows, columns=["ticker", "first_trade_date", "last_trade_date", "split_date", "ratio"])


def test_cached_yahoo_splits_are_topped_up_even_when_new_tickers_appear(tmp_path, monkeypatch):
    # NVDA cached through 2024-05-31; a new listing (NEWCO) appears in the universe. Before the fix the download of
    # NEWCO skipped the top-up, so NVDA's 10:1 split of 2024-06-10 never reached the registry.
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path)
    _yahoo_rows([("NVDA", "2009-01-02", "2024-05-31", "2021-07-20", 4.0),
                 ("OLDCO", "2009-01-02", "2019-03-01", "", 0.0)]).to_parquet(tmp_path / "splits_yahoo.parquet", index=False)
    calls = []

    def fake_download(symbols, start, chunk=100):
        calls.append((sorted(symbols), start))
        rows = []
        for s in symbols:
            if s == "NVDA":
                rows.append((s, start, "2024-06-28", "2024-06-10", 10.0))
            elif s == "NEWCO":
                rows.append((s, "2024-06-03", "2024-06-28", "", 0.0))
        return _yahoo_rows(rows)

    monkeypatch.setattr(fetch_splits, "_download_yahoo_splits", fake_download)
    out = fetch_splits.load_yahoo_map(["NVDA", "NEWCO", "OLDCO"], cutoff="2024-06-28", online=True)
    assert (["NEWCO"], fetch_splits.YAHOO_START) in calls
    assert (["NVDA"], "2024-05-17") in calls            # 14 days before NVDA's last cached session; OLDCO is too old
    assert out["NVDA"]["splits"] == [("2021-07-20", 4.0), ("2024-06-10", 10.0)]
    assert out["NVDA"]["first_trade_date"] == "2009-01-02"
    # a second run the same day downloads nothing
    calls.clear()
    fetch_splits.load_yahoo_map(["NVDA", "NEWCO", "OLDCO"], cutoff="2024-06-28", online=True)
    assert calls == []


def test_a_company_whose_split_scan_failed_falls_back_to_the_sec_only_discovery(tmp_path, monkeypatch):
    from src.financials import splits

    path = tmp_path / "splits.json"
    path.write_text(json.dumps({"version": 1, "complete": True, "by_cik": {},
                                "scan_failures": {"0000000002": "KeyError: 'end'"}}), encoding="utf-8")
    monkeypatch.setenv("FEDERALES_SPLITS_PATH", str(path))
    splits.clear_cache()
    try:
        assert splits.entry_for("0000000001") == {"events": [], "ipo_date": None, "discrepancies": []}
        assert splits.entry_for("0000000002") is None    # not "no splits": unknown
    finally:
        splits.clear_cache()


def test_scan_errors_are_returned_not_hidden(monkeypatch):
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("CIK0000000002.json", "{not json")
    monkeypatch.setitem(fetch_splits._WORKER, "zip", zipfile.ZipFile(io.BytesIO(zbuf.getvalue())))
    monkeypatch.setitem(fetch_splits._WORKER, "split_tags", [])
    monkeypatch.setitem(fetch_splits._WORKER, "share_tags", [])
    [(cik, rec)] = fetch_splits._scan_chunk(([("CIK0000000002.json", "0000000002", "", None, None, [])], ""))
    assert cik == "0000000002" and isinstance(rec, str) and "JSONDecodeError" in rec


SUMMARY = b"""<FilingSummary><MyReports>
<Report><MenuCategory>Statements</MenuCategory><HtmlFileName>R2.htm</HtmlFileName></Report>
<Report><MenuCategory>Statements</MenuCategory><HtmlFileName>R4.htm</HtmlFileName></Report>
</MyReports></FilingSummary>"""
PAGE = b"""<table><tr><th>Consolidated Balance Sheets - USD ($) $ in Millions</th><th>Dec. 31, 2025</th></tr>
<tr><td>Total assets</td><td>1,234</td></tr></table>"""


def test_statements_of_a_10k_are_cached_only_when_every_page_arrived(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path)
    pages = {"FilingSummary.xml": SUMMARY, "R2.htm": PAGE, "R4.htm": None}   # R4 fails (after the retries)
    monkeypatch.setattr(sec_statements, "fetch_sec_bytes", lambda url: pages[url.rsplit("/", 1)[-1]])
    out = sec_statements.fetch("1", "0000000001-26-000001")
    assert len(out["statements"]) == 1
    assert sec_statements.load("0000000001-26-000001") is None         # retried next time, never frozen partial
    pages["R4.htm"] = PAGE
    out = sec_statements.fetch("1", "0000000001-26-000001")
    assert len(out["statements"]) == 2 and sec_statements.load("0000000001-26-000001") is not None
    assert out["statements"][0]["rows"] == [["Total assets", 1234.0]] and out["statements"][0]["scale"] == 1e6


def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("CIK0000000001.json", "{}")
    return buf.getvalue()


class _Resp(io.BytesIO):
    def __init__(self, body, headers, fail_after=None):
        super().__init__(body)
        self.headers = headers
        self._fail_after = fail_after

    def read(self, n=-1):
        if self._fail_after is not None and self.tell() >= self._fail_after:
            raise ConnectionResetError("connection lost")
        return super().read(n if self._fail_after is None else min(n, self._fail_after))


def test_a_damaged_companyfacts_zip_is_downloaded_again_and_a_failed_download_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sec_http, "user_agent", lambda: "Test test@example.com")
    monkeypatch.setattr(sec_http.LIMITER, "wait", lambda: None)
    dest = tmp_path / "companyfacts.zip"
    dest.write_bytes(b"PK\x03\x04 truncated")             # what an interrupted copy looks like
    good = _zip_bytes()
    seen = []

    def urlopen(req, timeout):
        seen.append(dict(req.header_items()))
        if "If-modified-since" in seen[-1]:
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, None)
        return _Resp(good, {"Content-Length": str(len(good))})

    monkeypatch.setattr(sec_http.urllib.request, "urlopen", urlopen)
    assert sec_http.download_if_newer("https://example.test/companyfacts.zip", dest) is True
    assert "If-modified-since" not in seen[0] and zipfile.ZipFile(dest).namelist() == ["CIK0000000001.json"]
    # with a readable copy the request is conditional again
    assert sec_http.download_if_newer("https://example.test/companyfacts.zip", dest) is False

    # a connection lost in the middle: the previous copy stays and no .part file is left behind
    monkeypatch.setattr(sec_http, "_readable", lambda p: p == dest and False)
    monkeypatch.setattr(sec_http.urllib.request, "urlopen",
                        lambda req, timeout: _Resp(good * 50, {"Content-Length": str(len(good) * 50)}, fail_after=10))
    with pytest.raises(ConnectionResetError):
        sec_http.download_if_newer("https://example.test/companyfacts.zip", dest)
    assert not (tmp_path / "companyfacts.zip.part").exists() and dest.read_bytes() == good


def test_a_context_without_dates_does_not_lose_the_whole_report():
    instance = b"""<?xml version="1.0" encoding="utf-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:us-gaap="http://fasb.org/us-gaap/2024">
  <xbrli:context id="f"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:forever/></xbrli:period></xbrli:context>
  <xbrli:context id="ytd"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-01-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <us-gaap:NetCashProvidedByUsedInOperatingActivities contextRef="f" unitRef="usd">1</us-gaap:NetCashProvidedByUsedInOperatingActivities>
  <us-gaap:NetCashProvidedByUsedInOperatingActivities contextRef="ytd" unitRef="usd">9000000000</us-gaap:NetCashProvidedByUsedInOperatingActivities>
</xbrli:xbrl>"""
    p = sec_xbrl.parse(instance)
    assert [(x["tag"], x["end"], x["val"]) for x in p["standard"]] == [
        ("NetCashProvidedByUsedInOperatingActivities", "2026-09-30", 9e9)]


def test_example_identity_is_rejected_before_fetching(monkeypatch):
    from src.fetch import sec_http
    import pytest
    monkeypatch.setattr(sec_http.settings, "SEC_USER_AGENT", "Nombre Apellido tu-email@ejemplo.com")
    with pytest.raises(RuntimeError):
        sec_http.user_agent()
