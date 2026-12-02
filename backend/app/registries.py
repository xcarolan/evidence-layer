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

import html
import os
import re
from datetime import date

import httpx

EDGAR_TICKERS = "https://www.sec.gov/files/company_tickers.json"
EDGAR_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
EDGAR_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
EDGAR_FILING = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
EDGAR_BROWSE = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type={form}"

CH_BASE_LIVE = "https://api.company-information.service.gov.uk"
CH_BASE_SANDBOX = "https://api-sandbox.company-information.service.gov.uk"
# Paths only; the host is chosen at call time from COMPANIES_HOUSE_ENV.
CH_SEARCH = "/search/companies"
CH_PROFILE = "/company/{number}"
CH_PSC = "/company/{number}/persons-with-significant-control"
CH_FILINGS = "/company/{number}/filing-history"
CH_PUBLIC = "https://find-and-update.company-information.service.gov.uk/company/{number}"

# New Zealand — NZBN API v5 (free key, manual approval ~1 business day).
NZBN_SEARCH = "https://api.business.govt.nz/gateway/nzbn/v5/entities"
NZBN_DETAIL = "https://api.business.govt.nz/gateway/nzbn/v5/entities/{nzbn}"
NZ_REGISTER_SEARCH = ("https://app.companiesoffice.govt.nz/companies/app/ui/pages/companies/search")
NZ_ENTITY_PAGE = "https://app.companiesoffice.govt.nz/companies/app/ui/pages/companies/{number}"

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
    """EDGAR needs no credentials, so this is always True."""
    return True


def tickers() -> list[dict]:
    """The EDGAR company index, fetched once per process."""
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
        "registration": f"{cik:010d}",
        "derived": True,
        "body": body,
    }], None


# Bounds on what an annual report may contribute to a prompt.
_OPINION_CHARS = 2500
_SENTENCE_CHARS = 600
_MAX_SENTENCES = 6


def _plain_text(markup: str) -> str:
    """Filing HTML as text, one block element per line."""
    text = re.sub(r"(?is)<(script|style|ix:header)\b.*?</\1>", " ", markup)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?i)</(p|div|tr|table|li|h\d)>|<br[^>]*>", "\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def _audit_opinion(text: str) -> str | None:
    """The auditor's opinion on the financial statements, quoted, or None if not located.

    The heading must be followed by "We have audited" (or the wording of a disclaimer), so a
    table of contents or a passing reference is not mistaken for the opinion. The separate
    opinion on internal control has a different heading and is not matched.
    """
    heading = re.search(
        r"(?im)^(?:(?:qualified |adverse |disclaimer of )?opinions? on the (?:consolidated )?"
        r"financial statements[^\n]*|(?:qualified|adverse|disclaimer of) opinion)\n"
        r"(?=we have audited|we were engaged)", text)
    if not heading:
        return None
    section = text[heading.start():heading.start() + _OPINION_CHARS]
    return re.split(r"(?im)^(?:basis for (?:\w+ )?opinions?|critical audit matters?)\b", section)[0].strip()


def _mentions(text: str, term: str) -> str | None:
    """Quote the sentences that use a term, or None when there are none.

    A word missing from a document is not evidence of anything, so nothing is said about it.
    """
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", text)]
    hits = list(dict.fromkeys(s for s in sentences if re.search(term, s, re.IGNORECASE)))
    if not hits:
        return None
    shown = "\n".join(f"- {s[:_SENTENCE_CHARS]}" for s in hits[:_MAX_SENTENCES])
    return (f'Sentences in the primary document mentioning "{term}" '
            f"({min(len(hits), _MAX_SENTENCES)} of {len(hits)} shown):\n{shown}")


def annual_report_excerpts(url: str) -> str | None:
    """Quoted passages from an annual report that bear on financial stability.

    None when the document cannot be read or its audit opinion cannot be located.
    """
    try:
        r = httpx.get(url, headers=_ua(), timeout=90)
        if r.status_code != 200:
            return None
        text = _plain_text(r.text)
    except Exception:
        return None
    opinion = _audit_opinion(text)
    if not opinion:
        return None
    parts = ["Excerpts quoted from the filed document by an automated extraction. This is not "
             "the whole report, and exhibits were not read.",
             f"AUDITOR'S REPORT (extract)\n{opinion}",
             _mentions(text, "going concern"), _mentions(text, "covenant")]
    return "\n\n".join(p for p in parts if p)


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
            url = EDGAR_FILING.format(cik=cik, acc=acc_nodash, doc=doc)
            excerpts = annual_report_excerpts(url) if audited else None
            if excerpts:
                note = excerpts
            else:
                note = (("A Form 10-K contains audited financial statements and the auditor's opinion. "
                         if audited else
                         "A Form 10-Q contains unaudited interim financial information and carries no "
                         "auditor's opinion. ")
                        + "This record establishes what was filed and when; it does not summarise the "
                          "figures or the opinion.")
            out.append({
                "title": f"SEC {form} filed {filed} — {match['title']}",
                "issuer": "SEC EDGAR",
                "date": filed,
                "url": url,
                "kind": kind,
                "derived": False,
                "body": (f"Periodic report on Form {form}, filed with the SEC on {filed}.\n"
                         f"Filer: {match['title']} (CIK {cik:010d}), ticker {match.get('ticker', '')}.\n"
                         f"Accession: {acc}\nPrimary document: {doc}\n"
                         f"Filing index: {EDGAR_BROWSE.format(cik=cik, form=form)}\n"
                         + note),
            })
            break
        if len(out) >= 2:
            break
    return out, (None if out else "no periodic report (10-K/10-Q) in recent filings")


def _prior_year(pool: list[dict], latest: dict) -> dict | None:
    """The value for the period ending about a year before the latest one, as last filed."""
    try:
        end = date.fromisoformat(latest["end"])
        matches = [x for x in pool if x.get("val") is not None
                   and 350 <= (end - date.fromisoformat(x["end"])).days <= 380]
    except (KeyError, ValueError):
        return None
    return max(matches, key=lambda x: (x["end"], x.get("filed", ""))) if matches else None


def _full_year(x: dict) -> bool:
    """False for a quarter reported inside an annual filing. Balances have no start."""
    if not x.get("start"):
        return True
    return (date.fromisoformat(x["end"]) - date.fromisoformat(x["start"])).days > 300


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
    values: dict[str, dict] = {}
    for label, concepts in CONCEPTS.items():
        # Filers change tags over time, so take the concept with the most recent figure,
        # not the first one that has ever been used. Ties keep the preferred order.
        found = []
        for concept in concepts:
            node = us_gaap.get(concept)
            if not node:
                continue
            units = node.get("units") or {}
            series = units.get("USD") or next(iter(units.values()), [])
            annual = [x for x in series if x.get("form") in ("10-K", "10-K/A") and x.get("fp") == "FY"
                      and _full_year(x)]
            pool = sorted(annual or series, key=lambda x: (x.get("end", ""), x.get("filed", "")))
            if pool and pool[-1].get("val") is not None:
                found.append((concept, annual, pool[-1]))
        if not found:
            continue
        concept, annual, latest = max(found, key=lambda f: f[2].get("end", ""))
        lines.append(f"{label}: USD {latest['val']:,} for period ending {latest.get('end')} "
                     f"({concept}, form {latest.get('form')}, filed {latest.get('filed')})")
        prior = _prior_year(annual, latest)
        if prior:
            lines.append(f"{label}, prior year: USD {prior['val']:,} for period ending "
                         f"{prior['end']} ({concept}, filed {prior.get('filed')})")
        values[label] = {"latest": latest, "prior": prior}
    # Net margin, only where both figures cover the same period.
    for key, title in (("latest", "net_margin"), ("prior", "net_margin, prior year")):
        rev = (values.get("revenue") or {}).get(key)
        inc = (values.get("net_income") or {}).get(key)
        if rev and inc and rev.get("val") and rev.get("end") == inc.get("end"):
            lines.append(f"{title}: {inc['val'] / rev['val']:.1%} for period ending {rev['end']} "
                         "(computed: net_income / revenue)")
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
    """The Companies House API key, or an empty string."""
    return os.getenv("COMPANIES_HOUSE_API_KEY", "")


def ch_env() -> str:
    """'live' or 'sandbox'. A key is valid on exactly one of them."""
    return "sandbox" if (os.getenv("COMPANIES_HOUSE_ENV") or "live").lower().startswith("sand") else "live"


def ch_base() -> str:
    """Host for the configured Companies House environment."""
    return CH_BASE_SANDBOX if ch_env() == "sandbox" else CH_BASE_LIVE


def ch_available() -> bool:
    """True when a Companies House key is configured."""
    return bool(ch_key())


def _ch_get(path: str, **params):
    if not ch_available():
        return None
    try:
        r = httpx.get(ch_base() + path, params=params or None, timeout=60,
                      auth=(ch_key(), ""))
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def ch_documents(name: str) -> tuple[list[dict], str | None]:
    """Register entry, PSC statement and accounts filing for a UK entity."""
    if not ch_available():
        return [], "COMPANIES_HOUSE_API_KEY not configured — UK registry not consulted"
    found = _ch_get(CH_SEARCH, q=name, items_per_page=5)
    if not found or not found.get("items"):
        if ch_env() == "sandbox":
            return [], ("Companies House sandbox returned no results — the sandbox holds no "
                        "register data, so a UK entity cannot be evidenced from it. Use the "
                        "Live key from the same application.")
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
                 "registration": number, "derived": True, "body": body})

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


def nz_key() -> str:
    """The NZBN API subscription key, or an empty string."""
    return os.getenv("NZBN_API_KEY", "")


def nz_available() -> dict:
    """Which NZ paths are usable: the API needs a key, the public register does not."""
    return {"api": bool(nz_key()), "public_register": True}


def _nzbn_api(name: str) -> tuple[list[dict], str | None]:
    """NZBN API v5 — the supported path, once a subscription key is provisioned."""
    if not nz_key():
        return [], "NZBN_API_KEY not configured"
    try:
        r = httpx.get(NZBN_SEARCH, timeout=60,
                      headers={"Ocp-Apim-Subscription-Key": nz_key(), "Accept": "application/json"},
                      params={"search-term": name, "page-size": 5})
        if r.status_code != 200:
            return [], f"NZBN API returned {r.status_code}"
        body = r.json()
    except Exception as e:
        return [], f"NZBN API failed: {type(e).__name__}"

    items = body.get("items") or []
    if not items:
        return [], "no NZBN match"
    it = items[0]
    nzbn = it.get("nzbn", "")
    docs = [{
        "title": f"NZBN register — {it.get('entityName', name)} ({nzbn})",
        "issuer": "NZBN (MBIE)",
        "date": date.today().isoformat(),
        "url": f"https://www.nzbn.govt.nz/mynzbn/search/?q={nzbn}",
        "kind": "registry_extract",
        "registration": nzbn,
        "derived": True,
        "method": "nzbn-api",
        "body": (f"New Zealand Business Number register (primary business data).\n"
                 f"Entity name: {it.get('entityName')}\nNZBN: {nzbn}\n"
                 f"Entity type: {it.get('entityTypeDescription')} ({it.get('entityTypeCode')})\n"
                 f"Status: {it.get('entityStatusDescription')} ({it.get('entityStatusCode')})\n"
                 f"Registration date: {it.get('registrationDate')}\n"
                 f"Trading names: {', '.join(it.get('tradingNames') or []) or 'none recorded'}\n"
                 f"Total matches for the search: {body.get('totalResults')}"),
    }]
    return docs, None


def _nz_public_register(name: str) -> tuple[list[dict], str | None]:
    """Fallback: the public Companies Register search page, parsed.

    This is a single page fetch against a public register, used only when no NZBN
    subscription key is configured. It is marked method='public-register-html' so the
    record never implies it came from the API, and production should provision the key.

    The register matches trading names loosely and rejects over-specific queries, so the
    search term is shortened progressively rather than assumed to work verbatim.
    """
    words = name.split()
    queries = [name]
    if len(words) > 3:
        queries.append(" ".join(words[:3]))
    if len(words) > 2:
        queries.append(" ".join(words[:2]))

    html, used = "", None
    for q in queries:
        try:
            r = httpx.get(NZ_REGISTER_SEARCH, timeout=60,
                          params={"q": q, "entityTypes": "ALL",
                                  "entityStatusGroups": "ALL", "mode": "standard"},
                          headers={"User-Agent": "evidence-layer demo"}, follow_redirects=True)
        except Exception as e:
            return [], f"Companies Register page failed: {type(e).__name__}"
        if r.status_code != 200:
            continue
        if '(NZBN:' in r.text:
            html, used = r.text, q
            break

    if not html:
        return [], "no match parsed from the public Companies Register"

    rows = re.findall(
        r'<span class="entityName">([^<]+)</span>\s*'
        r'<span class="entityInfo">\s*\((\d{6,9})\)\s*\(NZBN:\s*(\d{13})\)\s*([^<]*)',
        html)
    if not rows:
        return [], "register returned a page but no entity rows could be parsed"

    wanted = _tokens(name)
    scored = []
    for entity_name, number, nzbn, status in rows:
        overlap = len(wanted & _tokens(entity_name)) / (len(wanted) or 1)
        bonus = 0.5 if "registered" in status.lower() else 0.0
        scored.append((overlap + bonus, entity_name.strip(), number, nzbn, status.strip()))
    scored.sort(reverse=True)

    docs = []
    for score, entity_name, number, nzbn, status in scored[:2]:
        docs.append({
            "title": f"NZ Companies Register — {entity_name} ({number})",
            "issuer": "New Zealand Companies Office",
            "date": date.today().isoformat(),
            "url": NZ_ENTITY_PAGE.format(number=number),
            "kind": "registry_extract",
            "registration": number,
            "derived": True,
            "method": "public-register-html",
            "body": (f"Entry parsed from the public Companies Register search.\n"
                     f"Entity name: {entity_name}\nCompany number: {number}\n"
                     f"NZBN: {nzbn}\nRegister status: {status}\n"
                     f"Source: {NZ_REGISTER_SEARCH} (search term '{used}')\n"
                     f"This establishes that the entity is on the register, its numbers and its "
                     f"status. It does not carry ownership, directors or filed accounts."),
        })
    return docs, None


def nz_documents(name: str) -> tuple[list[dict], str | None]:
    """NZ registry evidence: API if keyed, public register otherwise."""
    docs, why = _nzbn_api(name)
    if docs:
        return docs, None
    api_why = why
    docs, why = _nz_public_register(name)
    if docs:
        return docs, None
    return [], f"NZBN API: {api_why}; public register: {why}"


def primary_sources(entity: dict) -> dict:
    """Everything the registries can settle, plus what they could not."""
    name = entity["legal_name"]
    jurisdiction = (entity.get("jurisdiction") or "").strip().upper()
    # A display placeholder ("—") must not leak into the dispatch and skip every registry.
    if jurisdiction in ("—", "-", "N/A", "NONE", "UNSPECIFIED"):
        jurisdiction = ""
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
    elif jurisdiction.startswith(("NZ", "NEW ZEALAND", "AOTEAROA")):
        got, why = nz_documents(name)
        docs.extend(got)
        if why:
            gaps.append({"class": "NZBN / Companies Register", "note": why})
    else:
        calls.append("Companies House and NZBN skipped (jurisdiction not UK or NZ)")

    return {"documents": docs, "gaps": gaps, "notes": calls, "available": {
        "edgar": edgar_available(),
        "companies_house": ch_available(),
        "companies_house_env": ch_env(),
        "nzbn": nz_available()}}
