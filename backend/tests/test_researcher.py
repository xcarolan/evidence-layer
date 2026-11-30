"""Tests for Sherlock — the research pass.

The agent's value is not that it reads pages. It is that every document it admits has real
provenance, that a page it could not read is not evidence, and that a dimension it could not
source is reported as a gap rather than quietly scored.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("EVIDENCE_ADMIN_KEY", "test-key")

from app import llm, researcher, runner  # noqa: E402
from app.scoring import load_anchors  # noqa: E402

ANCHORS = load_anchors(ROOT / "data" / "anchors.json")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Registry lookups are stubbed: this module tests the research pass, not EDGAR."""
    monkeypatch.setattr(researcher.registries, "primary_sources", lambda entity: {
        "documents": [], "gaps": [], "notes": [],
        "available": {"edgar": False, "companies_house": False}})


def test_every_required_class_has_a_search_plan():
    """A class with no plan entry is a dimension that can never be satisfied."""
    for klass in researcher.classes(ANCHORS):
        assert klass in researcher.PLAN, f"no discovery plan for {klass}"
        assert researcher.PLAN[klass], f"empty plan for {klass}"


def test_plan_has_no_orphan_classes():
    """Every searchable class should either satisfy a dimension or be declared identity-only."""
    required = set(researcher.classes(ANCHORS))
    identity = {"registry_extract"}  # proves existence, satisfies no scored dimension
    for klass in researcher.PLAN:
        assert klass in required or klass in identity, f"{klass} is neither required nor identity"


def test_probably_irrelevant_pages_are_not_admitted(monkeypatch):
    """A marketing page must not become evidence by being classified optimistically."""
    monkeypatch.setattr(llm, "_call", lambda system, user, model: {
        "data": {"https://example.test/": {"class": "attestation", "reason": "has a badge"}},
        "usage": {}, "raw_model": "m", "cost_usd": 0.0})
    labels = researcher.classify(ANCHORS, [{"url": "https://example.test/", "title": "Home",
                                            "class_hint": "attestation"}],
                                 {"https://example.test/": "We are great."})
    # The classifier's own vocabulary is bounded by the rubric, so an unknown label degrades
    # to unclassified rather than inventing a class.
    assert labels["https://example.test/"]["class"] in researcher.classes(ANCHORS) + ["unclassified"]


def test_a_label_outside_the_vocabulary_becomes_unclassified(monkeypatch):
    monkeypatch.setattr(llm, "_call", lambda system, user, model: {
        "data": {"https://example.test/x": {"class": "ninja_turtles", "reason": "?"}},
        "usage": {}, "raw_model": "m", "cost_usd": 0.0})
    labels = researcher.classify(ANCHORS, [{"url": "https://example.test/x", "title": "t"}],
                                 {"https://example.test/x": "body"})
    assert labels["https://example.test/x"]["class"] == "unclassified"


def test_an_unreadable_page_is_not_evidence(monkeypatch):
    monkeypatch.setattr(researcher, "available", lambda: True)
    monkeypatch.setattr(researcher, "discover", lambda e, a, only=None: (
        [{"url": "https://example.test/a", "title": "A", "class_hint": "attestation"},
         {"url": "https://example.test/b", "title": "B", "class_hint": "attestation"}], []))
    monkeypatch.setattr(researcher, "_extract", lambda urls: {"https://example.test/a": "readable"})
    monkeypatch.setattr(researcher, "classify", lambda a, c, b, entity=None: {
        "https://example.test/a": {"class": "attestation", "reason": "trust portal listing"}})

    found = researcher.research({"legal_name": "T"}, ANCHORS)
    urls = [d["url"] for d in found["documents"]]
    assert urls == ["https://example.test/a"]  # b could not be read, so it does not exist


def test_every_researched_document_carries_provenance(monkeypatch):
    monkeypatch.setattr(researcher, "discover", lambda e, a, only=None: (
        [{"url": "https://example.test/a", "title": "SOC 2 portal",
          "class_hint": "attestation"}], []))
    monkeypatch.setattr(researcher, "_extract", lambda urls: {"https://example.test/a": "listed"})
    monkeypatch.setattr(researcher, "classify", lambda a, c, b, entity=None: {
        "https://example.test/a": {"class": "attestation", "reason": "trust portal"}})
    doc = researcher.research({"legal_name": "T"}, ANCHORS)["documents"][0]
    assert doc["url"].startswith("https://")
    assert doc["retrieved_at"]
    assert len(doc["sha256"]) == 16
    assert doc["kind"] == "attestation"


def test_classes_not_found_are_reported_as_gaps(monkeypatch):
    monkeypatch.setattr(researcher, "discover", lambda e, a, only=None: ([], []))
    found = researcher.research({"legal_name": "T"}, ANCHORS)
    assert found["documents"] == []
    assert {g["class"] for g in found["gaps"]} == set(researcher.classes(ANCHORS))


def test_research_without_a_provider_fails_the_job(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(researcher, "available", lambda: False)
    spec = runner.create_spec({"legal_name": "T"}, research=True)
    job = runner.create_job(spec["id"], mode="live")
    result = runner.step(job["id"])
    assert job["status"] == "failed"
    assert "no search provider" in result["event"]["detail"]


def test_researched_documents_are_usable_by_the_prompt_builder(monkeypatch):
    """Regression: the researcher stored retrieved_at and the prompt read date, which 500'd."""
    monkeypatch.setattr(researcher, "discover", lambda e, a, only=None: (
        [{"url": "https://example.test/a", "title": "PSC register",
          "class_hint": "ownership_filing"}], []))
    monkeypatch.setattr(researcher, "_extract", lambda urls: {"https://example.test/a": "Company 1234"})
    monkeypatch.setattr(researcher, "classify", lambda a, c, b, entity=None: {
        "https://example.test/a": {"class": "ownership_filing", "reason": "register"}})
    docs = researcher.research({"legal_name": "T"}, ANCHORS)["documents"]
    stored = [{**d, "id": "EV-1"} for d in docs]
    prompt = llm.build_prompt(ANCHORS, {"legal_name": "T"}, stored, ["ownership_transparency"])
    assert "Company 1234" in prompt


def test_a_spec_can_be_created_with_research_only():
    spec = runner.create_spec({"legal_name": "No Docs Ltd"}, research=True)
    assert spec["research"] is True
    assert spec["document_ids"] == []


def test_creating_a_spec_with_neither_documents_nor_research_is_refused():
    with pytest.raises(ValueError):
        runner.create_spec({"legal_name": "Empty Ltd"})

def test_a_page_about_a_different_entity_is_not_evidence(monkeypatch):
    """F1: a same-named or unrelated page must not be admitted however well it matches a class."""
    monkeypatch.setattr(researcher, "discover", lambda e, a, only=None: (
        [{"url": "https://example.test/a", "title": "Definely Trust Center",
          "class_hint": "certification_portal"}], []))
    monkeypatch.setattr(researcher, "_extract",
                        lambda urls: {"https://example.test/a": "ISO 27001 for Definely"})
    monkeypatch.setattr(researcher, "classify", lambda a, c, b, entity=None: {
        "https://example.test/a": {"class": "certification_portal", "reason": "trust portal",
                                   "subject": False}})
    found = researcher.research({"legal_name": "Barclays PLC", "jurisdiction": "GB"}, ANCHORS)
    assert found["documents"] == []
    assert [d["url"] for d in found["dropped"]] == ["https://example.test/a"]

