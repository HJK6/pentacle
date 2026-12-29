"""An answer refusal must settle the request on clients that wait for prompt.answer.error."""
import json

import pytest

from .test_plan_question_socket import FIXTURE, status
from .test_report_contract import Client, OWNER
from test_typed_question_cards import _ask


def issue(client, qid, plan=False):
    case = json.loads(FIXTURE.read_bytes())["first"]["envelope"]
    if not plan:
        del case["card"]["plan"]
    request = _ask(case, qid, producer=OWNER)
    client.rpc("prompt.ask", actor=OWNER, from_stream_id=OWNER,
               envelope=request["envelope"], actions=request["actions"])


@pytest.mark.parametrize("reason", ["plan_stale", "plan_revision_required", "notification_store_error"])
def test_answer_refusal_ends_the_request_without_an_answer(tmp_path, reason):
    client = Client(tmp_path)
    client.env["PENTACLE_PLAN_CARDS"] = "1"
    qid = "refused"
    try:
        client.start()
        ordinary = reason == "notification_store_error"
        issue(client, qid, plan=not ordinary)
        if ordinary:
            client.rpc("prompt.cancel", actor=OWNER, from_stream_id=OWNER, question_id=qid)
        before = status(client, qid)
        fields = {"plan_revision": "0" * 64} if reason == "plan_stale" else {}
        reply = client.rpc("prompt.answer", question_id=qid, selections=["approve"], error=reason, **fields)
        assert reply["type"] == "prompt.answer.error"
        assert reply["ok"] is False and reply["error"] == reason
        assert status(client, qid) == before
        if ordinary:
            assert before["state"] == "dismissed"
        else:
            assert before["answer"] is None and reply["question_id"] == qid
            assert reply["message"]
        # The same socket can still answer a normal question after a refusal.
        issue(client, "ordinary")
        client.rpc("prompt.answer", question_id="ordinary", selections=["approve"])
        assert status(client, "ordinary")["answer"]["selections"] == ["approve"]
        unknown = client.rpc("prompt.status", question_id="unknown", error="*")
        assert unknown["type"] == "prompt.error"
    finally:
        client.stop()
