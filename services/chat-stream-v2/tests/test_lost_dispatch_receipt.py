"""An operator message that reached the seat is settled from the seat's transcript when its receipt is lost."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
from unittest.mock import patch

import pytest

from assistant_composite import AssistantComposite
from claude_jsonl_norm import normalize_claude_jsonl_record
from codex_rollout_norm import normalize_codex_rollout_records
import comms as comms_module
from ingest import append_ingested_event
from store import Store, physical_send_user_occurrence
from test_assistant_batch_recovery import prepare
from test_assistant_owed import auth, reply
from test_assistant_prose_mirror import ASSISTANT, ROOT, _config
from test_send_semantics import _new_comms
from test_send_transcript_proof import SilentTmux

HOST, NAME = ROOT.split(":")
WAITING = "recovery_delivery_evidence_required"


@pytest.fixture(autouse=True)
def short_proof_wait(monkeypatch):
    monkeypatch.setattr(comms_module, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.015)


class Daemon:
    """One daemon life over the shared database: real store, send path and composite; the pane is silent."""

    def __init__(self, path, tmux, *, receipts):
        self.tmux, self.receipts = tmux, receipts
        with (patch("test_send_semantics.Store", lambda _: Store(str(path / "sessions.db"))),
              patch("test_send_semantics.HOST", HOST)):
            self.comms, self.store, self.sessions = _new_comms(tmux, path)
        self.pasted = asyncio.Event()

    async def start(self, provider):
        row = await self.store.fetch_session(HOST, NAME)
        if row is None:
            await self.sessions.open(HOST, NAME, provider=provider, pane_pid="4242")
            row = await self.store.fetch_session(HOST, NAME)
        await self.sessions.refresh()
        self.generation = row["session_generation"]
        config = replace(_config(self.generation), strict_publication_default=True)
        self.composite = AssistantComposite(self.store, config=config, dispatch=self.dispatch)
        await self.composite.ensure_projection()
        await prepare(self)

    async def dispatch(self, route):
        envelope = json.loads(route["route_json"])["direct_envelope"]
        result = await self.comms.send_assistant_backend({
            "host": HOST, "session_name": NAME, "text": envelope["wire_body"], "attachments": [],
            "request_id": route["dispatch_id"], "optimistic_id": route["dispatch_id"],
            "from_stream_id": ASSISTANT, "_assistant_expected_generation": route["route_target_generation"]})
        self.pasted.set()
        if not self.receipts:
            await asyncio.Event().wait()  # The daemon stops here: pasted, no receipt on the route.
        return result

    async def message(self, key):
        self.pasted.clear()
        await self.composite.accept_input({"message": "Same question", "msg_id": key, "request_id": key},
                                          operator_principal="operator:fixture")
        await asyncio.wait_for(self.pasted.wait(), 5)
        if self.receipts:
            await asyncio.gather(*self.composite._dispatch_tasks)
        return await self.route(key)

    async def route(self, key):
        return await self.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity=key)

    async def state(self, key):
        route = await self.route(key)
        return route["delivery_state"], route["error_code"]

    async def committed(self, frame):
        # As main.py's chat_commit_observer, which the server calls for every chat.event frame.
        if frame.get("type") == "chat.event":
            self.composite.observe_direct_delivery(frame.get("event") or {})

    async def ingest(self, event):
        seq = await append_ingested_event(self.store, self.committed, event, recent_limit=100)
        await self.settle()
        return seq

    async def settle(self):
        # One pass of run_direct_delivery_reconciliation, the task main.py starts (woken by
        # an observed input, else every 120 s), run here in line so each assertion sees its result.
        ids, self.composite._direct_delivery_ids = self.composite._direct_delivery_ids, set()
        await self.composite.reconcile_direct_delivery(ids or None)

    async def pending(self, route):
        return (await self.composite.pending_replies(
            dict(dispatch_id=route["dispatch_id"], _auth_context=auth(self)), actor_stream_id=ROOT))["pending_inputs"]


@asynccontextmanager
async def daemon(path, tmux, provider="claude", *, receipts=False):
    life = Daemon(path, tmux, receipts=receipts)
    try:
        await life.start(provider)
        yield life
    finally:
        await life.composite.stop()
        life.store.stop()


def native(route, shape="claude", *, text=None, uuid=None):
    """The provider's own record of the paste, through its real normalizer."""
    text = text or json.loads(route["route_json"])["direct_envelope"]["wire_body"]
    uuid = uuid or "record-" + route["input_identity"]
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if shape in ("codex", "codex_agent"):
        payload = ({"type": "message", "role": "user"} if shape == "codex" else
                   {"type": "agent_message", "author": "/root/helper", "recipient": "/root"})
        event, = normalize_codex_rollout_records([{
            "timestamp": stamp, "type": "response_item", "payload": {
                **payload, "id": uuid, "content": [{"type": "input_text", "text": text}]},
        }], host=HOST, session_name=NAME)
        return event
    record = {"uuid": uuid, "sessionId": "fixture-session", "timestamp": stamp, "isSidechain": False}
    if shape == "queued":
        record.update(type="attachment", attachment={
            "type": "queued_command", "origin": {"kind": "human"}, "prompt": text})
    else:
        record.update(type="user", message={"role": "user", "content": [{"type": "text", "text": text}]})
    event, = normalize_claude_jsonl_record(record, host=HOST, session_name=NAME)
    return event


def run(body):
    asyncio.run(asyncio.wait_for(body(), 60))


@pytest.mark.parametrize("shape", ["claude", "queued", "codex"])
@pytest.mark.parametrize("ingested", ["after_restart", "before_stop"])
def test_a_message_pasted_before_the_stop_is_listed_and_answered_after_it(tmp_path, shape, ingested):
    async def body():
        tmux, provider = SilentTmux(), "codex" if shape == "codex" else "claude"
        async with daemon(tmp_path, tmux, provider) as first:
            route = await first.message("one")
            assert await first.state("one") == ("intent", None)
            if ingested == "before_stop":
                assert await first.ingest(native(route, shape))
                assert await first.state("one") == ("intent", None)  # The live attempt still owns it.
        async with daemon(tmp_path, tmux, provider) as second:
            await second.composite.recover()
            if ingested == "after_restart":
                assert await second.state("one") == ("uncertain", WAITING)
                assert await second.pending(route) == []
                await second.ingest(native(route, shape))
            assert await second.state("one") == ("landed", None)
            assert await second.pending(route) == ["one"]
            classified = await second.composite.classify(dict(
                dispatch_id=route["dispatch_id"], request_id="pass", _auth_context=auth(second),
                inputs={"one": {"tags": ["issue"]}}), actor_stream_id=ROOT)
            group, = classified["pass"]["reply_sets"]
            answer = await second.composite.publish(
                reply(second, route, reply_set=group["digest"], owes="none"), actor_stream_id=ROOT)
            assert answer["event_id"]
            assert len(tmux.pastes) == 1
    run(body)


def test_a_late_proof_settles_a_pending_receipt_without_a_restart(tmp_path):
    async def body():
        tmux = SilentTmux()
        async with daemon(tmp_path, tmux, receipts=True) as life:
            route = await life.message("one")
            assert await life.state("one") == ("committed_pending", None)
            await life.ingest(native(route, "queued"))
            assert await life.state("one") == ("landed", None)
            assert await life.pending(route) == ["one"] and len(tmux.pastes) == 1
    run(body)


@pytest.mark.parametrize("receipt", ["landed", "committed_pending"])
@pytest.mark.parametrize("proof_first", [True, False])
def test_a_receipt_and_the_proof_arrive_together(tmp_path, receipt, proof_first):
    async def body():
        tmux = SilentTmux()
        async with daemon(tmp_path, tmux) as life:
            route = await life.message("one")

            async def record():
                applied = await life.composite._update_route(
                    route["route_id"], routing_state="resolved", delivery_state=receipt, error_code=None,
                    expected_dispatch_id=route["dispatch_id"], expected_delivery_state="intent",
                    expected_route_target=ROOT, expected_route_target_generation=life.generation)
                await life.settle()  # The reconciliation task's next pass.
                return applied

            async def prove():
                await life.ingest(native(route))
            landed = []
            for step in (prove, record) if proof_first else (record, prove):
                await step()
                landed.append(json.loads((await life.route("one"))["route_json"])["timings"].get("landed_at"))
            assert await life.state("one") == ("landed", None)
            assert landed[-1] and (landed[0] in (None, landed[-1]))
            # A second look at the same record, or a receipt that comes too late, changes nothing.
            settled = await life.route("one")
            await prove()
            assert await record() is None
            assert await life.route("one") == settled and len(tmux.pastes) == 1
    run(body)


@pytest.mark.parametrize("case, provider", [
    (case, provider) for provider in ("claude", "codex")
    for case in ("no_paste_record", "part_of_the_text", "quoted_by_a_peer", "pasted_twice")
] + [("sent_by_another_agent", "codex")])
def test_without_one_exact_record_the_message_stays_uncertain(tmp_path, case, provider):
    async def body():
        tmux = SilentTmux()
        async with daemon(tmp_path, tmux, provider) as first:
            route = await first.message("one")
        wire = json.loads(route["route_json"])["direct_envelope"]["wire_body"]
        async with daemon(tmp_path, tmux, provider) as second:
            await second.composite.recover()
            if case == "part_of_the_text":  # An attachment message is recorded in pieces.
                await second.ingest(native(route, provider, text=wire.split("\nPublication contract:")[0]))
                await second.ingest(native(route, provider, text="Same question", uuid="caption"))
            elif case == "quoted_by_a_peer":
                peer = f"{HOST}:peer"
                await second.sessions.open(HOST, "peer", provider="claude")
                row = await second.store.fetch_session(HOST, "peer")
                await second.comms.send({
                    "stream_id": ROOT, "message": "Look at this:\n" + wire, "request_id": "peer-quote",
                    "from_stream_id": peer, "_auth_context": {
                        "token_verified": True, "stream_id": peer, "session_generation": row["session_generation"]}})
                await second.ingest(native(route, provider, text=tmux.pastes.pop()))
            elif case == "pasted_twice":
                with patch.object(second.composite, "reconcile_direct_delivery"):
                    await second.ingest(native(route, provider))
                await second.ingest(native(route, provider, uuid="again"))
            elif case == "sent_by_another_agent":
                await second.ingest(native(route, "codex_agent"))
            await second.composite.recover()
            assert await second.state("one") == ("uncertain", WAITING)
            assert await second.pending(route) == [] and len(tmux.pastes) == 1
    run(body)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_the_same_words_sent_twice_settle_only_the_recorded_one(tmp_path, provider):
    async def body():
        async with daemon(tmp_path, SilentTmux(), provider, receipts=True) as life:
            one, _two = await life.message("one"), await life.message("two")
            await life.ingest(native(one, provider))
            assert await life.state("one") == ("landed", None)
            assert await life.state("two") == ("committed_pending", None)
            await life.composite.recover()
            assert await life.state("two") == ("uncertain", WAITING)
    run(body)


def test_two_pastes_recorded_as_one_turn_both_count(tmp_path):
    async def body():
        async with daemon(tmp_path, SilentTmux(), receipts=True) as life:
            routes = [await life.message("one"), await life.message("two")]
            wires = [json.loads(route["route_json"])["direct_envelope"]["wire_body"] for route in routes]
            await life.ingest(native(routes[0], text="\n".join(wires)))
            assert [await life.state(key) for key in ("one", "two")] == [("landed", None)] * 2
    run(body)


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("case", ["another_generation", "transferred", "closed_target"])
def test_whoever_took_the_message_first_keeps_it(tmp_path, case, provider):
    async def body():
        async with daemon(tmp_path, SilentTmux(), provider) as life:
            route = await life.message("one")
            await life.composite.recover()

            async def change(sql, *params):
                await life.store.submit(lambda conn: (conn.execute(
                    f"UPDATE v2_assistant_composite_routes SET {sql} WHERE route_id=?",
                    (*params, route["route_id"])), conn.commit()))
            if case == "another_generation":
                await change("route_target_generation='older'")
            elif case == "transferred":  # What a committed host transfer leaves behind.
                await change("route_target='fixture-root:next',route_target_generation='next',"
                             "delivery_state='intent',error_code=NULL")
            else:
                await life.store.fail_closed_assistant_routes(
                    stream_id=ASSISTANT, target_stream_id=ROOT, target_generation=life.generation)
            before = await life.route("one")
            await life.ingest(native(route, provider))
            assert await life.route("one") == before
    run(body)


def test_exact_proof_also_settles_a_message_whose_dispatch_raised(tmp_path):
    async def body():
        async with daemon(tmp_path, SilentTmux()) as life:
            route = await life.message("one")
            await life.composite.recover()
            await life.store.submit(lambda conn: (conn.execute(
                "UPDATE v2_assistant_composite_routes SET error_code='dispatch_exception:VerbError' WHERE route_id=?",
                (route["route_id"],)), conn.commit()))
            await life.ingest(native(route))
            assert await life.state("one") == ("landed", None)
    run(body)


def test_only_claude_has_a_queued_input_form(tmp_path):
    from tell_proof import is_primary_input, is_structured_claude_queued_user

    async def body():
        async with daemon(tmp_path, SilentTmux(), "codex") as life:
            route = await life.message("one")
            assert is_structured_claude_queued_user(native(route, "queued"))
            event = native(route, "codex")
            event["raw"]["subtype"] = "queued-command"
            assert is_primary_input(event) and not is_structured_claude_queued_user(event)
            await life.composite.recover()
            await life.ingest(event)
            assert await life.state("one") == ("uncertain", WAITING)
    run(body)


def test_only_the_named_dispatch_may_claim_its_own_text(tmp_path):
    """Without the argument an operator dispatch's text proves nothing, as before."""
    from store import _history_lifecycle_conn, _physical_send_rows, _proved_send_user_conn
    from store_routing import direct_dispatch_user_proof
    from tell_proof import send_proofs

    async def body():
        async with daemon(tmp_path, SilentTmux()) as life:
            route = await life.message("one")
            with patch.object(life.composite, "reconcile_direct_delivery"):
                await life.ingest(native(route))  # Recorded, but not settled yet.
            receipt = await life.store.get_send_receipt(ROOT, route["dispatch_id"])
            wire = json.loads(route["route_json"])["direct_envelope"]["wire_body"]

            def occurrence(conn, **named):
                deliveries = [data["delivery"] for data, _ in send_proofs(
                    conn, ROOT, wire, scope=_history_lifecycle_conn(conn, ROOT, None))]
                delivery, = [d for d in deliveries if d["_send_request_id"] == route["dispatch_id"]]
                physical = _physical_send_rows(conn, ROOT, (route["dispatch_id"], receipt["receipt_id"]))
                return _proved_send_user_conn(conn, physical[0], delivery, deliveries, **named)
            assert await life.store.submit(occurrence) is None
            assert await life.store.submit(
                lambda conn: occurrence(conn, direct_dispatch_id="assistant-direct-other")) is None
            assert await life.store.submit(
                lambda conn: occurrence(conn, direct_dispatch_id=route["dispatch_id"])) is not None
            assert receipt["submission_confirmed"] is False
            other = dict(await life.route("one"), dispatch_id="assistant-direct-unknown")
            assert await life.store.submit(lambda conn: direct_dispatch_user_proof(conn, other)) is None
    run(body)
