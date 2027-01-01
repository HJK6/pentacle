"""A report from a private chat, two people and an agent.

Ana has a private chat. Its agent publishes a report. Ben is signed in with his own credential."""
import json
from contextlib import asynccontextmanager

import pytest

from assets import Assets
from test_question_hints import PRIVATE, pushed, reading, service
from test_work_lanes import run

OPEN = "fixture:v2-open"
TITLE = {PRIVATE: "The birthday", OPEN: "The roof"}
BODY = {stream: json.dumps({"schema_version": 1, "title": title, "sections": [
    {"id": "s", "title": "S", "status": "reference", "blocks": []}]}) for stream, title in TITLE.items()}


@asynccontextmanager
async def reports(env, root):
    async with service(env, root, ()) as p:
        p.assets = Assets(str(root / "assets.db"), sessions=p.server.sessions, broadcast=p.server.broadcast)
        await p.assets.start()
        p.notify.report_assets, p.assets.notify = p.assets, p.notify
        p.server.handlers.update(p.assets.wire_handlers())
        try:
            yield p
        finally:
            await p.assets.stop()


async def publish(p, stream, **fields):
    reply = await p.assets.asset({"type": "asset.publish", "request_id": "p", "stream_id": stream, "asset_id": "note",
                                  "title": TITLE[stream], "content_type": "report", "body": BODY[stream],
                                  "_auth_context": {"stream_id": stream, "token_verified": True}, **fields})
    assert reply["type"] == "asset.publish.ok", reply


async def told(socket):
    """What this connection was sent about reports, by chat."""
    await pushed(socket)
    frames = [json.loads(f) if isinstance(f, (str, bytes)) else f for f in socket.received]
    assert not [f for f in frames if "_reader" in f]
    return {(f["type"], f["session_key"]["stream_id"]) for f in frames if f.get("type") in ("asset.update", "asset.removed")}


@pytest.mark.parametrize("order", [("Ana", "Ben"), ("Ben", "Ana")])
def test_only_her_own_sign_in_hears_of_a_report_from_her_private_chat(tmp_path, order):
    async def body(env):
        async with reports(env, tmp_path) as p:
            async with reading(p, order[0]) as one, reading(p, order[1]) as two, reading(p, "agent") as third:
                sockets = {order[0]: one[0], order[1]: two[0], "agent": third[0]}
                for stream in (PRIVATE, OPEN):
                    await publish(p, stream)
                    reply = await sockets["Ana"].rpc("asset.delete", stream_id=stream, asset_id="note")
                    assert reply["type"] == "asset.delete.ok", reply
                everybody = {("asset.update", OPEN), ("asset.removed", OPEN)}
                hers = {("asset.update", PRIVATE), ("asset.removed", PRIVATE)}
                got = {name: await told(socket) for name, socket in sockets.items()}
                assert got == {"Ana": everybody | hers, "Ben": everybody, "agent": everybody}
    run(body)


def test_nobody_else_opens_lists_or_changes_it(tmp_path):
    async def body(env):
        async with reports(env, tmp_path) as p:
            await publish(p, PRIVATE, spec_id="spec_demo__roof")
            await publish(p, OPEN, spec_id="spec_demo__roof", asset_id="roof")
            async with reading(p, "Ana") as (ana, _), reading(p, "Ben") as (ben, _):
                leaks = {"by chat": [a["title"] for a in (await ben.rpc("asset.list", stream_id=PRIVATE)).get("assets", ())]}
                for verb, fields in (("asset.get", {}), ("asset.comments.list", {}), ("asset.read.set", {"read": True}),
                                     ("asset.comment.add", {"section_id": "s", "block_id": "b", "excerpt": "x", "body": "Ben"}),
                                     ("asset.review.set", {"review_status": "approved"}), ("asset.delete", {})):
                    reply = await ben.rpc(verb, stream_id=PRIVATE, asset_id="note", **fields)
                    leaks[verb] = reply.get("error_code") or "open"
                leaks["by item"] = [a["title"] for a in (await ben.rpc("asset.list", spec_id="spec_demo__roof"))["assets"]]
                missing = (await ben.rpc("asset.get", stream_id=PRIVATE, asset_id="nothing"))["error_code"]
                assert leaks == {**{key: missing for key in leaks}, "by chat": [], "by item": ["The roof"]}
                # It is still hers, as it was.
                assert (await ana.rpc("asset.get", stream_id=PRIVATE, asset_id="note"))["asset"]["title"] == TITLE[PRIVATE]
                assert [a["title"] for a in (await ana.rpc("asset.list", stream_id=PRIVATE))["assets"]] == [TITLE[PRIVATE]]
                assert len((await ana.rpc("asset.list", spec_id="spec_demo__roof"))["assets"]) == 2
                # An agent on the same item, the front desk and a person beside an agent's token are not its readers.
                p.assets._session_spec_ids = lambda _seat: ["spec_demo__roof"]
                token = {"stream_id": "fixture:v2-agent", "token_verified": True}
                row = await p.assets.report_row(PRIVATE, "note")
                assert not await p.assets.report_may_read("fixture:v2-agent", row)
                for auth in (token, {**token, "operator_authenticated": True, "operator_authority_source": "credential"}):
                    for verb in ("asset.get", "asset.delete"):
                        reply = await p.assets.asset({"type": verb, "request_id": "r", "stream_id": PRIVATE,
                                                      "asset_id": "note", "_auth_context": auth})
                        assert reply.get("error_code") in ("asset_not_found", "asset_unauthorized"), (verb, reply)
                # The chat's own agent keeps it.
                own = await p.assets.asset({"type": "asset.get", "request_id": "r", "asset_id": "note",
                                            "_auth_context": {"stream_id": PRIVATE, "token_verified": True}})
                assert own["type"] == "asset.get.ok", own
    run(body)
