"""A Home picture is typed as one input, so it stays one event and proves its own send.

Callers enter real wire auth, the installed dispatcher and native ingest; only the pane is fake.
"""
import asyncio
import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from claude_jsonl_norm import normalize_claude_jsonl_records
from codex_rollout_norm import normalize_codex_rollout_record
from front_desk_digest import FrontDeskDigest
from front_desk_ingress_replay import ASSISTANT, DESK, HOST, harness
from ingest import append_ingested_event
import native_input_legacy as legacy
from queue_map import QueueMap
from tell_proof import input_origin, split_native_input
from v2_runtime import iso_now

pytestmark = pytest.mark.timeout(60)

PICTURES = [b"\x89PNG\r\n\x1a\npicture-%d" % n for n in range(3)]


class Blobs:
    def __init__(self):
        self.data = {hashlib.sha256(data).hexdigest(): data for data in PICTURES}

    async def read_verified(self, sha, *, max_bytes):
        return self.data[sha]


def pictures(count):
    return [{"key": hashlib.sha256(data).hexdigest(), "mime": "image/png", "bytes": len(data)}
            for data in PICTURES[:count]]


class World:
    """One bound desk whose native transcript is read by the real ingest path."""

    def __init__(self, h):
        self.h, self.store, self.provider = h, h["store"], h["provider"]
        h["comms"].blob_store = Blobs()
        h["composite"].thread_ledger = h["server"].thread_ledger
        self.records = []
        self.busy = False
        self.provider.user = self.typed

    def read_transcript(self, queue_map=None):
        """Prove sends from the transcript, as a local desk with running ingest does."""
        comms, paste = self.h["comms"], self.provider.paste
        comms.ingest = SimpleNamespace(local_host=HOST, generation_of=lambda row: row["session_generation"],
                                       hint=lambda *_: False)
        comms.queue_map = queue_map

        async def entered(name, text, *, on_enter=None):
            if on_enter is not None:
                on_enter(time.monotonic())
            if not self.busy:
                return await paste(name, text)
            self.provider.pastes.append(text)
            queue_map.add(DESK, text)

        self.provider.paste = entered

    async def queue_behind_a_turn(self):
        await self.store.update_session(HOST, "v2-test", provider="claude", bootstrap_state="ready")
        await self.h["sessions"].refresh()
        self.read_transcript(QueueMap())
        self.busy = True

    async def receipts(self):
        return await self.store.submit(lambda conn: [tuple(row) for row in conn.execute(
            "SELECT * FROM v2_send_receipts WHERE to_stream_id=? ORDER BY rowid", (DESK,))])

    async def typed(self, text):
        await self.ingest(self.record(text))

    async def copy_receipt(self, dispatch, request, **changed):
        """Another physical claim for the same typed text."""
        def copy(conn):
            row = dict(conn.execute("SELECT * FROM v2_send_receipts WHERE to_stream_id=? AND request_id=? "
                                    "ORDER BY rowid DESC LIMIT 1", (DESK, dispatch)).fetchone())
            row.update(request_id=request, **changed)
            if request != dispatch:
                row["receipt_id"] = "receipt-" + request
            conn.execute(f"INSERT INTO v2_send_receipts({','.join(row)}) VALUES({','.join('?' * len(row))})",
                         tuple(row.values()))
            conn.commit()
        await self.store.submit(copy)

    def record(self, text, role="user"):
        if self.busy:
            # The running turn absorbs a queued prompt and echoes it once.
            self.records.append({"type": "attachment", "uuid": "queued-echo", "timestamp": iso_now(),
                    "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": text}})
            return self.records[-1]
        record = {"type": "response_item", "timestamp": iso_now(),
                  "payload": {"type": "message", "id": f"native-{len(self.records)}", "role": role,
                              **({"phase": "final_answer"} if role == "assistant" else {}),
                              "content": [{"type": "output_text" if role == "assistant" else "input_text",
                                           "text": text}]}}
        self.records.append(record)
        return record

    async def ingest(self, record):
        async def discard(_frame):
            pass
        events = (normalize_claude_jsonl_records([record], host=HOST, session_name="v2-test")
                  if record["type"] == "attachment" else
                  normalize_codex_rollout_record(record, host=HOST, session_name="v2-test", session_id="desk-transcript"))
        for event in events:
            await append_ingested_event(self.store, discard, event, recent_limit=100)

    async def send(self, key, text, count=0):
        reply = await self.h["dispatch"]({
            "type": "send", "stream_id": ASSISTANT, "text": text, "msg_id": key,
            "request_id": "transport-" + key, "attachments": pictures(count)}, "operator")
        assert reply["type"] == "send.result", reply
        return await self.settled(key)

    async def route(self, key):
        return await self.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity=key)

    async def settled(self, key):
        for _ in range(600):
            route = await self.route(key)
            if route and route["dispatch_id"] and route["delivery_state"] not in {"pending", "intent", "queued"}:
                break
            await asyncio.sleep(.01)
        return route

    async def users(self):
        return [event for event in await self.store.fetch_session_event_tail(DESK, limit=100)
                if event["kind"] == "USER"]

    async def proofs(self, dispatch):
        return await self.store.submit(lambda conn: [row[0] for row in conn.execute(
            "SELECT DISTINCT json_extract(meta_json,'$._input_proof.proof_event_id') AS proof FROM v2_send_receipts "
            "WHERE to_stream_id=? AND request_id=? AND state='landed' AND proof IS NOT NULL", (DESK, dispatch))])

    async def assert_delivered(self, key, count, *, queued=False, state="landed"):
        """One landed receipt and one USER with the caption, owned by the operator's dispatch."""
        route = await self.route(key)
        dispatch, wire = route["dispatch_id"], json.loads(route["route_json"])["direct_envelope"]["wire_body"]
        receipt = await self.store.get_send_receipt(DESK, dispatch)
        assert (receipt["state"], receipt["delivery"], receipt["submission_confirmed"]) == ("landed", "landed", True), receipt
        assert route["delivery_state"] == state, route
        users = await self.users()
        [event] = [event for event in users if event.get("request_id") == dispatch or event["text"] == wire]
        assert event["text"] == wire and event["request_id"] == dispatch
        assert [item["key"] for item in event.get("attachments") or []] == [item["key"] for item in pictures(count)]
        projected = await self.store.project_session_events(users)
        staged = str(self.h["comms"].attachment_materializer.root)
        assert not any(staged in json.dumps(shown) or "Look at the image" in shown["text"] for shown in projected)
        if count and not queued:
            assert await self.proofs(dispatch) == [event["daemon_seq"]]
        origin = await self.store.submit(lambda conn: input_origin(conn, event, event["daemon_seq"]))
        assert origin == {"kind": "operator", "verified": True, "generation": None}

    async def answer(self, *keys):
        """The desk finds these inputs pending, classifies them and answers each."""
        dispatches = {key: (await self.route(key))["dispatch_id"] for key in keys}
        frame = {"composite_stream_id": ASSISTANT, "dispatch_id": dispatches[keys[0]]}
        pending = await self.h["dispatch"]({"type": "assistant.pending-replies", **frame}, "desk")
        assert pending.get("pending_inputs") == list(keys), pending
        classified = await self.h["dispatch"]({
            "type": "assistant.classify", "request_id": "classify:" + frame["dispatch_id"], **frame,
            "inputs": {key: {"tags": ["none"], "none_reason": "synthetic"} for key in keys}}, "desk")
        assert classified["type"] == "assistant.classify.ok", classified
        for key, dispatch in dispatches.items():
            final = await self.h["dispatch"]({
                "type": "assistant.publish", "request_id": "publish:" + dispatch, "composite_stream_id": ASSISTANT,
                "dispatch_id": dispatch, "reply_to_message_id": key, "reply_to_question_id": None,
                "publish_kind": "prose", "response_state": "final", "message": "Synthetic answer",
                "attachment_ids": [], "evidence_refs": []}, "desk")
            assert final["type"] == "assistant.publish.ok", final
        assert await self.answers() == ["Synthetic answer"] * len(keys)

    async def answers(self):
        return [event["text"] for event in await self.store.fetch_session_event_tail(ASSISTANT, limit=100)
                if event["kind"] == "ASSIST_TEXT"]


def run(tmp_path, body):
    async def go():
        async with harness(tmp_path) as h:
            world = World(h)
            await h["composite"].thread_ledger.initialize()
            await body(world)
    asyncio.run(go())


@pytest.mark.parametrize("text,count", [
    ("What is in this picture?", 1), ("", 1), ("Compare these", 3), ("Plain question", 0),
], ids=["caption", "no-caption", "several", "text-only"])
def test_home_message_typed_to_an_idle_desk_is_one_confirmed_dispatch(tmp_path, text, count):
    async def body(world):
        await world.send("home-input", text, count)
        assert len(world.provider.pastes) == 1
        assert world.provider.pastes[0].startswith("Look at the image") is bool(count)
        await world.assert_delivered("home-input", count)
        await world.answer("home-input")
        # The desk's own turn text ends the turn that this input started.
        await world.ingest(world.record("Synthetic answer", role="assistant"))
        assert await world.answers() == ["Synthetic answer"]
    run(tmp_path, body)


def test_two_equal_picture_messages_each_prove_their_own_dispatch(tmp_path):
    async def body(world):
        for key in ("first", "second"):
            await world.send(key, "Same words", 1)
        assert len(world.provider.pastes) == 2
        for key in ("first", "second"):
            await world.assert_delivered(key, 1)
        assert len(await world.users()) == 2
        await world.answer("first", "second")
    run(tmp_path, body)


@pytest.mark.parametrize("count", [1, 0], ids=["picture", "text-only"])
def test_held_context_after_a_message_settles_with_it(tmp_path, monkeypatch, count):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(world):
        world.read_transcript()
        digest = world.h["composite"].front_desk_digest
        await world.h["comms"].tell({"stream_id": DESK, "message": "receipt: candidate ready", "tell_id": "held-member"})
        await digest.tick()
        batch, = digest.offers
        await world.send("home-input", "With context", count)
        typed, = world.provider.pastes
        assert typed.startswith("Look at the image") is bool(count) and "receipt: candidate ready" in typed
        await world.assert_delivered("home-input", count)
        await world.answer("home-input")
        attempts = await world.store.submit(lambda conn: digest._attempts(conn, time.time() - 60))
        attempt, = attempts[batch]
        assert attempt["front_desk_dispatch_id"] == attempt["send_request_id"] == (await world.route("home-input"))["dispatch_id"]
        await digest.tick()
        assert (await world.store.outbound_notice_for_dedupe(batch))["delivered_at"]
    run(tmp_path, body)


@pytest.mark.parametrize("change", ["other-dispatch", "trigger-hash", "no-receipt", "other-generation", "equal-send"])
def test_held_context_stays_unproven_without_its_own_picture_send(tmp_path, monkeypatch, change):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(world):
        world.read_transcript()
        digest = world.h["composite"].front_desk_digest
        await world.h["comms"].tell({"stream_id": DESK, "message": "receipt: candidate ready", "tell_id": "held-member"})
        await digest.tick()
        batch, = digest.offers
        await world.send("home-input", "With context", 1)
        dispatch = (await world.route("home-input"))["dispatch_id"]
        attempts = await world.store.submit(lambda conn: digest._attempts(conn, time.time() - 60))
        attempt, = attempts[batch]
        assert attempt["send_request_id"] == attempt["front_desk_dispatch_id"] == dispatch
        if change == "other-dispatch":
            size = attempt["front_desk_attachment"]["trigger_bytes"]

            def claim(conn):
                route = dict(conn.execute("SELECT * FROM v2_assistant_composite_routes WHERE dispatch_id=?",
                                          (dispatch,)).fetchone())
                payload = json.loads(route["route_json"])
                payload["direct_envelope"]["wire_body"] = attempt["text"].encode()[:size].decode()
                route.update(route_id="other-route", dispatch_id="other-dispatch", input_identity="other-input",
                             input_request_id="other-request", route_json=json.dumps(payload))
                conn.execute(f"INSERT INTO v2_assistant_composite_routes({','.join(route)}) "
                             f"VALUES({','.join('?' * len(route))})", tuple(route.values()))
                conn.commit()
            await world.store.submit(claim)
        elif change == "trigger-hash":
            attempt["front_desk_attachment"]["trigger_sha256"] = "0" * 64
        elif change == "no-receipt":
            attempt["send_receipt_id"] = None
        elif change == "other-generation":
            attempt["proof_generation"] = "other-generation"
        else:
            await world.copy_receipt(dispatch, "equal-send")
        assert await world.store.submit(lambda conn: FrontDeskDigest._recipient_proof(conn, attempt)) is None
    run(tmp_path, body)


@pytest.mark.parametrize("count", [1, 0], ids=["picture", "text-only"])
def test_message_queued_behind_a_busy_desk_stays_one_dispatch(tmp_path, count):
    async def body(world):
        await world.queue_behind_a_turn()
        await world.send("home-input", "While busy", count)
        dispatch = (await world.route("home-input"))["dispatch_id"]
        assert (await world.store.get_send_receipt(DESK, dispatch))["reason"] == "provider_queued"
        assert not await world.users()
        await world.typed(world.provider.pastes[0])
        await world.assert_delivered("home-input", count, queued=True)
        await world.answer("home-input")
    run(tmp_path, body)


@pytest.mark.parametrize("count", [1, 0], ids=["picture", "text-only"])
def test_held_context_queued_with_a_message_settles_once(tmp_path, monkeypatch, count):
    """The desk looked idle, but the provider queued the input behind a running turn."""
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(world):
        await world.queue_behind_a_turn()
        digest = world.h["composite"].front_desk_digest
        await world.h["comms"].tell({"stream_id": DESK, "message": "receipt: candidate ready", "tell_id": "held-member"})
        await digest.tick()
        batch, = digest.offers
        await world.send("home-input", "While busy", count)
        typed, = world.provider.pastes
        assert "receipt: candidate ready" in typed
        dispatch = (await world.route("home-input"))["dispatch_id"]
        assert (await world.store.get_send_receipt(DESK, dispatch))["reason"] == "provider_queued"
        await digest.tick()
        assert not (await world.store.outbound_notice_for_dedupe(batch))["delivered_at"]
        await world.typed(typed)
        await world.assert_delivered("home-input", count, queued=True)
        await world.answer("home-input")
        await digest.tick()
        settled = await world.store.outbound_notice_for_dedupe(batch)
        assert settled["delivered_at"]
        await digest.tick()
        assert await world.store.outbound_notice_for_dedupe(batch) == settled
        assert world.provider.pastes == [typed]
    run(tmp_path, body)


@pytest.mark.parametrize("count", [1, 0], ids=["picture", "text-only"])
@pytest.mark.parametrize("change", ["no-stamp", "other-stamp", "equal-send", "other-dispatch", "trigger-hash",
                                    "no-receipt", "other-generation"])
def test_held_context_queued_without_its_own_send_stays_unproven(tmp_path, monkeypatch, change, count):
    """Equal text never settles a queued input. Its echo must carry this send's own receipt."""
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(world):
        await world.queue_behind_a_turn()
        digest = world.h["composite"].front_desk_digest
        await world.h["comms"].tell({"stream_id": DESK, "message": "receipt: candidate ready", "tell_id": "held-member"})
        await digest.tick()
        batch, = digest.offers
        await world.send("home-input", "While busy", count)
        await world.typed(world.provider.pastes[0])
        dispatch = (await world.route("home-input"))["dispatch_id"]
        attempts = await world.store.submit(lambda conn: digest._attempts(conn, time.time() - 60))
        attempt, = attempts[batch]
        event, = await world.users()

        def proof(conn):
            return FrontDeskDigest._recipient_proof(conn, attempt)
        assert await world.store.submit(proof) == event["daemon_seq"]

        def restamp(conn, **owner):
            stored = json.loads(conn.execute("SELECT event_json FROM session_event_tail WHERE event_id=?",
                                             (event["daemon_seq"],)).fetchone()[0])
            assert (stored.pop("request_id"), stored.pop("receipt_id")) == (dispatch, attempt["send_receipt_id"])
            encoded = json.dumps({**stored, **owner})
            conn.execute("UPDATE session_event_tail SET event_json=?,event_key=? WHERE event_id=?",
                         (encoded, hashlib.sha256(encoded.encode()).hexdigest(), event["daemon_seq"]))
            conn.commit()
        if change == "no-stamp":
            await world.store.submit(restamp)
        elif change == "other-stamp":
            await world.copy_receipt(dispatch, "other-send", wire_digest="0" * 64, meta_json="{}")
            await world.store.submit(lambda conn: restamp(conn, request_id="other-send", receipt_id="receipt-other-send"))
        elif change == "equal-send":
            await world.copy_receipt(dispatch, "equal-send")
        elif change == "other-dispatch":
            attempt["front_desk_dispatch_id"] = "other-dispatch"
        elif change == "trigger-hash":
            attempt["front_desk_attachment"]["trigger_sha256"] = "0" * 64
        elif change == "no-receipt":
            attempt["send_receipt_id"] = None
        else:
            attempt["proof_generation"] = "other-generation"
        assert await world.store.submit(proof) is None
    run(tmp_path, body)


def test_restart_between_input_and_ingest_still_proves_the_picture(tmp_path):
    async def body(world):
        async def unread(text):
            world.record(text)
        world.provider.user = unread
        await world.send("home-input", "Across a restart", 1)
        world.store.stop()
        world.store.start()
        await world.h["sessions"].refresh()
        await world.ingest(world.records[0])
        # A late landing leaves the route itself pending, as it does for text.
        await world.assert_delivered("home-input", 1, state="committed_pending")
        assert len(await world.users()) == 1
    run(tmp_path, body)


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
def test_rereading_a_proved_picture_adds_nothing(tmp_path, busy):
    async def body(world):
        if busy:
            await world.queue_behind_a_turn()
        await world.send("home-input", "Read twice", 1)
        if busy:
            await world.typed(world.provider.pastes[0])
        before = await world.users(), await world.receipts()
        world.store.stop()
        world.store.start()
        await world.h["sessions"].refresh()
        await world.ingest(world.records[-1])
        assert (await world.users(), await world.receipts()) == before
        await world.assert_delivered("home-input", 1, queued=busy)
        await world.answer("home-input")
    run(tmp_path, body)


@pytest.mark.parametrize("shape", ["second-delivery", "typed-around", "peer-quote", "two-owners", "not-landed", "saved-cuts"])
def test_other_inputs_holding_a_dispatch_keep_their_cuts(tmp_path, shape):
    """Only the complete text of exactly one pending picture send stays whole."""
    async def body(world):
        async def lost(_text):
            pass
        world.provider.user = lost
        await world.send("home-input", "Original", 1)
        typed, = world.provider.pastes
        dispatch = (await world.route("home-input"))["dispatch_id"]
        text, whole = typed, False
        if shape in {"second-delivery", "peer-quote"}:
            peer = "Unrelated note" if shape == "second-delivery" else typed
            world.provider.paste = world.h["original_paste"]
            sent = await world.h["dispatch"]({"type": "tell", "to_stream_id": DESK, "tell_id": "peer-note",
                                              "from_stream_id": HOST + ":peer", "message": "BLOCKER: " + peer}, "peer")
            assert sent["type"] == "tell.ok", sent
            text = world.provider.pastes[-1]
            assert text != typed
            if shape == "second-delivery":
                text = typed + "\n" + text
            else:
                whole = True
        elif shape == "typed-around":
            text = "Before you start: " + typed
        elif shape == "two-owners":
            await world.copy_receipt(dispatch, "second-owner")
        elif shape == "not-landed":
            await world.copy_receipt(dispatch, dispatch, state="not_landed", delivery="not_landed")
        event = {"stream_id": DESK, "provider": "codex", "kind": "USER", "text": text, "timestamp": iso_now(),
                 "raw": {"jsonl_record_uuid": "native-mixed", "jsonl_event_index": 0}}
        if shape == "saved-cuts":
            def save(conn):
                for index, segment in enumerate(legacy.split_native_input(conn, event)):
                    encoded = json.dumps(segment)
                    conn.execute("INSERT INTO session_event_tail(stream_id,session_created_at,event_key,event_json,"
                                 "event_ts,recorded_at,identity) SELECT ?,created_at,?,?,?,1,? FROM sessions "
                                 "WHERE host=? AND session_name='v2-test'",
                                 (DESK, encoded, encoded, event["timestamp"], f"saved:{index}", HOST))
                conn.commit()
            await world.store.submit(save)
        expected, actual = await world.store.submit(lambda conn: (
            legacy.split_native_input(conn, event), split_native_input(conn, event)))
        assert actual == expected
        assert (len(actual) == 1) is whole
    run(tmp_path, body)


@pytest.mark.parametrize("count", [1, 0], ids=["picture", "text-only"])
@pytest.mark.parametrize("map_first", [False, True], ids=["echo-first", "map-first"])
def test_held_early_queue_echo_settles_once(tmp_path, monkeypatch, count, map_first):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(world):
        await world.queue_behind_a_turn()
        comms = world.h["comms"]
        desk = world.h["composite"]
        digest = desk.front_desk_digest
        await comms.tell({"stream_id": DESK, "message": "receipt: candidate ready", "tell_id": "held-member"})
        await digest.tick()
        batch, = digest.offers

        async def immediate_echo(name, text, *, on_enter=None):
            if on_enter is not None:
                on_enter(time.monotonic())
            world.provider.pastes.append(text)
            if map_first:
                comms.queue_map.add(DESK, text)
            await world.typed(text)  # structured queued_command before final receipt

        world.provider.paste = immediate_echo
        await world.send("home-input", "While busy", count)
        typed, = world.provider.pastes
        assert "receipt: candidate ready" in typed
        if not map_first:
            comms.queue_map.add(DESK, typed)
        dispatch = (await world.route("home-input"))["dispatch_id"]
        event, = await world.users()
        assert event["raw"]["subtype"] == "queued-command"
        receipt = await world.store.get_send_receipt(DESK, dispatch)
        assert (event["request_id"], event["receipt_id"]) == (dispatch, receipt["receipt_id"])
        assert receipt["state"] == "landed" and receipt["submission_confirmed"]
        await desk.reconcile_direct_delivery([dispatch])
        await digest.tick()
        await world.ingest(world.records[0])
        await digest.tick()
        batch_row = await world.store.outbound_notice_for_dedupe(batch)
        assert batch_row["delivered_at"], (receipt.get("reason"), await world.proofs(dispatch))
        await digest.tick()
        assert await world.store.outbound_notice_for_dedupe(batch) == batch_row
        assert world.provider.pastes == [typed]
    run(tmp_path, body)


@pytest.mark.parametrize("count", [1, 0], ids=["picture", "text-only"])
def test_late_queued_dispatch_is_classifiable_after_reconciliation(tmp_path, count):
    async def body(world):
        await world.queue_behind_a_turn()

        async def delayed(name, text, *, on_enter=None):
            if on_enter is not None:
                on_enter(time.monotonic())
            world.provider.pastes.append(text)

        world.provider.paste = delayed
        route = await world.send("home-input", "Late queued input", count)
        assert route["delivery_state"] == "committed_pending"
        dispatch = route["dispatch_id"]
        typed, = world.provider.pastes
        world.h["comms"].queue_map.add(DESK, typed)
        await world.typed(typed)
        event, = await world.users()
        assert event["raw"]["subtype"] == "queued-command"
        assert event["request_id"] == dispatch
        desk = world.h["composite"]
        await desk.reconcile_direct_delivery([dispatch])
        await desk.reconcile_direct_delivery([dispatch])
        receipt = await world.store.get_send_receipt(DESK, dispatch)
        assert receipt["receipt_id"] == event["receipt_id"]
        assert receipt["state"] == "landed" and receipt["submission_confirmed"]
        assert (await world.route("home-input"))["delivery_state"] == "landed"
        await world.answer("home-input")
        assert world.provider.pastes == [typed]
    run(tmp_path, body)


@pytest.mark.parametrize("count,held", [(1, False), (1, True), (0, True)], ids=["picture", "held-picture", "held-text"])
@pytest.mark.parametrize("stamp", ["own", "none", "other"])
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_late_input_longer_than_its_envelope_needs_its_own_stamp(tmp_path, monkeypatch, count, held, stamp, provider):
    monkeypatch.setenv("PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE", "on")

    async def body(world):
        await world.queue_behind_a_turn()
        if provider == "codex":  # Codex has no queued form: its late input is an ordinary record.
            await world.store.update_session(HOST, "v2-test", provider="codex")
            await world.h["sessions"].refresh()
            world.busy = False
        comms, desk = world.h["comms"], world.h["composite"]
        if held:
            await comms.tell({"stream_id": DESK, "message": "receipt: candidate ready", "tell_id": "held-member"})
            await desk.front_desk_digest.tick()

        async def delayed(name, text, *, on_enter=None):
            if on_enter is not None:
                on_enter(time.monotonic())
            world.provider.pastes.append(text)

        world.provider.paste = delayed
        route = await world.send("home-input", "Late queued input", count)
        assert route["delivery_state"] == "committed_pending"
        typed, = world.provider.pastes
        assert ("receipt: candidate ready" in typed) is held
        if provider == "claude":
            comms.queue_map.add(DESK, typed)
        await world.typed(typed)
        event, = await world.users()

        def restamp(conn):
            stored = json.loads(conn.execute("SELECT event_json FROM session_event_tail WHERE event_id=?",
                                             (event["daemon_seq"],)).fetchone()[0])
            assert stored.pop("request_id") == route["dispatch_id"] and stored.pop("receipt_id")
            if stamp == "other":
                stored.update(request_id="other-send", receipt_id="receipt-other-send")
            encoded = json.dumps(stored)
            conn.execute("UPDATE session_event_tail SET event_json=?,event_key=? WHERE event_id=?",
                         (encoded, hashlib.sha256(encoded.encode()).hexdigest(), event["daemon_seq"]))
            conn.commit()
        if stamp != "own":
            await world.store.submit(restamp)
        await desk.reconcile_direct_delivery([route["dispatch_id"]])
        state = (await world.route("home-input"))["delivery_state"]
        assert state == ("landed" if stamp == "own" else "committed_pending")
        assert world.provider.pastes == [typed]
    run(tmp_path, body)


# Append to tests/test_home_picture_delivery.py in a disposable candidate copy.
@pytest.mark.parametrize("count", [0, 1], ids=["bare", "picture"])
@pytest.mark.parametrize("side", [False, True], ids=["primary", "sidechain"])
def test_direct_recovery_requires_a_primary_user(tmp_path, count, side):
    async def body(world):
        await world.queue_behind_a_turn()

        async def delayed(name, text, *, on_enter=None):
            if on_enter is not None:
                on_enter(time.monotonic())
            world.provider.pastes.append(text)

        world.provider.paste = delayed
        route = await world.send("home-input", "Late input", count)
        assert route["delivery_state"] == "committed_pending"
        dispatch = route["dispatch_id"]
        typed, = world.provider.pastes

        async def discard(_frame):
            pass

        record = {"type": "user", "uuid": "late-user", "timestamp": iso_now(),
                  "isSidechain": side, "message": {"role": "user", "content": typed}}
        [user] = normalize_claude_jsonl_records([record], host=HOST, session_name="v2-test")
        assert user["kind"] == "USER" and user["raw"]["is_sidechain"] is side
        await append_ingested_event(world.store, discard, user, recent_limit=100)
        event, = await world.users()
        assert event["raw"]["is_sidechain"] is side
        await world.h["composite"].reconcile_direct_delivery([dispatch])
        actual = (await world.route("home-input"))["delivery_state"]
        assert actual == ("committed_pending" if side else "landed"), (actual, event.get("request_id") == dispatch)
    run(tmp_path, body)
