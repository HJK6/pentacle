"""Candidate protocol on a real isolated daemon. Installed frame replay is a separate rehearsal."""

from hashlib import sha256
import json
from pathlib import Path

import pytest

from .test_report_contract import Client, OWNER
from test_typed_question_cards import _ask

FIXTURE = Path(__file__).resolve().parents[4] / "test/fixtures/plan_fixtures_v1.json"
SHA = "78f4f333c7bf03cb7dc2e8f6d52f8f40d22614f299e4d49164ef2ea8b7a4407d"
READERS = ("operator", "second")


def status(client, qid, actor="operator"):
    return client.rpc("prompt.status", actor=actor, question_id=qid)["question"]


def assert_open(client, qid, nid, plan):
    for actor in READERS:
        row = status(client, qid, actor)
        assert (row["question_id"], row["notification_id"], row["state"]) == (qid, nid, "open")
        assert row["envelope"]["card"]["plan"] == plan
        listing = client.rpc("prompt.list", actor=actor, open=True)
        item, = [x for x in listing["questions"] if x["question_id"] == qid]
        notifications = client.rpc("notification.list", actor=actor, notification_ids=[nid])
        notice, = notifications["notifications"]
        for reduced in (item["envelope"], notice["question"]):
            assert reduced["card"]["plan"] == {"revision": plan["revision"]}
        assert "Trail map" not in json.dumps([listing, notifications])


def assert_cleared(client, qid, nid, revision):
    for actor in READERS:
        assert qid not in {q["question_id"] for q in client.rpc("prompt.list", actor=actor, open=True)["questions"]}
        row = status(client, qid, actor)
        assert row["notification_id"] == nid and row["state"] in ("answered", "consumed")
        assert row["answer"]["plan_revision"] == revision
        assert "Trail map" not in json.dumps(row)
        reply = client.rpc("notification.list", actor=actor, notification_ids=[nid])
        notice, = reply["notifications"]
        assert notice["state"] != "open" and notice["resolution"]["plan_revision"] == revision
        assert "Trail map" not in json.dumps(notice)


@pytest.mark.parametrize("route", ["prompt.answer", "notification.resolve"])
def test_plan_restart_and_two_connections(tmp_path, route):
    raw = FIXTURE.read_bytes()
    assert sha256(raw).hexdigest() == SHA
    question = json.loads(raw)["first"]
    qid = question["question_id"]
    plan = question["envelope"]["card"]["plan"]
    request = _ask(question["envelope"], qid, producer=OWNER)
    request["envelope"]["allow_custom"] = True
    client = Client(tmp_path)
    try:
        client.env.pop("PENTACLE_PLAN_CARDS", None)
        client.start()
        issued = client.rpc("prompt.ask", actor=OWNER, from_stream_id=OWNER,
                            envelope=request["envelope"], actions=request["actions"])
        assert "Trail map" not in json.dumps(issued)
        nid = issued["question"]["notification_id"]
        assert_open(client, qid, nid, plan)
        # Turning issuance off must leave enforcement and existing cards usable.
        client.env["PENTACLE_PLAN_CARDS"] = "0"
        client.start()
        assert_open(client, qid, nid, plan)
        answer = dict(selections=["approve"])
        if route == "prompt.answer":
            answer.update(question_id=qid, text="Only after review.")
        else:
            answer.update(notification_id=nid, action_kind="resolved", custom_text="Only after review.")
        client.rpc(route, error="plan_revision_required", **answer)
        client.rpc(route, plan_revision="0" * 64, error="plan_stale", **answer)
        assert_open(client, qid, nid, plan)
        client.rpc(route, plan_revision=plan["revision"], **answer)
        assert_cleared(client, qid, nid, plan["revision"])
        client.start()
        assert_cleared(client, qid, nid, plan["revision"])
        before = status(client, qid)["answer"]
        client.rpc(route, actor="second", plan_revision=plan["revision"], **answer)
        assert status(client, qid)["answer"] == before
        client.rpc(route, plan_revision="0" * 64, error="plan_stale", **answer)
        assert status(client, qid)["answer"] == before
    finally:
        client.stop()
