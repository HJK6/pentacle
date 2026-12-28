"""An operator reading two combined Chats can open only the original, proved turns."""
import json

import pytest

import thread_lifecycle
from sessions import VerbError
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_direct import OPERATOR
from test_thread_plus_manual import Pane, assert_closed, assert_open, die, full_native, seat
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_spawn import (SPAWN, SpawnCtl, _native_machine, choice, clients, enable,
                               install_transcript, native_event, operator, prepare)
from thread_ledger import timeline_key

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def combined(h, client, pane, filing, reverse, *, live_merge):
    chats, turns = [], {}
    for label in ("lake", "forest"):
        result = await client.rpc(SPAWN, request_id="chat-" + label, **choice())
        tid, chat = result["thread_id"], result["chat"]
        chats.append((tid, chat))
        sid = chat["stream_id"]
        question = "The same opening.\n\n" + "Which path? " * 20 + "question-" + label
        answer = "The same answer.\n\n" + "Take this path. " * 16 + "answer-" + label
        sent = await client.rpc("send", to_stream_id=sid, request_id=label, optimistic_id=label,
                                expected_chat=dict(thread_id=tid, generation=chat["generation"]), text=question)
        assert sent.get("submission_confirmed"), sent
        turns[sid, label] = question
        if not live_merge:
            event = await native_event(h, sid, answer, "assistant", "reply-" + label)
            turns[sid, str(event)] = answer
            # The native filer needs this exact live lead until the final is filed.
            await filing.tick()
    (source, _), (target, survivor) = reversed(chats) if reverse else chats
    if live_merge:
        # Both sends already have registered origins. The filing loop hasn't run yet.
        plan = await command(h, "merge.preview", source, survivor_id=target)
        merged = await command(h, "merge", source, survivor_id=target, request_id="combine", reason="One trip",
                               expected_revision=plan["expected_revision"],
                               expected_survivor_revision=plan["expected_survivor_revision"])
        assert merged["merged_into"] == target
        sid = survivor["stream_id"]
        answer = "Combined answer. " + "Follow the path. " * 16 + "answer-survivor"
        event = await native_event(h, sid, answer, "assistant", "surviving-reply")
        turns[sid, str(event)] = answer
    await filing.tick()
    await filing.tick()
    for _, chat in chats:
        await die(h, pane, chat)
    if not live_merge:
        # One source has a recorded transfer. The other has only its confirmed closure.
        await command(h, "lead.set", chats[0][0], stream=SEAT_B, caller=seat(h, SEAT_A))
        for tid, chat in chats:
            original = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            for (stream, key), text in turns.items():
                if stream == chat["stream_id"]:
                    full_native(original, stream, key, text)
        # Today's merge guard rejects pre-existing direct tags. Keep that guard and
        # separately exercise the reader on an already combined historical ledger.
        with pytest.raises(ValueError, match="thread_merge_access_conflict"):
            await command(h, "merge.preview", source, survivor_id=target)

        def restore_membership(conn):
            with conn:
                thread_lifecycle._write(conn, source, "merged", {"source_state": "open", "survivor_id": target},
                                        OPERATOR["operator_principal"], None, survivor=target)
        await h.ledger.write(restore_membership)
    compact = await client.rpc("thread_ledger.timeline", thread=target)
    rows = {(r["subject_stream"], r["subject_id"]): r for r in compact["entries"]
            if r["subject_kind"] in ("direct_message", "direct_reply")}
    assert set(rows) == set(turns), (sorted(rows), sorted(turns))
    for key, text in turns.items():
        assert rows[key]["opening_words"] == " ".join(text.split())[:160]
        assert text.split()[-1] not in json.dumps(compact)
    return target, chats, rows, turns


def saved_status(conn, target, rows):
    # Restore authored facts already referencing the original input and reply.
    # Reading older facts must not depend on permission to author new ones.
    changes = []
    for row in rows.values():
        source = {k: row[k] for k in ("subject_kind", "subject_stream", "subject_id", "happened_at")}
        changes.append(dict(kind="decision", choice="Take the path", reason="Shorter", source=source,
                            sequence=len(changes) + 1, saved_at=row["happened_at"]))
    with conn:
        conn.execute("INSERT INTO v2_thread_status_batches VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (target, "original", "author", "original", "record", 1, len(changes),
                      changes[-1]["saved_at"], "null", json.dumps(changes)))


@pytest.mark.parametrize("reverse", [False, True], ids=["transfer-first", "closure-first"])
@pytest.mark.parametrize("case", ["live", "page", "anchor", "status", "denied", "missing",
                                  "scope"])
def test_combined_history(tmp_path, monkeypatch, reverse, case):
    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                         machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            install_transcript(h, monkeypatch)
            target, chats, rows, turns = await combined(h, client, pane, filing, reverse,
                                                       live_merge=case == "live")
            first, second = chats

            async def read(**options):
                return await client.rpc("thread_ledger.timeline", thread=target, full=True, **options)

            if case == "scope":
                with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                    await rpc(h, "timeline", dict(OPERATOR, scoped_principal=True), thread=target, full=True)
                desk = await rpc(h, "timeline", seat(h, SEAT_A), thread=target, full=True)
                assert not any(r.get("full_text") for r in desk["entries"] if r["subject_kind"].startswith("direct_"))
                await assert_open(client, target)
                assert len(h.tmux.inputs) == 2
                return
            if case == "denied":
                # Denial on the other side also applies to a one-row anchor.
                ledger.public_append_standing_checker = lambda c, source: source == first[0]
            elif case == "missing":
                def forget(conn):
                    with conn:
                        assert conn.execute("DELETE FROM v2_thread_chats WHERE thread_id=?", (second[0],)).rowcount == 1
                await h.store.submit(forget)
            elif case == "status":
                await ledger.write(lambda conn: saved_status(conn, target, rows))
                for available in (True, False):
                    ledger.public_append_standing_checker = lambda c, source: not available
                    status = await client.rpc("thread_ledger.thread.status", thread_id=target)
                    assert len(status["events"]) == len(rows)
                    for fact in status["events"] + status["current"]["decisions"]:
                        assert fact["reason"] == "Shorter"
                        assert fact["source"].get("full_text") is available
                return

            page = await read()
            assert page.get("type") == "thread_ledger.timeline.ok", page
            for key, text in turns.items():
                if case in ("denied", "missing"):
                    row, = [r for r in page["entries"] if (r["subject_stream"], r["subject_id"]) == key]
                    assert not row.get("full_text") and row["opening_words"] == rows[key]["opening_words"]
                    assert text.split()[-1] not in json.dumps(page)
                    refused = await read(limit=1, anchor_key=timeline_key(row))
                    assert refused.get("error_code") == "thread_ledger_source_unavailable"
                elif case == "anchor":
                    exact = await read(limit=1, anchor_key=timeline_key(rows[key]))
                    assert len(exact.get("entries", [])) == 1, exact
                    full_native(exact, *key, text)
                else:
                    full_native(page, *key, text)
            await (assert_closed if case in ("denied", "missing") else assert_open)(client, target)
            assert len(h.tmux.inputs) == 2

    _run(tmp_path, journey, front_desk=True)
