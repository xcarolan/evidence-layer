"""The MCP surface: read-only, one code path with the HTTP routes, kill switch honoured."""

import json

import anyio
import pytest
from mcp import Client

from app import main
from app.mcp_server import mcp

READ_TOOLS = {
    "list_counterparties", "get_assessment", "get_evidence", "get_regression_gate",
    "get_review_queue", "get_coverage", "get_failure_register",
}


def _run(fn):
    async def go():
        async with Client(mcp) as client:
            return await fn(client)
    return anyio.run(go)


def _call(name, args=None):
    async def fn(client):
        return await client.call_tool(name, args or {})
    return _run(fn)


def _payload(result):
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


@pytest.fixture
def suspended():
    """Write a suspended publication state where the web process would, then restore it."""
    before = main.STATE_FILE.read_text() if main.STATE_FILE.exists() else None
    main.STATE_FILE.write_text(json.dumps({**main._default_state(),
                                           "publication_suspended": True,
                                           "suspended_reason": "test"}))
    yield
    if before is None:
        main.STATE_FILE.unlink()
    else:
        main.STATE_FILE.write_text(before)
    main.STATE.clear()
    main.STATE.update(main._load_state())


def test_exposes_only_read_only_tools():
    async def fn(client):
        return await client.list_tools()
    tools = _run(fn).tools
    assert {t.name for t in tools} == READ_TOOLS
    for t in tools:
        assert t.annotations and t.annotations.read_only_hint is True, t.name
    # Decision rights stay with people: no tool may attest, verify, run, delete or suspend.
    for t in tools:
        assert not any(w in t.name for w in ("attest", "verify", "suspend", "delete", "run", "reset"))


def test_assessment_matches_http_route():
    served = _payload(_call("get_assessment", {"counterparty_id": "cp-0001"}))
    assert served == main.api_one("CP-0001")
    assert served["applied_rule"]


def test_list_carries_every_counterparty():
    out = _payload(_call("list_counterparties"))
    assert out["publication_suspended"] is False
    assert len(out["counterparties"]) == len(main.load_records())


def test_indeterminate_publishes_no_number():
    a = _payload(_call("get_assessment", {"counterparty_id": "CP-0010"}))
    assert a["verdict"] == "INDETERMINATE"
    assert a["overall_score"] is None


def test_unknown_counterparty_is_a_tool_error():
    result = _call("get_assessment", {"counterparty_id": "CP-9999"})
    assert result.is_error


def test_evidence_body_is_marked_untrusted():
    out = _payload(_call("get_evidence", {"evidence_id": "EV-1001"}))
    assert out["evidence"]["id"] == "EV-1001"
    assert out["body"]["trust"] == "untrusted_source_text"
    assert out["body"]["text"]


def test_gate_passes_on_the_shipped_fixtures():
    out = _payload(_call("get_regression_gate"))
    assert out["gate"]["passed"] is True


def test_kill_switch_withholds_through_mcp(suspended):
    one = _payload(_call("get_assessment", {"counterparty_id": "CP-0001"}))
    assert one["verdict"] == "SUSPENDED"
    assert one["overall_score"] is None and one["dimensions"] == []
    listed = _payload(_call("list_counterparties"))
    assert listed["publication_suspended"] is True
    assert all(a["verdict"] == "SUSPENDED" for a in listed["counterparties"])
    assert _payload(_call("get_review_queue"))["items"] == []
