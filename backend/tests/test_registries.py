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


def test_registry_availability_is_reported(monkeypatch):
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    out = R.primary_sources({"legal_name": "Nobody Ltd", "jurisdiction": "GB"})
    assert out["available"] == {"edgar": True, "companies_house": False}
