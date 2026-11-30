"""Primary-source registries: SEC EDGAR (US) and Companies House (UK).

Web search finds commentary. Registries produce the documents that actually settle a
dimension: a filing, a register entry, a persons-with-significant-control return.

Two rules hold throughout:

  * Every document keeps the URL it came from. Anything derived (an XBRL summary, a filing
    index) is marked `derived: True` so a reviewer knows it is a computed view of a filing,
    not the filing itself.
  * A registry that cannot answer returns nothing and a reason. It never substitutes a
    search result for a register entry.

EDGAR needs no credentials. Companies House needs a free API key (COMPANIES_HOUSE_API_KEY);
without it the UK path reports itself unavailable rather than silently finding less.
"""

from __future__ import annotations

import os
import re
from datetime import date

import httpx

EDGAR_TICKERS = "https://www.sec.gov/files/company_tickers.json"
EDGAR_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
EDGAR_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
EDGAR_FILING = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
EDGAR_BROWSE = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type={form}"

CH_SEARCH = "https://api.company-information.service.gov.uk/search/companies"
CH_PROFILE = "https://api.company-information.service.gov.uk/company/{number}"
CH_PSC = "https://api.company-information.service.gov.uk/company/{number}/persons-with-significant-control"
CH_FILINGS = "https://api.company-information.service.gov.uk/company/{number}/filing-history"
CH_PUBLIC = "https://find-and-update.company-information.service.gov.uk/company/{number}"

_TICKERS: list[dict] | None = None

# XBRL concepts worth reading, in the order we prefer them.
CONCEPTS = {
    "revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                "RevenueFromContractWithCustomerIncludingAssessedTax"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "assets": ["Assets"],
    "equity": ["StockholdersEquity"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue"],
}


def _ua() -> dict:
    contact = os.getenv("EVIDENCE_CONTACT_EMAIL", "evidence-layer@example.com")
    return {"User-Agent": f"evidence-layer demo {contact}", "Accept-Encoding": "gzip, deflate"}


def _tokens(name: str) -> set[str]:
    n = re.sub(r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|llc|lp|plc|the)\b\.?", " ", name.lower())
    return {t for t in re.split(r"[^a-z0-9]+", n) if len(t) > 2}


# ── SEC EDGAR ────────────────────────────────────────────────────────────────────

def edgar_available() -> bool:
    return True


def tickers() -> list[dict]:
    global _TICKERS
    if _TICKERS is None:
        try:
            r = httpx.get(EDGAR_TICKERS, headers=_ua(), timeout=60)
            _TICKERS = list(r.json().values()) if r.status_code == 200 else []
        except Exception:
            _TICKERS = []
    return _TICKERS


def find_cik(name: str) -> dict | None:
    """Match a company name to an EDGAR filer. Requires a strong token overlap."""
    wanted = _tokens(name)
    if not wanted:
        return None
    best, best_score = None, 0.0
    for row in tickers():
        title = row.get("title", "")
        have = _tokens(title)
        if not have:
            continue
        overlap = len(wanted & have) / len(wanted)
        # Every significant token of the query must appear in the filer's name.
        if overlap < 1.0:
            continue
        score = overlap + (0.1 if abs(len(have) - len(wanted)) <= 1 else 0)
        if score > best_score:
            best, best_score = row, score
    return best


def _submissions(cik: int) -> dict:
    try:
        r = httpx.get(EDGAR_SUBMISSIONS.format(cik=f"{cik:010d}"), headers=_ua(), timeout=60)
        return r.json() if r.status_code == 200 else {}
    except Exception:
        return {}


def entity_document(name: str) -> tuple[list[dict], str | None]:
    """Registry identity from EDGAR: CIK, ticker, filer status."""
    match = find_cik(name)
    if not match:
        return [], "not found in SEC EDGAR company index (may be private or non-US)"
    cik = int(match["cik_str"])
    sub = _submissions(cik)
    if not sub:
        return [], "EDGAR submissions endpoint returned no data"
    body = (
        f"SEC EDGAR filer record.\nName: {sub.get('name', match['title'])}\n"
        f"Central Index Key (CIK): {cik:010d}\nTicker: {match.get('ticker', '')}\n"
        f"Entity type: {sub.get('entityType', 'unknown')}\nSIC: {sub.get('sic', '')} — {sub.get('sicDescription', '')}\n"
        f"State of incorporation: {sub.get('stateOfIncorporation', 'unknown')}\n"
        f"Former names: {', '.join(f.get('name', '') for f in sub.get('formerNames', [])[:3]) or 'none'}\n"
        f"Filings available: {len((sub.get('filings') or {}).get('recent', {}).get('form', []))} recent"
    )
    return [{
        "title": f"SEC EDGAR filer record — {sub.get('name', name)} (CIK {cik:010d})",
        "issuer": "SEC EDGAR",
        "date": date.today().isoformat(),
        "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}",
        "kind": "registry_extract",
        "derived": True,
        "body": body,
    }], None


def filing_documents(name: str) -> tuple[list[dict], str | None]:
    """The actual filing index for the most recent periodic reports.

    A 10-K contains audited financial statements; a 10-Q does not. Lumping them together
    would let an interim filing satisfy a dimension that requires an audit, so they carry
    different evidence classes and the annual report is preferred.
    """
    match = find_cik(name)
    if not match:
        return [], "no EDGAR filer matched"
    cik = int(match["cik_str"])
    sub = _submissions(cik)
    recent = (sub.get("filings") or {}).get("recent") or {}
    form_list = recent.get("form", [])
    accs = recent.get("accessionNumber", [])
    docs = recent.get("primaryDocument", [])
    dates = recent.get("filingDate", [])

    # Annual reports are audited; quarterly reports are not.
    priority = [("10-K", "audited_accounts", True), ("20-F", "audited_accounts", True),
                ("10-Q", "financial_statements", False)]
    out: list[dict] = []
    for form, kind, audited in priority:
        for form_i, acc, doc, filed in zip(form_list, accs, docs, dates):
            if form_i != form or not doc:
                continue
            acc_nodash = acc.replace("-", "")
            out.append({
                "title": f"SEC {form} filed {filed} — {match['title']}",
                "issuer": "SEC EDGAR",
                "date": filed,
                "url": EDGAR_FILING.format(cik=cik, acc=acc_nodash, doc=doc),
                "kind": kind,
                "derived": False,
                "body": (f"Periodic report on Form {form}, filed with the SEC on {filed}.\n"
                         f"Filer: {match['title']} (CIK {cik:010d}), ticker {match.get('ticker', '')}.\n"
                         f"Accession: {acc}\nPrimary document: {doc}\n"
                         f"Filing index: {EDGAR_BROWSE.format(cik=cik, form=form)}\n"
                         + ("A Form 10-K contains audited financial statements and the auditor's opinion. "
                            if audited else
                            "A Form 10-Q contains unaudited interim financial information and carries no "
                            "auditor's opinion. ")
                         + "This record establishes what was filed and when; it does not summarise the "
                           "figures or the opinion."),
            })
            break
        if len(out) >= 2:
            break
    return out, (None if out else "no periodic report (10-K/10-Q) in recent filings")


def financial_document(name: str) -> tuple[list[dict], str | None]:
    """Derived XBRL extract — real filed numbers with the concept URL."""
    match = find_cik(name)
    if not match:
        return [], "no EDGAR filer matched"
    cik = int(match["cik_str"])
    try:
        r = httpx.get(EDGAR_FACTS.format(cik=f"{cik:010d}"), headers=_ua(), timeout=90)
        if r.status_code != 200:
            return [], f"companyfacts returned {r.status_code}"
        facts = r.json()
    except Exception as e:
        return [], f"companyfacts failed: {type(e).__name__}"

    us_gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    lines = []
    for label, concepts in CONCEPTS.items():
        for concept in concepts:
            node = us_gaap.get(concept)
            if not node:
                continue
            units = node.get("units") or {}
            series = units.get("USD") or next(iter(units.values()), [])
            annual = [x for x in series if x.get("form") in ("10-K", "10-K/A") and x.get("fp") == "FY"]
            pool = annual or series
            if not pool:
                continue
            pool = sorted(pool, key=lambda x: (x.get("end", ""), x.get("filed", "")))
            latest = pool[-1]
            val = latest.get("val")
            if val is None:
                continue
            lines.append(f"{label}: USD {val:,} for period ending {latest.get('end')} "
                         f"({concept}, form {latest.get('form')}, filed {latest.get('filed')})")
            break
    if not lines:
        return [], "no usable XBRL financial concepts for this filer"
    body = ("Derived from the filer's XBRL company facts, as filed with the SEC. These are the "
            "figures the filer reported; this summary is computed, not quoted.\n\n"
            + "\n".join(lines)
            + f"\n\nSource: {EDGAR_FACTS.format(cik=f'{cik:010d}')}")
    return [{
        "title": f"XBRL financial extract — {match['title']}",
        "issuer": "SEC EDGAR (derived)",
        "date": date.today().isoformat(),
        "url": EDGAR_FACTS.format(cik=f"{cik:010d}"),
        "kind": "financial_statements",
        "derived": True,
        "body": body,
    }], None


# ── Companies House ──────────────────────────────────────────────────────────────

def ch_key() -> str:
    return os.getenv("COMPANIES_HOUSE_API_KEY", "")


def ch_available() -> bool:
    return bool(ch_key())


def _ch_get(url: str, **params):
    if not ch_available():
        return None
    try:
        r = httpx.get(url, params=params or None, timeout=60, auth=(ch_key(), ""))
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def ch_documents(name: str) -> tuple[list[dict], str | None]:
    if not ch_available():
        return [], "COMPANIES_HOUSE_API_KEY not configured — UK registry not consulted"
    found = _ch_get(CH_SEARCH, q=name, items_per_page=5)
    if not found or not found.get("items"):
        return [], "no Companies House match"
    top = found["items"][0]
    number = top.get("company_number")
    if not number:
        return [], "Companies House match had no company number"
    profile = _ch_get(CH_PROFILE.format(number=number)) or {}
    psc = _ch_get(CH_PSC.format(number=number)) or {}
    filings = _ch_get(CH_FILINGS.format(number=number), items_per_page=10) or {}

    docs = []
    body = (
        f"Companies House register entry.\nName: {profile.get('company_name', top.get('title'))}\n"
        f"Company number: {number}\nStatus: {profile.get('company_status', 'unknown')}\n"
        f"Type: {profile.get('type', 'unknown')}\n"
        f"Incorporated: {profile.get('date_of_creation', 'unknown')}\n"
        f"Registered office: {profile.get('registered_office_address', {})}\n"
        f"Accounts: last made up to {profile.get('accounts', {}).get('last_accounts', {})}; "
        f"next due {profile.get('accounts', {}).get('next_accounts', {}).get('due_on', 'unknown')}\n"
        f"SIC codes: {', '.join(profile.get('sic_codes', []) or [])}"
    )
    docs.append({"title": f"Companies House register — {profile.get('company_name', name)} ({number})",
                 "issuer": "Companies House", "date": date.today().isoformat(),
                 "url": CH_PUBLIC.format(number=number), "kind": "registry_extract",
                 "derived": True, "body": body})

    items = (psc.get("items") or [])
    if items:
        lines = []
        for p in items[:5]:
            lines.append(f"{p.get('name', 'unnamed')} — {p.get('kind', '')}; "
                         f"nature of control: {', '.join(p.get('natures_of_control', []) or [])}; "
                         f"notified {p.get('notified_on', 'unknown')}")
        docs.append({"title": f"Persons with significant control — {number}",
                     "issuer": "Companies House", "date": date.today().isoformat(),
                     "url": CH_PUBLIC.format(number=number) + "/persons-with-significant-control",
                     "kind": "ownership_filing", "derived": True,
                     "body": "Companies House PSC register:\n" + "\n".join(lines)})

    accounts = [f for f in (filings.get("items") or []) if f.get("category") == "accounts"]
    if accounts:
        a = accounts[0]
        docs.append({"title": f"Accounts filing — {number}, {a.get('date', '')}",
                     "issuer": "Companies House", "date": a.get("date", ""),
                     "url": CH_PUBLIC.format(number=number) + "/filing-history",
                     "kind": "audited_accounts", "derived": True,
                     "body": (f"A statutory accounts filing was made on {a.get('date', 'unknown')} "
                              f"for reference period {a.get('description', '')}. Type: {a.get('type', '')}. "
                              "This establishes that accounts were filed; it does not describe the opinion.")})
    return docs, None


def primary_sources(entity: dict) -> dict:
    """Everything the registries can settle, plus what they could not."""
    name = entity["legal_name"]
    jurisdiction = (entity.get("jurisdiction") or "").upper()
    docs, gaps, calls = [], [], []

    if jurisdiction and not jurisdiction.startswith(("US", "USA", "UNITED STATES")):
        calls.append("EDGAR skipped (non-US jurisdiction)")
    else:
        for fn, label in ((entity_document, "EDGAR identity"),
                          (financial_document, "EDGAR XBRL financials"),
                          (filing_documents, "EDGAR periodic filings")):
            got, why = fn(name)
            docs.extend(got)
            if why:
                gaps.append({"class": label, "note": why})

    if jurisdiction.startswith(("GB", "UK", "UNITED KINGDOM", "ENG", "SCOT", "WALES")):
        got, why = ch_documents(name)
        docs.extend(got)
        if why:
            gaps.append({"class": "Companies House", "note": why})
    else:
        calls.append("Companies House skipped (non-UK jurisdiction)")

    return {"documents": docs, "gaps": gaps, "notes": calls, "available": {
        "edgar": edgar_available(), "companies_house": ch_available()}}
