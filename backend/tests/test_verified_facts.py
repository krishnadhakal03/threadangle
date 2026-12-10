"""#139 — verified-facts step: Sources input wiring + verdicts carried
on the persisted Shot Plan BEFORE approval, and the no-fabrication
rule of the Evidence Director.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_directors import SOURCE, TOPIC, _make_app, scratch_db  # noqa: F401
from utils.evidence_director import USER_OPTIONS, VERDICTS, direct_evidence


def _plan(client, sources):
    body = {"topic": TOPIC, "target_seconds": 30, "dry_run": True}
    if sources is not None:
        body["sources"] = sources
    resp = client.post("/api/creative/plan", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_plan_with_sources_persists_verdicts_before_approval(scratch_db, monkeypatch):
    """The plan response AND the stored plan (GET) carry a verdict for
    every claim while the plan is still a draft (not approved)."""
    override_get_db, _sf, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        body = _plan(client, [SOURCE])
        assert body["evidence"], "dry-run script should yield claims"
        stored = client.get(f"/api/creative/shot-plan/{body['shot_plan_id']}")
        assert stored.status_code == 200, stored.text
        plan = stored.json()
        assert plan["status"] != "approved"
        assert plan["evidence_json"] == body["evidence"]
        for entry in plan["evidence_json"]:
            assert entry["verdict"] in VERDICTS
            assert entry["flagged"] == (entry["verdict"] != "sourced")
            assert isinstance(entry["beat_idx"], int)
            if entry["flagged"]:
                assert entry["user_options"] == list(USER_OPTIONS)
            # Only a supplied source may ever appear as a citation.
            assert entry["source"] in (None, SOURCE)


def test_plan_without_sources_invents_no_citation(scratch_db, monkeypatch):
    override_get_db, _sf, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        body = _plan(client, None)
        assert body["evidence"]
        for entry in body["evidence"]:
            assert entry["source"] is None
            assert entry["verdict"] != "sourced"
            assert entry["flagged"] is True


def test_plan_rejects_bad_sources(scratch_db, monkeypatch):
    override_get_db, _sf, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        for bad in (["  "], "not a list", [f"s{i}" for i in range(11)]):
            resp = client.post(
                "/api/creative/plan", json={"topic": TOPIC, "sources": bad}
            )
            assert resp.status_code == 400


def test_cut_candidate_is_flagged_never_dropped_or_sourced():
    claims = [
        {"text": "This always cures back pain.", "type": "stat",
         "source": None, "status": "needs-source", "beat_idx": 1},
        {"text": "It is the best exercise.", "type": "opinion",
         "source": None, "status": "needs-source", "beat_idx": 2},
        {"text": "45% lower mortality.", "type": "stat",
         "source": None, "status": "needs-source", "beat_idx": 3},
    ]
    # A source list is passed, but a claim whose own source is None
    # must never gain one.
    out = direct_evidence(claims, [SOURCE])
    assert len(out) == len(claims)  # nothing cut silently
    assert [e["claim_text"] for e in out] == [c["text"] for c in claims]
    assert out[0]["verdict"] == "unverifiable-cut-candidate"
    assert out[1]["verdict"] == "unverifiable-cut-candidate"
    assert out[2]["verdict"] == "needs-source"
    for e in out:
        assert e["source"] is None
        assert e["flagged"] is True
        assert "cut the claim" in e["user_options"]
        assert "supply a source" in e["user_options"]
