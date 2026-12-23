"""Wire-level privacy and replay across a superseding recovery."""
import json

import pytest

from test_assistant_composite_addressing import _run, SEAT_A
from test_thread_brief import OPERATOR, GOAL, LANE
from test_thread_composer import begin, desk_exchange
from test_thread_direct import (
    INPUT, close_lead, direct, install_fake_launcher, install_transcript, prepare, start_args,
)
from test_thread_lead_delivery import mode

pytestmark = [pytest.mark.usefixtures("virtual_submission_clock"), pytest.mark.retired_evolution_path]


async def wire(h, action, auth, **args):
    return await h.server.thread_ledger.handle({"type": "thread_ledger.thread." + action,
                                                 "_auth_context": auth, **args})


@pytest.mark.parametrize("role", ["desk", "other"])
@pytest.mark.parametrize("action", ["show", "list", "open"])
def test_non_owner_sees_only_private_thread_label_and_state(tmp_path, monkeypatch, role, action):
    async def body(h):
        _, start = await begin(h, monkeypatch)
        tid, lead = start["thread_id"], start["lead"]
        await mode(h, "on")
        await desk_exchange(h, tid, classify=True)
        await wire(h, "file", OPERATOR, thread_id=tid, home_lane=LANE, goal=GOAL, expected_filing=0)
        own = await wire(h, "show", OPERATOR, thread_id=tid, include_context=True)
        assert own["lead"] == lead and own["filing"]["goal"] == GOAL
        assert own["delivery"] and lead["generation"] in own["text"]
        assert "held" in own and "returned" in own
        desk = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        other = desk if role == "desk" else dict(OPERATOR, operator_principal="operator:other")
        args = {"include_context": True}
        if action == "show":
            args["thread_id"] = tid
        if action == "open":
            key = await h.store.read_feature(lambda c: c.execute(
                "SELECT request_id FROM v2_threads WHERE thread_id=?", (tid,)).fetchone()[0])
            args.update(request_id=key, title="Replayed")
        shared = await wire(h, action, other, **args)
        item = shared["threads"][0] if action == "list" else shared
        assert item["thread_id"] == tid and item["state"] == "open" and item["title"] == "Private thread"
        encoded = json.dumps(shared)
        sensitive = {"lead", "lead_qualifies", "delivery", "held", "returned", "filing", "question_context"}
        assert not sensitive.intersection(item)
        assert all(marker not in encoded for marker in (lead["stream_id"], lead["generation"], GOAL, LANE, INPUT))
        assert shared["text"] == f"{tid} open Private thread"
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("initial_sent", [True, False])
def test_start_replay_after_recovery_returns_current_view_without_original_effects(tmp_path, monkeypatch, initial_sent):
    async def body(h):
        await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        args = start_args()
        if initial_sent:
            started = await direct(h, "start", args)
        else:
            async def interrupted(msg):
                raise ConnectionError("lost before first send")
            with monkeypatch.context() as patch:
                patch.setattr(h.comms, "send", interrupted)
                with pytest.raises(ConnectionError):
                    await direct(h, "start", args)
            tid = (await wire(h, "list", OPERATOR))["threads"][0]["thread_id"]
            started = await direct(h, "show", {"thread_id": tid})
        tid, first = started["thread_id"], started["lead"]
        await close_lead(h, first)
        replacement = await direct(h, "recover", dict(thread_id=tid, expected_lead=first,
                                   request_id=args["request_id"], input=args["input"]))
        assert replacement["lead"] != first and replacement["pending"]
        before = list(h.tmux.inputs)
        replay = await direct(h, "start", args)
        assert replay["lead"] == replacement["lead"] and replay["turns"] == replacement["turns"]
        assert len(calls) == 2 and h.tmux.inputs == before
    _run(tmp_path, body, front_desk=True)


def test_shared_lead_change_history_does_not_render_private_binding(tmp_path, monkeypatch):
    async def body(h):
        filing, start = await begin(h, monkeypatch)
        tid, lead = start["thread_id"], start["lead"]
        await filing.tick()
        desk = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        history = await h.server.thread_ledger.handle(dict(type="thread_ledger.timeline", thread=tid, full=True,
                                                           _auth_context=desk))
        changes = [entry for entry in history["entries"] if entry["entry_kind"] == "thread_event"]
        assert any(row["detail"] == "lead_set" for row in changes)
        assert not any(lead["stream_id"] in json.dumps(row) for row in history["entries"] if row["entry_kind"] != "thread_event")
        assert lead["generation"] not in json.dumps(history)
        assert lead["stream_id"] not in json.dumps(changes)
        owner = await h.server.thread_ledger.handle(dict(type="thread_ledger.timeline", thread=tid,
                                                         full=True, _auth_context=OPERATOR))
        assert lead["generation"] in json.dumps(owner)
        assert any(row["entry_kind"] == "direct_message" for row in owner["entries"])
        assert lead["stream_id"] not in json.dumps(history)
    _run(tmp_path, body, front_desk=True)
