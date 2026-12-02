"""Tests for the registry integrations.

These must be hermetic — no network. The behaviour worth pinning is the judgement calls:
which filings are audited, when a name is a confident match, and what happens when a
registry has no key.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("EVIDENCE_ADMIN_KEY", "test-key")

from app import registries as R  # noqa: E402

FAKE_TICKERS = [
    {"cik_str": 18230, "ticker": "CAT", "title": "CATERPILLAR INC"},
    {"cik_str": 72971, "ticker": "WFC", "title": "WELLS FARGO & COMPANY/MN"},
    {"cik_str": 99999, "ticker": "ZZZ", "title": "CATERPILLAR RENTAL LLC"},
]


def test_a_name_must_match_on_every_significant_token(monkeypatch):
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    match = R.find_cik("Caterpillar Inc.")
    assert match["cik_str"] == 18230  # not the rental subsidiary


def test_a_partial_name_does_not_match(monkeypatch):
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    assert R.find_cik("Caterpillar Rental Holdings International") is None


def test_an_unknown_company_does_not_match(monkeypatch):
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    assert R.find_cik("Arva AI") is None


def test_annual_reports_are_audited_and_quarterly_ones_are_not(monkeypatch):
    monkeypatch.setattr(R, "annual_report_excerpts", lambda url: None)
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    monkeypatch.setattr(R, "_submissions", lambda cik: {"name": "CATERPILLAR INC", "filings": {"recent": {
        "form": ["10-Q", "10-K"],
        "accessionNumber": ["0000018230-26-000057", "0000018230-26-000001"],
        "primaryDocument": ["cat-q3.htm", "cat-10k.htm"],
        "filingDate": ["2026-11-04", "2026-02-14"],
    }}})
    docs, why = R.filing_documents("Caterpillar Inc.")
    assert why is None
    kinds = {d["kind"] for d in docs}
    assert "audited_accounts" in kinds
    # The 10-K must be the audited one, and it must be preferred
    tenk = [d for d in docs if "10-K" in d["title"]][0]
    assert tenk["kind"] == "audited_accounts"
    assert "auditor's opinion" in tenk["body"]
    tenq = [d for d in docs if "10-Q" in d["title"]]
    if tenq:
        assert tenq[0]["kind"] == "financial_statements"
        assert "unaudited" in tenq[0]["body"]


def test_filing_documents_are_not_marked_derived(monkeypatch):
    monkeypatch.setattr(R, "annual_report_excerpts", lambda url: None)
    """A filing index points at the real document, so it is not a computed view."""
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    monkeypatch.setattr(R, "_submissions", lambda cik: {"name": "CATERPILLAR INC", "filings": {"recent": {
        "form": ["10-K"], "accessionNumber": ["0000018230-26-000001"],
        "primaryDocument": ["cat-10k.htm"], "filingDate": ["2026-02-14"]}}})
    docs, _ = R.filing_documents("Caterpillar Inc.")
    assert docs[0]["derived"] is False
    assert docs[0]["url"].startswith("https://www.sec.gov/Archives/")


def test_xbrl_extract_is_marked_derived(monkeypatch):
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    fake = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [
        {"val": 67589000000, "end": "2025-12-31", "form": "10-K", "fp": "FY", "filed": "2026-02-14"}]}}}}}
    monkeypatch.setattr(R.httpx, "get", lambda url, **k: type("R", (), {
        "status_code": 200, "json": staticmethod(lambda: fake)})())
    docs, why = R.financial_document("Caterpillar Inc.")
    assert why is None
    assert docs[0]["derived"] is True
    assert docs[0]["kind"] == "financial_statements"
    assert "67,589,000,000" in docs[0]["body"]


def test_non_us_jurisdiction_skips_edgar(monkeypatch):
    called = []
    monkeypatch.setattr(R, "entity_document", lambda n: (called.append(n), ([], None))[1])
    monkeypatch.setattr(R, "financial_document", lambda n: (called.append(n), ([], None))[1])
    monkeypatch.setattr(R, "filing_documents", lambda n: (called.append(n), ([], None))[1])
    R.primary_sources({"legal_name": "Brightwater Facilities Ltd", "jurisdiction": "GB"})
    assert called == []


def test_companies_house_without_a_key_reports_the_missing_key(monkeypatch):
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    docs, why = R.ch_documents("Brightwater Facilities Ltd")
    assert docs == []
    assert "COMPANIES_HOUSE_API_KEY" in why


def test_companies_house_builds_register_psc_and_accounts_documents(monkeypatch):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "test-key")

    def fake_get(url, **params):
        if "search" in url:
            return {"items": [{"company_number": "08821407", "title": "BRIGHTWATER FACILITIES LTD"}]}
        if "persons-with-significant-control" in url:
            return {"items": [{"name": "Margaret Ellison",
                               "natures_of_control": ["ownership-of-shares-75-to-100-percent"],
                               "notified_on": "2024-01-15"}]}
        if "filing-history" in url:
            return {"items": [{"category": "accounts", "date": "2026-03-01",
                               "type": "AA", "description": "made up to 2025-12-31"}]}
        return {"company_name": "BRIGHTWATER FACILITIES LTD", "company_status": "active",
                "type": "ltd", "date_of_creation": "2014-05-02",
                "accounts": {"last_accounts": {"made_up_to": "2025-12-31"}},
                "sic_codes": ["43220"]}

    monkeypatch.setattr(R, "_ch_get", fake_get)
    docs, why = R.ch_documents("Brightwater Facilities Ltd")
    assert why is None
    kinds = {d["kind"] for d in docs}
    assert kinds == {"registry_extract", "ownership_filing", "audited_accounts"}
    assert all(d["url"].startswith("https://find-and-update.company-information.service.gov.uk")
               for d in docs)
    assert all(d["derived"] is True for d in docs)


def test_companies_house_skipped_for_non_uk(monkeypatch):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "test-key")
    monkeypatch.setattr(R, "entity_document", lambda n: ([], "nope"))
    monkeypatch.setattr(R, "financial_document", lambda n: ([], "nope"))
    monkeypatch.setattr(R, "filing_documents", lambda n: ([], "nope"))
    called = []
    monkeypatch.setattr(R, "ch_documents", lambda n: (called.append(n), ([], None))[1])
    R.primary_sources({"legal_name": "Caterpillar Inc.", "jurisdiction": "US"})
    assert called == []


def test_companies_house_host_follows_the_environment(monkeypatch):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.delenv("COMPANIES_HOUSE_ENV", raising=False)
    assert R.ch_base() == R.CH_BASE_LIVE
    monkeypatch.setenv("COMPANIES_HOUSE_ENV", "sandbox")
    assert R.ch_env() == "sandbox"
    assert R.ch_base() == R.CH_BASE_SANDBOX


def test_an_empty_sandbox_says_so_instead_of_claiming_no_match(monkeypatch):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.setenv("COMPANIES_HOUSE_ENV", "sandbox")
    monkeypatch.setattr(R, "_ch_get", lambda path, **kw: {"items": []})
    docs, why = R.ch_documents("Greggs plc")
    assert docs == []
    assert "sandbox" in why.lower()
    assert "Live key" in why


def test_registry_availability_is_reported(monkeypatch):
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    monkeypatch.delenv("NZBN_API_KEY", raising=False)
    out = R.primary_sources({"legal_name": "Nobody Ltd", "jurisdiction": "GB"})
    assert out["available"]["edgar"] is True
    assert out["available"]["companies_house"] is False
    assert out["available"]["nzbn"] == {"api": False, "public_register": True}


def test_nz_uses_the_api_when_keyed(monkeypatch):
    monkeypatch.setenv("NZBN_API_KEY", "test-key")
    captured = {}

    def fake_get(url, **kw):
        captured["url"] = url
        captured["params"] = kw.get("params")
        captured["headers"] = kw.get("headers")
        body = {"totalResults": 1, "items": [{
            "nzbn": "9429051015664", "entityName": "SCCL NEW ZEALAND LIMITED",
            "entityTypeCode": "LTD", "entityTypeDescription": "NZ Limited Company",
            "entityStatusCode": "REGISTERED", "entityStatusDescription": "Registered",
            "registrationDate": "2023-01-05T00:00:00Z", "tradingNames": ["Southern Cross Cable Network"]}]}
        return type("R", (), {"status_code": 200, "json": staticmethod(lambda: body)})()

    monkeypatch.setattr(R.httpx, "get", fake_get)
    docs, why = R.nz_documents("Southern Cross Cable Network")
    assert why is None
    assert captured["url"] == R.NZBN_SEARCH
    assert captured["headers"]["Ocp-Apim-Subscription-Key"] == "test-key"
    assert captured["params"]["search-term"] == "Southern Cross Cable Network"
    assert docs[0]["method"] == "nzbn-api"
    assert "9429051015664" in docs[0]["body"]


def test_nz_falls_back_to_the_public_register_without_a_key(monkeypatch):
    monkeypatch.delenv("NZBN_API_KEY", raising=False)
    html = ('<a class="link" href="javascript:viewCompanyDetails(\'8552867\');">'
            '<span class="entityName">SCCL NEW ZEALAND LIMITED</span> '
            '<span class="entityInfo">(8552867) (NZBN: 9429051015664) Registered '
            '<span class="entityType">NZ Limited Company</span></span></a>')
    monkeypatch.setattr(R.httpx, "get", lambda url, **kw: type("R", (), {
        "status_code": 200, "text": html})())
    docs, why = R.nz_documents("Southern Cross Cable Network")
    assert why is None
    assert docs[0]["method"] == "public-register-html"
    assert docs[0]["kind"] == "registry_extract"
    assert "8552867" in docs[0]["title"]
    assert "9429051015664" in docs[0]["body"]
    assert "Registered" in docs[0]["body"]


def test_nz_register_search_shortens_an_over_specific_query(monkeypatch):
    """The register rejects 'Southern Cross Cable Network' but matches 'southern cross cable'."""
    monkeypatch.delenv("NZBN_API_KEY", raising=False)
    seen = []

    def fake_get(url, **kw):
        q = kw["params"]["q"]
        seen.append(q)
        if q == "Southern Cross Cable Network":
            return type("R", (), {"status_code": 200, "text": "<html>No results</html>"})()
        return type("R", (), {"status_code": 200, "text": (
            '<span class="entityName">SCCL NEW ZEALAND LIMITED</span> '
            '<span class="entityInfo">(8552867) (NZBN: 9429051015664) Registered '
            '<span class="entityType">NZ Limited Company</span></span>')})()

    monkeypatch.setattr(R.httpx, "get", fake_get)
    docs, why = R.nz_documents("Southern Cross Cable Network")
    assert why is None
    assert seen[0] == "Southern Cross Cable Network"
    assert len(seen) > 1  # it retried with a shorter term
    assert docs


def test_nz_register_prefers_a_registered_entity_over_a_removed_one(monkeypatch):
    monkeypatch.delenv("NZBN_API_KEY", raising=False)
    html = ('<span class="entityName">SOUTHERN CROSS REMOVED CO</span> '
            '<span class="entityInfo">(111111) (NZBN: 9429000000001) Removed '
            '<span class="entityType">NZ Limited Company</span></span>'
            '<span class="entityName">SOUTHERN CROSS CABLE NETWORK LIMITED</span> '
            '<span class="entityInfo">(8552867) (NZBN: 9429051015664) Registered '
            '<span class="entityType">NZ Limited Company</span></span>')
    monkeypatch.setattr(R.httpx, "get", lambda url, **kw: type("R", (), {
        "status_code": 200, "text": html})())
    docs, _ = R.nz_documents("Southern Cross Cable Network")
    assert "8552867" in docs[0]["title"]


def test_nz_public_register_parse_failure_is_reported(monkeypatch):
    monkeypatch.delenv("NZBN_API_KEY", raising=False)
    monkeypatch.setattr(R.httpx, "get", lambda url, **kw: type("R", (), {
        "status_code": 200, "text": "<html>no results here</html>"})())
    docs, why = R.nz_documents("Nonexistent Company")
    assert docs == []
    assert "public register" in why


def test_nz_jurisdiction_routes_to_nz_registry(monkeypatch):
    monkeypatch.setattr(R, "nz_documents", lambda n: ([{"kind": "registry_extract", "title": "t",
                                                        "url": "u", "body": "b", "derived": True}], None))
    out = R.primary_sources({"legal_name": "Southern Cross Cable Network", "jurisdiction": "NZ"})
    assert [d["kind"] for d in out["documents"]] == ["registry_extract"]
    assert out["available"]["nzbn"]["public_register"] is True


ANNUAL_REPORT = """<html><body>
<p>Report of Independent Registered Public Accounting Firm</p><p>90</p>
<p>Opinion on the Financial Statements</p>
<p>We have audited the balance sheets. In our opinion, the financial statements present fairly.</p>
<p>Basis for Opinion</p><p>These are the responsibility of management.</p>
<p>We were in compliance with all debt covenants.</p>
</body></html>"""


def _page(text):
    return lambda url, **kw: type("R", (), {"status_code": 200, "text": text})()


def test_annual_report_excerpts_quote_the_opinion_and_mentions(monkeypatch):
    monkeypatch.setattr(R.httpx, "get", _page(ANNUAL_REPORT))
    out = R.annual_report_excerpts("u")
    assert "present fairly" in out
    assert "responsibility of management" not in out
    assert "compliance with all debt covenants" in out
    assert "going concern" not in out


def test_an_unlocated_opinion_yields_no_excerpts(monkeypatch):
    monkeypatch.setattr(R.httpx, "get", _page("<p>Nothing about an audit here.</p>"))
    assert R.annual_report_excerpts("u") is None


def test_xbrl_extract_carries_the_prior_year_and_margins(monkeypatch):
    def series(a, b):
        return {"units": {"USD": [
            {"start": f"{y - 1}-07-01", "end": f"{y}-06-30", "val": v, "form": "10-K",
             "fp": "FY", "filed": f"{y}-07-30"} for y, v in ((2025, a), (2026, b))]}}
    facts = {"facts": {"us-gaap": {"Revenues": series(100, 200), "NetIncomeLoss": series(10, 50)}}}
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    monkeypatch.setattr(R.httpx, "get", lambda url, **kw: type(
        "R", (), {"status_code": 200, "json": lambda self: facts})())
    body = R.financial_document("Caterpillar Inc")[0][0]["body"]
    assert "revenue, prior year: USD 100 for period ending 2025-06-30" in body
    assert "net_margin: 25.0%" in body
    assert "net_margin, prior year: 10.0%" in body


def test_a_retired_xbrl_tag_does_not_beat_a_current_one(monkeypatch):
    def tag(year, val):
        return {"units": {"USD": [{"start": f"{year}-01-01", "end": f"{year}-12-31", "val": val,
                                   "form": "10-K", "fp": "FY", "filed": f"{year + 1}-02-01"}]}}
    facts = {"facts": {"us-gaap": {"NetIncomeLoss": tag(2010, 1), "ProfitLoss": tag(2025, 2)}}}
    monkeypatch.setattr(R, "tickers", lambda: FAKE_TICKERS)
    monkeypatch.setattr(R.httpx, "get", lambda url, **kw: type(
        "R", (), {"status_code": 200, "json": lambda self: facts})())
    body = R.financial_document("Caterpillar Inc")[0][0]["body"]
    assert "net_income: USD 2 for period ending 2025-12-31" in body
    assert "2010" not in body
