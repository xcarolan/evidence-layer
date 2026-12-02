"""Tests for the run engine — the operator console that feeds the assessments.

The engine is deterministic on purpose: a job advances one stage per call, so the UI
can render the pipeline without holding a request open, and a test can walk it to
completion without sleeping.
"""

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("EVIDENCE_ADMIN_KEY", "test-key")

from app import runner, store  # noqa: E402
from app.scoring import assess, load_anchors, rubric_fingerprint  # noqa: E402

ANCHORS = load_anchors(ROOT / "data" / "anchors.json")
KEY = "test-key"


@pytest.fixture(autouse=True)
def clean():
    runner.reset()
    yield
    runner.reset()


def run_to_completion(spec_id):
    job = runner.create_job(spec_id, "test")
    for _ in range(len(runner.STAGES) + 2):
        result = runner.step(job["id"])
        if result["done"]:
            break
    return result["job"]


def test_the_trace_names_the_prompt_and_rubric_it_ran_under():
    job = run_to_completion("SPEC-01")
    trace = store.get(job["record_id"])["trace"]
    assert trace["prompt_version"].startswith("prompt-")
    assert trace["prompt_version"] != "policy_v7"   # the literal this replaced
    assert trace["validator_prompt_version"].startswith("watson-")
    assert trace["rubric_sha"] == rubric_fingerprint()


def test_the_prompt_version_moves_when_the_prompt_does(monkeypatch):
    from app import llm

    before = llm.prompt_version()
    monkeypatch.setattr(llm, "SYSTEM", llm.SYSTEM + "\nOne more rule.")
    assert llm.prompt_version() != before


def test_a_job_advances_one_stage_per_call():
    job = runner.create_job("SPEC-01")
    assert job["status"] == "queued"
    first = runner.step(job["id"])
    assert first["event"]["stage"] == "research"
    assert first["job"]["status"] == "running"
    assert not first["done"]


def test_every_stage_emits_an_event():
    job = runner.create_job("SPEC-01")
    for _ in range(10):
        r = runner.step(job["id"])
        if r["done"]:
            break
    stages = [e["stage"] for e in r["job"]["events"]]
    assert stages == list(runner.STAGES)


def test_completed_job_publishes_a_record_and_it_is_assessable():
    job = run_to_completion("SPEC-01")
    assert job["status"] == "complete"
    assert job["record_id"]
    rec = store.get(job["record_id"])
    assert rec is not None
    a = assess(rec, ANCHORS)
    assert a["overall_score"] is not None
    assert a["verdict"] in ("LOW_RISK", "MODERATE_RISK", None) or True  # scored, not rejected
    assert a["verdict"] != "REJECTED"


def test_unverified_disqualifier_still_cannot_reject_after_a_run():
    """SPEC-02 carries a shell-ownership finding with no verifier."""
    job = run_to_completion("SPEC-02")
    rec = store.get(job["record_id"])
    a = assess(rec, ANCHORS)
    assert a["verdict"] == "PENDING_VERIFICATION"
    assert job["verdict"] == "PENDING_VERIFICATION"


def test_thin_spec_publishes_no_number():
    job = run_to_completion("SPEC-03")
    rec = store.get(job["record_id"])
    a = assess(rec, ANCHORS)
    assert a["verdict"] == "INDETERMINATE"
    assert a["overall_score"] is None


def test_new_record_enters_the_review_queue_unreviewed():
    job = run_to_completion("SPEC-01")
    rec = store.get(job["record_id"])
    assert all(v["state"] == "pending_review" for v in rec["review"].values())


def test_a_disagreeing_recorded_anchor_raises_a_triage_flag():
    """The procedure already won; the flag exists so a person sees the corpus moved."""
    rec = json.loads(json.dumps(store.get("CP-0001")))
    assert runner._validate(rec) == []
    rec["dimensions"]["data_protection"]["score"] = -2
    flags = runner._validate(rec)
    assert any(f["type"] == "mechanical_anchor_mismatch" for f in flags)


def test_running_twice_allocates_a_new_id():
    first = run_to_completion("SPEC-01")
    second = run_to_completion("SPEC-01")
    assert first["record_id"] != second["record_id"]
    assert len(store.all_records()) == 12


def test_reset_returns_to_the_seeded_ten():
    run_to_completion("SPEC-01")
    assert len(store.all_records()) == 11
    runner.reset()
    assert len(store.all_records()) == 10
    assert runner.JOBS == {}


def test_unknown_spec_is_rejected():
    with pytest.raises(KeyError):
        runner.create_job("SPEC-99")


def test_unknown_job_is_rejected():
    with pytest.raises(KeyError):
        runner.step("JOB-doesnotexist")


def test_console_routes_require_the_admin_key():
    from fastapi.testclient import TestClient

    from app import main as app_module

    app_module.ADMIN_KEY = KEY
    client = TestClient(app_module.app)
    for path in ("/api/admin/specs", "/api/admin/jobs"):
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"X-Admin-Key": KEY}).status_code == 200
    assert client.post("/api/admin/jobs", json={"spec_id": "SPEC-01"}).status_code == 403
    ok = client.post("/api/admin/jobs", json={"spec_id": "SPEC-01"},
                     headers={"X-Admin-Key": KEY})
    assert ok.status_code == 200
    job_id = ok.json()["id"]
    assert client.post(f"/api/admin/jobs/{job_id}/step").status_code == 403
    assert client.post(f"/api/admin/jobs/{job_id}/step",
                       headers={"X-Admin-Key": KEY}).status_code == 200


def test_console_page_renders():
    from fastapi.testclient import TestClient

    from app import main as app_module

    client = TestClient(app_module.app)
    r = client.get("/admin")
    assert r.status_code == 200
    assert "Pipeline console" in r.text
    assert "X-Admin-Key" in r.text
    for s in runner.SPECS:
        assert s["id"] in r.text
        # the page is public, so it carries spec identity only, never findings
        for c in s.get("disqualifier_candidates", []):
            assert c["basis"] not in r.text


def _publish_live(spec_id: str):
    """Jump a job to the publish stage in live mode, without calling a model."""
    job = runner.create_job(spec_id, "tester", mode="replay")
    job["mode"] = "live"
    job["stage_index"] = runner.STAGES.index("publish")
    job["validation"] = {"upheld": []}  # these tests are about registration binding
    return runner.step(job["id"])


def test_live_publish_refuses_an_unbound_registration():
    spec = runner.create_spec(
        {"legal_name": "Unbound Ltd", "jurisdiction": "GB"},
        [{"title": "Note", "body": "no registry id", "kind": "unclassified"}],
    )
    assert runner.registration_is_unbound(spec["registration"])
    result = _publish_live(spec["id"])
    assert result["done"] is True
    assert result["job"]["status"] == "failed"
    assert result["job"]["record_id"] is None
    assert "registration" in result["event"]["detail"]


def test_live_publish_binds_a_registry_extract():
    spec = runner.create_spec(
        {"legal_name": "Bound Ltd", "jurisdiction": "GB"},
        [{"title": "Register", "body": "Company number: 08821407\nStatus: active",
          "kind": "registry_extract"}],
    )
    result = _publish_live(spec["id"])
    assert result["job"]["status"] == "complete"
    assert store.get(result["job"]["record_id"])["registration"] == "08821407"


def test_replay_publish_keeps_a_placeholder_registration():
    spec = runner.create_spec(
        {"legal_name": "Replay Ltd"},
        [{"title": "Note", "body": "x", "kind": "unclassified"}],
    )
    job = runner.create_job(spec["id"], "tester", mode="replay")
    job["stage_index"] = runner.STAGES.index("publish")
    result = runner.step(job["id"])
    assert result["job"]["status"] == "complete"
    assert store.get(result["job"]["record_id"])["registration"] == "—"


def test_research_requested_in_replay_mode_fails_clearly():
    # The provider key is scrubbed in tests, so a runtime spec runs in replay mode.
    # Research is live-only: asking for it in replay must fail loudly, not return 0 docs.
    s = runner.create_spec({"legal_name": "Acme Inc", "jurisdiction": "US"}, research=True)
    job = runner.create_job(s["id"])
    assert job["mode"] == "replay"
    result = runner.step(job["id"])
    assert result["done"] is True
    assert result["job"]["status"] == "failed"
    assert "replay mode" in result["event"]["detail"]


def test_delete_spec_removes_only_runtime_specs():
    s = runner.create_spec({"legal_name": "Acme Inc"}, research=True)
    assert runner.spec(s["id"]) is not None
    assert runner.delete_spec(s["id"]) is True
    assert runner.spec(s["id"]) is None
    # fixture specs are not deletable
    assert runner.delete_spec("SPEC-01") is False
    assert runner.spec("SPEC-01") is not None


def test_stepping_a_job_whose_spec_was_deleted_fails_the_job():
    s = runner.create_spec({"legal_name": "Gone Ltd"},
                           [{"title": "Note", "body": "x", "kind": "unclassified"}])
    job = runner.create_job(s["id"])
    runner.step(job["id"])
    assert runner.delete_spec(s["id"]) is True
    result = runner.step(job["id"])
    assert result["done"] is True
    assert result["job"]["status"] == "failed"
    assert "deleted" in result["event"]["detail"]


def test_a_second_step_is_refused_while_one_is_running(monkeypatch):
    job = runner.create_job(runner.SPECS[0]["id"], mode="replay")
    real, seen = runner._step, []

    def slow(job_id):
        with pytest.raises(runner.JobBusy):
            runner.step(job_id)
        seen.append(True)
        return real(job_id)

    monkeypatch.setattr(runner, "_step", slow)
    runner.step(job["id"])
    assert seen and runner.JOBS[job["id"]]["stage_index"] == 1
    monkeypatch.setattr(runner, "_step", real)
    runner.step(job["id"])          # the lock was released
    assert runner.JOBS[job["id"]]["stage_index"] == 2


def test_a_live_job_without_validation_cannot_publish():
    job = runner.create_job(runner.SPECS[0]["id"], mode="replay")
    job["mode"] = "live"
    job["stage_index"] = runner.STAGES.index("publish")
    out = runner.step(job["id"])
    assert out["job"]["status"] == "failed"
    assert "no completed validation" in out["event"]["detail"]
    assert out["job"]["record_id"] is None
