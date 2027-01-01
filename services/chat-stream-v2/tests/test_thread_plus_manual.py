"""A replaced Chat keeps its history, and the operator keeps the thread's ordinary composer."""
import asyncio
import json
import time

import pytest

import test_send_semantics
import thread_tags as tags
import thread_organization
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_direct import close_lead
from test_thread_overlap import restart
from test_thread_record import opened, rpc
from test_thread_registry import command
from test_thread_spawn import (SPAWN, SpawnCtl, _native_machine, _TokenTmux, choice, clients, enable,
                               install_transcript, native_event, operator, prepare)
from test_thread_work_notice import drain, notices
from thread_reply_duty import return_due
from v2_runtime import iso_now

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


FIRST = "Opening line.\n\n" + "A longer question " * 13 + "END-FIRST"
REPLY = "Original answer.\n\n" + "A longer answer " * 13 + "END-ANSWER"
OUTSTANDING = "Keep this exact first line.\n\n" + "middle phrase " * 15 + "Critical last line."


def full_native(page, sid, key, text):
    assert all(value is not None for entry in page["entries"] for value in entry.values())
    row, = [r for r in page["entries"] if r["subject_stream"] == sid and r["subject_id"] == key]
    assert row["opening_words"] == " ".join(text.split())[:160]
    assert row.get("text") == text and row["full_text"] is True
    assert text in page["text"]


def previews(page):
    assert any(r["subject_kind"].startswith("direct_") for r in page["entries"]), page
    assert not any(r.get("full_text") for r in page["entries"] if r["subject_kind"].startswith("direct_"))
    assert not any(end in json.dumps(page) for end in ("END-FIRST", "END-ANSWER", "Critical last line."))


async def keeps_its_turns(client, tid, sid, answer, *, message=True):
    """The answer was filed while its run could be proved. Later damage, or another run of that name, takes nothing."""
    page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    full_native(page, sid, str(answer), REPLY)
    if message:
        full_native(page, sid, "first", FIRST)
    else:
        # The filed message itself points at the wrong receipt.
        assert not any(row.get("full_text") for row in page["entries"] if row["subject_id"] == "first")
        assert "END-FIRST" not in json.dumps(page)


async def deny_unverified(h, client, tid, sid, answer, case):
    if case == "moved":
        other = await opened(h, "Unrelated thread")
        for subject in ("direct_message:first", f"direct_reply:{answer}"):
            await rpc(h, "tag.remove", subject=subject, stream=sid, tag="thread:" + tid)
            await rpc(h, "tag.add", subject=subject, stream=sid, tag="thread:" + other)
        previews(await client.rpc("thread_ledger.timeline", thread=other, full=True))
        return
    if case == "hidden":
        await h.store.update_session(*sid.split(":"), visibility="hidden")
    else:
        def corrupt(conn):
            with conn:
                if case == "generation":
                    conn.execute("UPDATE v2_session_generations SET generation='unrelated' WHERE host=? AND session_name=?",
                                 sid.split(":"))
                elif case == "pointer":
                    # Another real receipt for this very request is still the wrong pointer.
                    claim = tags.receipt_rows(conn, "first", sid).fetchone()
                    conn.execute("""UPDATE v2_thread_entries SET pointer_json=json_set(pointer_json,'$.receipt_rowid',?)
                        WHERE subject_kind='direct_message' AND subject_stream=? AND subject_id='first'""",
                        (claim["receipt_rowid"], sid))
                elif case == "reply-pointer":
                    conn.execute("""UPDATE v2_thread_entries SET pointer_json=json_set(pointer_json,'$.session_created_at','other')
                        WHERE subject_kind='direct_reply' AND subject_stream=?""", (sid,))
        await h.store.submit(corrupt)
    if case == "hidden" and (await h.store.fetch_session(*sid.split(":")))["status"] == "closed":
        previews(await client.rpc("thread_ledger.timeline", thread=tid, full=True))
        return
    await keeps_its_turns(client, tid, sid, answer, message=case != "pointer")


async def deny_retained(h, ledger, client, tid, sid, answer, monkeypatch, case):
    """Damage one piece of the archived newest generation's evidence."""
    def damage(conn):
        import sqlite3
        host, name = sid.split(":")
        generation = conn.execute("SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?",
                                  (host, name)).fetchone()[0]
        history = {"missing": "DELETE FROM v2_session_generation_history",
                   "reopened": "UPDATE v2_session_generation_history SET closed_at=NULL",
                   "closed-earlier": "UPDATE v2_session_generation_history SET closed_at=created_at",
                   "provider": "UPDATE v2_session_generation_history SET provider='codex'"}.get(case)
        with conn:
            if history:
                assert conn.execute(history + " WHERE generation=?", (generation,)).rowcount == 1
        change = {"hidden": ("visibility", "hidden"), "protected": ("role", "reserved"),
                  "row-closed-later": ("closed_at", "2099-01-01T00:00:00.000000Z")}.get(case)
        if change:
            archive = sqlite3.connect(conn.history_archive_path)
            with archive:
                assert archive.execute(f"UPDATE sessions SET {change[0]}=? WHERE host=? AND session_name=?",
                                       (change[1], host, name)).rowcount == 1
            archive.close()
        elif case == "stale":
            # The archive still holds the run that closed before the latest one opened.
            closed = conn.execute("SELECT closed_at FROM v2_session_generation_history WHERE host=? AND session_name=? "
                                  "AND generation<>?", (host, name, generation)).fetchone()[0]
            archive = sqlite3.connect(conn.history_archive_path)
            with archive:
                archive.execute("UPDATE sessions SET closed_at=? WHERE host=? AND session_name=?", (closed, host, name))
            archive.close()
        elif case == "detached":
            conn.history_archive_path.rename(conn.history_archive_path.with_suffix(".away"))
    if case == "protected":
        monkeypatch.setenv("PENTACLE_ASSISTANT_DAFF_ROLE", "reserved")
    await ledger.write(damage)
    if case == "detached":
        previews(await client.rpc("thread_ledger.timeline", thread=tid, full=True))
    else:
        await keeps_its_turns(client, tid, sid, answer)
    await assert_open(client, tid)


async def close_newest(h, pane, sid, *, same_second=False):
    """The reconciler stamps the session in seconds. The history row is written later, in ms."""
    def times(conn):
        return conn.execute("""SELECT h.created_at,h.closed_at,s.closed_at,g.generation FROM v2_session_generations g
            JOIN v2_session_generation_history h USING(host,session_name,generation)
            JOIN sessions s USING(host,session_name) WHERE g.host=? AND g.session_name=?""", sid.split(":")).fetchone()

    def next_second():
        now = int(time.time())
        while int(time.time()) == now:
            time.sleep(.01)
        time.sleep(.05)  # gmtime reads a coarser clock that can still show the last second.

    opened, _, _, generation = await h.store.submit(times)
    if same_second:
        stamp = opened[:19] + "Z"
    else:
        next_second()
        stamp = iso_now()
    next_second()
    await die(h, pane, dict(stream_id=sid, generation=generation), stamp)
    opened, history, session, _ = await h.store.submit(times)
    assert session == stamp and len(stamp) == 20 and history[:19] > stamp[:19]
    assert (opened[:19] == stamp[:19]) is same_second


async def restore_live_copy(ledger, sid):
    """Retention copies a session before it deletes it, so a live row beside its copy is the newer one."""
    def restore(conn):
        import sqlite3
        archive = sqlite3.connect(conn.history_archive_path)
        archive.row_factory = sqlite3.Row
        row = dict(archive.execute("SELECT * FROM sessions WHERE host=? AND session_name=?",
                                   sid.split(":")).fetchone(), title="Changed after the copy")
        archive.close()
        with conn:
            conn.execute(f"INSERT INTO sessions({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    await ledger.write(restore)


async def resume_plus(h, client, tid, old, machine):
    """Reopen the original provider session through the operator's native spawn RPC."""
    from test_spawn_resume import _write_transcript

    sid = old["stream_id"]
    original = await h.store.fetch_session(*sid.split(":"))
    native = original["claude_session_id"]
    assert original["status"] == "closed" and native
    _write_transcript(machine, session_id=native)
    result = await client.rpc("spawn", schema="SpawnRequestV2", request_id="resume-plus",
                              idempotency_key="resume-plus", resume_session_id=native,
                              spawn_profile="desktop_manual", **choice())
    assert result["type"] == "spawn.ok", result
    if result["state"] in ("starting", "queued"):
        result = await client.rpc("await_spawn", spawn_request_id="resume-plus")
    assert result["state"] == "ready" and result["stream_id"] == sid
    new = await h.store.fetch_session(*sid.split(":"))
    assert new["status"] == "open" and new["claude_session_id"] == native
    assert new["session_generation"] != old["generation"]
    assert "chat" not in await show(client, tid)
    legacy = await show(client, tid, legacy=True)
    assert legacy["append_target"] == legacy["lead"] and legacy["lead"]["stream_id"] == SEAT_B
    refused = await client.rpc("thread_ledger.thread.append.v1", thread_id=tid, request_id="blocked-v1",
                               input="No", expected_lead=dict(stream_id=sid, generation=new["session_generation"]))
    assert refused.get("error_code") == "thread_public_append_stale_lead", refused
    await assert_open(client, tid)
    assert h.inputs_at(SEAT_B) == 1


class Pane(_TokenTmux):
    async def capture(self, name):
        return "❯\n⏵⏵ bypass permissions"


def seat(h, stream):
    return dict(token_verified=True, stream_id=stream, session_generation=h.gen[stream])


async def show(client, tid, legacy=False):
    extra = {} if legacy else {"append_protocol": "composite_v2"}
    return await client.rpc("thread_ledger.thread.show", thread_id=tid, include_context=True, **extra)


async def die(h, pane, old, stamp=None):
    host, name = old["stream_id"].split(":")
    await pane.kill_session(name)
    stamp = stamp or tags.timestamp()
    assert await h.sessions.mark_reconciled_dead(host, name, expected_generation=old["generation"],
                                                 presumed_dead_at=stamp, closed_at=stamp)
    await h.sessions.refresh()


async def assert_open(client, tid):
    assert (await show(client, tid)).get("append_protocol") == "composite_v2"


async def assert_closed(client, tid):
    row = await show(client, tid)
    assert not row.get("append_target") and row.get("append_protocol") != "composite_v2", row
    result = await client.rpc("thread_ledger.thread.append.v2", thread_id=tid, request_id="blocked", input="No")
    assert result.get("error_code") == "thread_public_append_unauthorized", result


async def legacy_send(h, client, tid, old, lead, filing, args):
    sid = old["stream_id"]
    stale = await client.rpc("thread_ledger.thread.append.v1", **args, expected_lead=old)
    assert stale.get("error_code") == "thread_public_append_stale_lead", stale
    saved = await client.rpc("thread_ledger.thread.append.v1", **args, expected_lead=lead)
    assert "error_code" not in saved, saved
    for _ in range(2):
        await filing.tick()
    assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(sid) == 1
    await native_event(h, SEAT_B, "Legacy answer", "assistant", "legacy-final")
    await filing.tick()
    page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    assert sum(r.get("text") == "Legacy answer" for r in page["entries"]) == 1, page


async def send_and_answer(h, client, tid, lead, filing, args):
    """Save on the operator socket, drain by reference and answer as the assigned generation."""
    saved = await client.rpc("thread_ledger.thread.append.v2", **args)
    assert saved.get("state") == "saved", saved
    assert (await client.rpc("thread_ledger.thread.append.v2", **args))["dispatch_id"] == saved["dispatch_id"]
    for _ in range(2):
        await return_due(h.composite)
        await drain(h)
    notice, = [row for row in await notices(h) if row["recipient_stream_id"] != SEAT_A]
    assert notice["recipient_stream_id"] == SEAT_B and h.inputs_at(SEAT_B) == 1
    assert json.loads(notice["metadata"])["root_generation"] == lead["generation"]
    sequence = int(notice["body"].split("thread read ")[1].split()[3])
    ref = dict(thread_id=tid, original_request_id="followup", assignment_sequence=sequence)
    reader = seat(h, SEAT_B)
    read = await rpc(h, "thread.read.v2", reader, request_id="read", **ref)
    assert read["input"] == args["input"] and read["dispatch_id"] == saved["dispatch_id"]
    answer = await rpc(h, "thread.answer.v2", reader, request_id="answer", **ref,
                       dispatch_id=read["dispatch_id"], state="final", message="Second response")
    assert answer["state"] == "answered"
    await filing.tick()
    history = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    assert sum(r.get("text") == "Second response" for r in history["entries"]) == 1, history
    assert sum(r.get("text") == "Next question" for r in history["entries"]) == 1
    return history


@pytest.mark.parametrize("case", [
    "unsent", "retry-claim", "confirmed", "live", "unknown", "closed", "operator", "claimed", "landed",
    "before-claim", "before-reassigned",
    "revived", "lost-b", "stale-b", "detached", "late", "offline-b", "other-origin",
    "protected", "unlinked", "moved", "hidden", "generation", "pointer", "reply-pointer",
    "resume", "resume-claim", "resume-missing", "resume-reply", "resume-protected",
    "resume-generation", "resume-hidden", "resume-later", "resume-pointer",
    "reused-name", "resume-retained", "resume-retained-later", "resume-retained-hidden",
    "resume-retained-protected", "resume-retained-missing", "resume-retained-reopened",
    "resume-retained-closed-earlier", "resume-retained-row-closed-later", "resume-retained-provider",
    "resume-retained-detached", "resume-retained-both", "resume-retained-same-second",
    "resume-retained-stale",
    "archive", "archived-first", "legacy", "old-key", "denied", "native-answer",
])
def test_manual_plus(tmp_path, monkeypatch, case):
    _manual_plus(tmp_path, monkeypatch, case)


@pytest.mark.parametrize("case", ["claimed", "late", "retry-claim", "landed", "before-claim"])
def test_cleared_lead_keeps_unanswered_messages(tmp_path, monkeypatch, case):
    """Taking the lead away before the next assignment must not lose what the closed Chat still owes."""
    _manual_plus(tmp_path, monkeypatch, case, cleared=True)


def test_close_after_desk_assignment(tmp_path, monkeypatch):
    """Replies work at once. Unanswered messages are filed when the replaced Chat closes."""
    _manual_plus(tmp_path, monkeypatch, "before")


def test_close_while_assignments_keep_arriving(tmp_path, monkeypatch):
    _manual_plus(tmp_path, monkeypatch, "before-growth")


def _manual_plus(tmp_path, monkeypatch, case, *, cleared=False):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "manual.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        pane = Pane()
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                         machine=machine))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            first = await client.rpc(SPAWN, request_id="plus", **choice())
            tid, old = first["thread_id"], first["chat"]
            sid = old["stream_id"]
            assert (await show(client, tid))["chat"] == old
            install_transcript(h, monkeypatch)

            async def send(key):
                return await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key,
                                        text=OUTSTANDING if key == "unanswered" else FIRST)

            assert (await send("first"))["submission_confirmed"]
            answer = await native_event(h, sid, REPLY, "assistant", "response")
            await filing.tick()
            if case == "landed":
                assert (await send("unanswered"))["submission_confirmed"]
            if case in {"unsent", "retry-claim"}:
                from sessions import VerbError

                async def fail(*args, **kwargs):
                    raise VerbError("paste_failed", "load-buffer failed", phase="not_started")

                with monkeypatch.context() as staging:
                    staging.setattr(h.tmux, "paste", fail)
                    failed = await send("unanswered")
                assert not failed["submission_confirmed"] and h.inputs_at(sid) == 1
            interrupted = case in {"retry-claim", "claimed", "late", "resume-claim", "before-claim"}
            if interrupted:
                submitted, resume = asyncio.Event(), asyncio.Event()
                original = h.comms._submit_send_plan

                async def pause(plan, **kw):
                    submitted.set()
                    await asyncio.wait_for(resume.wait(), 5)
                    return await original(plan, **kw)

                monkeypatch.setattr(h.comms, "_submit_send_plan", pause)
                send_task = asyncio.create_task(send("unanswered"))
                await asyncio.wait_for(submitted.wait(), 5)
                claim = await h.store.get_send_receipt(sid, "unanswered")
                assert claim["state"] == "accepted" and not claim["submission_confirmed"]

            if case in {"claimed", "resume-claim", "before-claim"}:
                # Fail with unknown submission while A is still assigned. Once
                # dead, the delivery fence proves non-submission before paste.
                async def missing(name, text, **kwargs):
                    from sessions import VerbError
                    raise VerbError("paste_failed", "transport lost", phase="body_maybe_pasted")

                with monkeypatch.context() as transport:
                    transport.setattr(h.tmux, "paste", missing)
                    resume.set()
                    outcome = await send_task
                assert not outcome["submission_confirmed"] and h.inputs_at(sid) == 1
                assert outcome["receipt_id"] == claim["receipt_id"]

            desk = seat(h, SEAT_A)
            if case == "unknown":
                await h.store.update_session(*sid.split(":"), pane_status="pane_dead")
            elif case == "closed":
                await close_lead(h, old)
            elif case != "live" and not case.startswith("before"):
                await die(h, pane, old)
            async def archive():
                from retention import RetentionJob, Schema, ensure_archive
                await ledger.write(lambda c: ensure_archive(c.history_archive_path, Schema(c)))
                assert (await RetentionJob(h.store).run_pass()).sessions_moved >= 1
                assert await h.store.fetch_session(*sid.split(":")) is None

            if case == "archived-first":
                await archive()
            if case == "other-origin":
                def change_origin(conn):
                    with conn:
                        conn.execute("UPDATE v2_thread_chats SET spawn_key='desk-chat-'||thread_id")
                await h.store.submit(change_origin)
            options = {} if case == "operator" else {"caller": desk}
            if cleared:
                await command(h, "lead.clear", tid, **options)
            result = await command(h, "lead.set", tid, stream=SEAT_B, **options)
            lead = {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
            assert result["lead"] == lead
            if case in {"late", "retry-claim"}:
                resume.set()
                outcome = await send_task
                assert not outcome["submission_confirmed"] and outcome["receipt_id"] == claim["receipt_id"]
            if case.startswith("before"):
                if case in {"before-claim", "before-growth"}:
                    await filing.tick()
                await assert_open(client, tid)
                if case == "before-reassigned":
                    await command(h, "lead.clear", tid, caller=desk)
                    await command(h, "lead.set", tid, stream=SEAT_B, caller=desk)
                await die(h, pane, old)
            if case == "before-growth":
                from test_assistant_composite_addressing import SENDER
                other = await opened(h, "Another thread")
                for _ in range(3):
                    await command(h, "lead.set", other, stream=SENDER)
                    await command(h, "lead.clear", other)
                    await filing.tick()
                assert (await show(client, tid)).get("append_protocol") == "composite_v2"
                return
            if case in {"unknown", "live", "operator", "closed", "other-origin", "before-reassigned"}:
                for _ in range(3):
                    await filing.tick()
                # Only a thread without its operator opening stays closed.
                await (assert_closed if case == "other-origin" else assert_open)(client, tid)
                return
            if case != "before-claim":
                ledger, filing = await restart(h, ledger)
                h.composite.thread_ledger = ledger
                h.server.handlers.update(ledger.wire_handlers())
            else:
                # The previous pass reached the transfer while the old session was live.
                await filing.tick()
            await filing.tick()
            page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            assert {" ".join(body.split())[:160] for body in (FIRST, REPLY)} <= {
                row["opening_words"] for row in page["entries"]}
            if interrupted or case == "landed":
                unmatched = [r for r in page["entries"] if r["subject_id"] == "unanswered"]
                assert len(unmatched) == 1 and unmatched[0]["subject_stream"] == sid, unmatched
                # A confirmed send can be waiting for its first filing at the desk change.
                # Its canonical pointer must remain the landing, never the earlier claim.
                rows = await h.store.read_feature(lambda c: [
                    dict(r) for r in tags.receipt_rows(c, "unanswered", sid)], slow=True)
                landed = next((r for r in rows if tags.direct_receipt(r) and r["submission_confirmed"]), None)
                assert (landed is not None) == (case == "landed")
                expected = landed or next(r for r in rows if r["receipt_id"] == claim["receipt_id"])
                if case == "retry-claim":
                    assert claim["receipt_id"] != failed["receipt_id"]
                assert unmatched[0]["pointer"] == {"request_id": "unanswered",
                                                   "receipt_rowid": expected["receipt_rowid"]}
                if landed:
                    assert unmatched[0]["detail"] != "unanswered"
                else:
                    assert expected["state"] == "accepted" and expected["receipt_id"] == claim["receipt_id"]
                    assert unmatched[0]["detail"] == "unanswered"
                    receipt = await h.store.get_send_receipt(sid, "unanswered")
                    assert receipt["receipt_id"] == claim["receipt_id"] and not receipt["submission_confirmed"]
                assert await h.store.read_feature(lambda c: tid in thread_organization.unanswered(
                    c, ledger.composite_stream, "operator:fixture"))
            if case == "unsent":
                assert all(r["subject_id"] != "unanswered" for r in page["entries"])
                assert not await h.store.read_feature(lambda c: tid in thread_organization.unanswered(
                    c, ledger.composite_stream, "operator:fixture"))
            if case == "archive":
                await archive()
            current = await show(client, tid)
            assert current.get("lead") == lead and "chat" not in current, current
            assert current.get("append_protocol") == "composite_v2" and current["append_target"] is None
            assert (await show(client, tid, legacy=True))["append_target"] == lead
            args = dict(thread_id=tid, request_id="followup", input="Next question")
            if case == "old-key":
                prior = dict(thread_id=tid, request_id="first", input=FIRST)
                for verb, options in (("v2", {}), ("v1", {"expected_lead": lead})):
                    replay = await client.rpc("thread_ledger.thread.append." + verb, **prior, **options)
                    assert replay.get("error_code") == "thread_public_append_request_conflict", replay
                assert h.inputs_at(SEAT_B) == 0
                return
            if case == "legacy":
                return await legacy_send(h, client, tid, old, lead, filing, args)
            history = await send_and_answer(h, client, tid, lead, filing, args)
            assert pane.created == 1 and h.inputs_at(sid) == (2 if case == "landed" else 1)
            if interrupted or case == "landed":
                full_native(history, sid, "unanswered", OUTSTANDING)
                assert await h.store.read_feature(lambda c: [
                    dict(r) for r in tags.receipt_rows(c, "unanswered", sid)], slow=True) == rows
                assert await h.store.read_feature(lambda c: tid in thread_organization.unanswered(
                    c, ledger.composite_stream, "operator:fixture"))
            if case == "denied":
                # Another of the operator's devices reads the same text. A scoped credential does not.
                other = await rpc(h, "timeline", thread=tid, full=True)
                full_native(other, sid, "first", FIRST)
                full_native(other, sid, str(answer), REPLY)
                previews(await rpc(h, "timeline", thread=tid))
                previews(await client.rpc("thread_ledger.timeline", thread=tid))
                ledger.public_append_standing_checker = lambda conn, source: True
                for kind in ("direct_message", "direct_reply"):
                    previews(await client.rpc("thread_ledger.timeline", thread=tid, full=True, kind=kind))
                return
            if case == "protected":
                monkeypatch.setenv("PENTACLE_ASSISTANT_DAFF_ROLE", "reserved")
                await h.store.update_session(*sid.split(":"), role="reserved")
                previews(await client.rpc("thread_ledger.timeline", thread=tid, full=True))
                return
            if case == "unlinked":
                await rpc(h, "tag.remove", subject="direct_message:first", stream=sid, tag="thread:" + tid)
                # The message was taken off the thread. The answer is still its agent's turn.
                page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
                assert not any(row["subject_id"] == "first" for row in page["entries"])
                full_native(page, sid, str(answer), REPLY)
                return
            if case in {"moved", "hidden", "generation", "pointer", "reply-pointer"}:
                return await deny_unverified(h, client, tid, sid, answer, case)
            if case == "native-answer":
                full_native(history, sid, str(answer), REPLY)
            elif case != "detached":
                full_native(history, sid, "first", FIRST)
                full_native(history, sid, str(answer), REPLY)
            if case.startswith("resume"):
                await resume_plus(h, client, tid, old, machine)
                if case in {"resume-generation", "resume-hidden", "resume-pointer"}:
                    return await deny_unverified(h, client, tid, sid, answer, case.removeprefix("resume-"))
                if case in {"resume-later", "resume-retained-later"}:
                    # A retained registration must not turn a stale Chat send into an ordinary send.
                    later = "A different generation. " * 12 + "END-LATER"
                    result = await client.rpc("send", to_stream_id=sid, request_id="later", text=later)
                    assert result.get("error_code") == "thread_chat_stale"
                    assert not await h.store.get_send_receipt(sid, "later")
                if case == "resume-missing":
                    def lose_history(conn):
                        with conn:
                            conn.execute("DELETE FROM v2_session_generation_history WHERE generation=?", (old["generation"],))
                    await h.store.submit(lose_history)
                    await keeps_its_turns(client, tid, sid, answer)
                    return
                if case == "resume-protected":
                    monkeypatch.setenv("PENTACLE_ASSISTANT_DAFF_ROLE", "reserved")
                    await h.store.update_session(*sid.split(":"), role="reserved")
                    await keeps_its_turns(client, tid, sid, answer)
                    return
                if case.startswith("resume-retained"):
                    await close_newest(h, pane, sid, same_second=case == "resume-retained-same-second")
                    page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
                    full_native(page, sid, "first", FIRST)
                    full_native(page, sid, str(answer), REPLY)
                    await archive()
                    if case == "resume-retained-both":
                        await restore_live_copy(ledger, sid)
                    elif case not in {"resume-retained", "resume-retained-later"}:
                        return await deny_retained(h, ledger, client, tid, sid, answer, monkeypatch,
                                                   case.removeprefix("resume-retained-"))
                if case == "resume-reply":
                    full_native(await client.rpc("thread_ledger.timeline", thread=tid, full=True,
                                                 kind="direct_reply"), sid, str(answer), REPLY)
                ledger, filing = await restart(h, ledger)
                h.composite.thread_ledger = ledger
                h.server.handlers.update(ledger.wire_handlers())
            elif case == "reused-name":
                # The newer live row stands beside the archived row of the original generation.
                await archive()
                new = await h.sessions.open(*sid.split(":"), provider="claude", pane_status="pane_alive")
                assert new["session_generation"] != old["generation"]
            elif case == "revived":
                monkeypatch.setattr(h.sessions.tmux, "session_state", lambda name: "alive", raising=False)
                restored = await h.sessions.restore_reconciled(*sid.split(":"))
                assert restored["restored"]
            elif case in {"lost-b", "stale-b"}:
                await close_lead(h, lead)
                if case == "stale-b":
                    new = await h.sessions.open(*SEAT_B.split(":"), provider="claude", pane_status="pane_alive")
                    assert new["session_generation"] != lead["generation"]
            elif case == "detached":
                await command(h, "lead.clear", tid, caller=desk)
            elif case == "offline-b":
                await h.store.update_session(*SEAT_B.split(":"), pane_status="pane_dead")
            else:
                return
            await assert_open(client, tid)
            history = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            assert sum(r.get("text") == "Second response" for r in history["entries"]) == 1, history
            if case.startswith("resume"):
                assert (await rpc(h, "timeline", thread=tid, full=True))["entries"] == history["entries"]
                if case == "resume-claim":
                    full_native(history, sid, "unanswered", OUTSTANDING)
                    assert await h.store.read_feature(lambda c: [
                        dict(r) for r in tags.receipt_rows(c, "unanswered", sid)], slow=True) == rows
            if case in {"resume-later", "resume-retained-later"}:
                assert not any(r["subject_id"] == "later" for r in history["entries"])
                assert "END-LATER" not in json.dumps(history)
            if case in {"detached", "revived", "reused-name"} or case.startswith("resume"):
                full_native(history, sid, "first", FIRST)
                full_native(history, sid, str(answer), REPLY)
            assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def file_before_links(conn, sid, tid, answer, keys, block, *, floor):
    """Leave the rows of a release without native links. The oldest Chats have no registration floor."""
    with conn:
        conn.execute("DELETE FROM v2_thread_native_members")
        conn.execute("DELETE FROM v2_thread_native_finals")
        if not floor:
            conn.execute("DELETE FROM v2_thread_filing_state WHERE source='plus_started'")
        event = tags.bound_event(conn, answer)
        if not tags.live_tags(conn, ("direct_reply", sid, str(answer))):
            tags.add_tags(conn, tags.direct_reply_entry(event), [("thread", tid)], origin="default")
        conn.execute("UPDATE v2_thread_filing_state SET reply_state='filed' WHERE source='reply' AND subject_stream=?"
                     f" AND subject_id IN ({','.join('?' * len(keys))})", (sid, *keys))
        if block == "other-final":
            conn.execute("INSERT INTO v2_thread_native_finals VALUES (?,?,?,'run','selector','another-hash')",
                         (answer, sid, tid))
        elif block == "orphan-member":
            conn.execute("INSERT INTO v2_thread_native_members VALUES (?,'other','receipt',?,'hash',?)",
                         (sid, answer - 1, answer))
        elif block == "declared":
            conn.execute("INSERT INTO v2_thread_native_declarations VALUES (?,?,0,'selector','first','[]')",
                         (sid, event["session_created_at"]))


@pytest.mark.parametrize("prior", ["", "floor", "no-floor"])
@pytest.mark.parametrize("case", ["other-input", "two-questions", "later-proof", "unrelated", "foreign-proof",
                                  "early-reply", "same-second", "busy-second",
                                  "other-final", "orphan-member", "declared",
                                  "other-birth", "other-sender", "unconfirmed"])
def test_closed_plus_reply_follows_its_filing(tmp_path, monkeypatch, case, prior):
    """Every answer is read in full as the agent's turn. Only a proven link names its question."""
    copied = case in {"other-birth", "other-sender", "unconfirmed"}
    blocked = copied or case in {"other-final", "orphan-member", "declared"}
    if blocked and not prior or copied and prior == "floor":
        pytest.skip("only a reply without its own link or strict proof is blocked")

    async def journey(h):
        _, filing = await prepare(h)
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=pane,
                                                         machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            opened_chat = await client.rpc(SPAWN, request_id="plus", **choice())
            tid, chat = opened_chat["thread_id"], opened_chat["chat"]
            sid = chat["stream_id"]
            install_transcript(h, monkeypatch)
            keys = ["first", "second"] if case == "two-questions" else ["first"]

            async def send(key):
                assert (await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key,
                                         text=FIRST))["submission_confirmed"]

            answer = None
            if case == "early-reply":
                reconcile = h.store._reconcile_ingested_tell

                async def reply_before_landing(event):
                    nonlocal answer
                    if answer is None and event.get("kind") == "USER" and event.get("stream_id") == sid:
                        answer = await native_event(h, sid, REPLY, "assistant", "response")
                        time.sleep(1.05)  # The receipt lands in a later second than the reply.
                    return await reconcile(event)
                monkeypatch.setattr(h.store, "_reconcile_ingested_tell", reply_before_landing)
            if case in {"same-second", "busy-second"}:
                time.sleep(1.02 - time.time() % 1)
            if case == "same-second":
                await send("zz")
                await native_event(h, sid, "An earlier answer.", "assistant", "earlier")
            for key in keys:
                await send(key)
            if case == "other-input":
                await native_event(h, sid, "Unlinked input before the answer", "user", "peer")
            answer = answer or await native_event(h, sid, REPLY, "assistant", "response")
            if case == "busy-second":
                for n in range(20):
                    await send(f"z{n:02}")
            await filing.tick()
            unlinked = case == "other-input" and not prior
            if prior:
                await h.store.submit(lambda c: file_before_links(c, sid, tid, answer, keys, case,
                                                           floor=prior == "floor"))
            if case == "later-proof" or copied:
                def split_proof(conn):
                    # The first landed copy can precede ingest's proof. A later copy carries it.
                    row, = conn.execute("SELECT rowid,* FROM v2_send_receipts WHERE request_id='first' AND state='landed'"
                                        " ORDER BY rowid LIMIT 1").fetchall()
                    copy = {k: row[k] for k in row.keys() if k != "rowid"}
                    with conn:
                        if case == "other-birth":
                            meta = json.loads(copy["meta_json"])
                            meta["_input_proof"]["proof_session_created_at"] = foreign = "2025-11-15T02:00:00Z"
                            copy["meta_json"] = json.dumps(meta)
                            conn.execute("UPDATE session_event_tail SET session_created_at=? WHERE event_id IN (?,?)",
                                         (foreign, meta["_input_proof"]["proof_event_id"], answer))
                            conn.execute("UPDATE v2_thread_entries SET pointer_json=json_set(pointer_json,"
                                         "'$.session_created_at',?) WHERE subject_kind='direct_reply' AND subject_id=?",
                                         (foreign, str(answer)))
                        if case == "other-sender":
                            copy["actor_stream_id"] = "operator:another"
                        if case == "unconfirmed":
                            conn.execute("UPDATE v2_send_receipts SET submission_confirmed=0 WHERE rowid=?", (row["rowid"],))
                        conn.execute(f"INSERT INTO v2_send_receipts({','.join(copy)}) VALUES({','.join('?' * len(copy))})",
                                     tuple(copy.values()))
                        conn.execute("UPDATE v2_send_receipts SET meta_json=json_set(meta_json,"
                                     "'$._input_proof.proof_state','pending','$._input_proof.proof_event_id',NULL)"
                                     " WHERE rowid=?", (row["rowid"],))
                await h.store.submit(split_proof)
            await h.store.mark_closed(*sid.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                      expected_generation=chat["generation"], close_kind="session_close",
                                      death_evidence="terminated")
            await h.sessions.refresh()
            if case in {"unrelated", "foreign-proof"}:
                peer = await native_event(h, sid, "Input from elsewhere", "user", "elsewhere")
                private = await native_event(h, sid, "An answer to someone else. " * 12 + "END-ELSEWHERE",
                                             "assistant", "elsewhere-answer")
                await rpc(h, "tag.add", subject="direct_reply:" + str(private), stream=sid, tag="thread:" + tid)
            if case == "foreign-proof":
                def add_copy(conn):
                    # A copy that names another run and a later input proves nothing about this question.
                    row = dict(conn.execute("SELECT * FROM v2_send_receipts WHERE request_id='first' AND state='landed'"
                                            " ORDER BY rowid DESC LIMIT 1").fetchone())
                    meta = json.loads(row["meta_json"])
                    meta["_input_proof"].update(proof_event_id=peer, proof_generation="another-run")
                    row["meta_json"] = json.dumps(meta)
                    with conn:
                        conn.execute(f"INSERT INTO v2_send_receipts({','.join(row)}) VALUES({','.join('?' * len(row))})",
                                     tuple(row.values()))
                await h.store.submit(add_copy)
            page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            for key in keys:
                full_native(page, sid, key, FIRST)
            # A thread rename can have the same sequence number as the native answer.
            replies = [r for r in page["entries"] if r["subject_kind"] == "direct_reply"
                       and r["subject_stream"] == sid and r["subject_id"] == str(answer)]
            row, = replies
            assert row["entry_kind"] == "direct_reply"
            full_native(page, sid, str(answer), REPLY)
            if unlinked or blocked:
                # It is the agent's turn. Nothing claims which question it answered.
                assert "reply_to_message_ids" not in row
            if case == "two-questions" and not prior:
                assert row["reply_to_message_ids"] == keys
            if prior and case in {"other-input", "two-questions"}:
                # The text is shown, and nothing claims which question it answered.
                assert "reply_to_message_ids" not in row
                assert await h.store.read_feature(lambda c: c.execute(
                    "SELECT (SELECT count(*) FROM v2_thread_native_finals)+count(*) FROM v2_thread_native_members"
                ).fetchone()[0]) == 0
            if case in {"unrelated", "foreign-proof"}:
                row, = [r for r in page["entries"] if r["subject_id"] == str(private)]
                assert not row.get("full_text") and "END-ELSEWHERE" not in json.dumps(page)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("from_phone", [True, False])
@pytest.mark.parametrize("legacy", [False, True])
def test_plus_other_device_sends_and_files(tmp_path, monkeypatch, from_phone, legacy):
    """Opening a Chat and sending into it can use distinct operator credentials."""
    _device_filing(tmp_path, monkeypatch, from_phone, legacy, map_fault=False)


@pytest.mark.parametrize("from_phone", [True, False])
@pytest.mark.parametrize("legacy", [False, True])
def test_plus_filing_retries_after_unknown_authority(tmp_path, monkeypatch, from_phone, legacy):
    _device_filing(tmp_path, monkeypatch, from_phone, legacy, map_fault=True)


def _device_filing(tmp_path, monkeypatch, from_phone, legacy, *, map_fault):
    import desk_stamp
    import thread_native
    from test_thread_wake import decide

    if map_fault:
        path = tmp_path / "desks.json"
        path.write_text("{}")
        path.chmod(0o600)
        monkeypatch.setenv(desk_stamp.CONFIG_ENV, str(path))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "devices.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(),
                                                         machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as (desktop, phone):
            (_, opener), (sender_id, sender) = (desktop, phone) if from_phone else (phone, desktop)
            await enable(h)
            async with operator(h, opener) as client:
                chat = await client.rpc(SPAWN, request_id="plus", **choice())
            tid, sid = chat["thread_id"], chat["chat"]["stream_id"]
            registry = h.server.operator_credential_registry
            scoped = registry.issue("pentacle", scope={"stream": ledger.composite_stream})[1]
            async with operator(h, scoped) as limited:
                refused = await limited.rpc("send", to_stream_id=sid, request_id="limited", text=FIRST)
                assert refused.get("error_code") == "scope_denied", refused
                assert not await h.store.get_send_receipt(sid, "limited")
            install_transcript(h, monkeypatch)
            async with operator(h, sender) as client:
                with monkeypatch.context() as sending:
                    if legacy:
                        # Prior daemons recorded the authenticated sender without an assignment stamp.
                        sending.setattr(h.store, "registered_chat", None)
                    sent = await client.rpc("send", to_stream_id=sid, request_id="first",
                                            optimistic_id="first", text=FIRST)
                    assert sent.get("submission_confirmed"), sent
            if not legacy:
                async with operator(h, opener) as client:
                    replay = await client.rpc("send", to_stream_id=sid, request_id="first",
                                              optimistic_id="first", text=FIRST)
                    assert replay["type"] == "send.error" and "thread_chat_request_conflict" in (
                        replay["error_code"], replay.get("error")), replay
            assert h.inputs_at(sid) == 1
            claim = await ledger.write(lambda c: tags.receipt_rows(c, "first", sid).fetchone())
            assert claim["actor_trusted"] and claim["actor_stream_id"] == "operator:" + sender_id
            assert ("_registered_chat" in json.loads(claim["meta_json"])) is not legacy
            final = await native_event(h, sid, REPLY, "assistant", "response")
            if map_fault:
                def progress(conn):
                    cursor = conn.execute("""SELECT position FROM v2_thread_filing_state
                        WHERE source='receipts'""").fetchone()
                    return (cursor[0] if cursor else 0, tid in thread_native.unfiled(conn))

                before = await ledger.write(progress)
                assert before[1]
                path.write_text("{")
                await filing.tick()
                assert await ledger.write(progress) == before
                if legacy:
                    ledger, filing = await restart(h, ledger)
                path.write_text("{}")
            for _ in range(2):
                await filing.tick()
            member = await h.store.read_feature(lambda c: c.execute(
                "SELECT receipt_id,event_id FROM v2_thread_native_members WHERE stream=? AND request_id='first'",
                (sid,)).fetchone())
            assert member and tuple(member) == (claim["receipt_id"], final)
            assert (await decide(h, tid, "finish", "done", evidence="Answered"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["mapped", "unavailable", "staged", "legacy"])
def test_plus_desk_credential_is_not_an_operator(tmp_path, monkeypatch, case):
    import desk_stamp
    import thread_native

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "relay.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(),
                                                         machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as ((sender_id, desktop), (_, phone)):
            await enable(h)
            async with operator(h, phone) as client:
                chat = await client.rpc(SPAWN, request_id="plus", **choice())
            tid, sid = chat["thread_id"], chat["chat"]["stream_id"]
            install_transcript(h, monkeypatch)
            path = tmp_path / "desks.json"
            path.write_text("{}")
            path.chmod(0o600)
            monkeypatch.setenv(desk_stamp.CONFIG_ENV, str(path))

            def map_desk():
                path.write_text(json.dumps({sender_id.upper(): "review-desk"}))
                assert desk_stamp.load_strict() == {sender_id: "review-desk"}

            if case == "staged":
                paste = h.tmux.paste

                async def stage(*args, **kwargs):
                    map_desk()
                    return await paste(*args, **kwargs)

                monkeypatch.setattr(h.tmux, "paste", stage)
            elif case == "unavailable":
                path.write_text("{")
                assert desk_stamp.load_strict() is None
            else:
                map_desk()

            async with operator(h, desktop) as client:
                with monkeypatch.context() as sending:
                    if case == "legacy":
                        sending.setattr(h.store, "registered_chat", None)
                    sent = await client.rpc("send", to_stream_id=sid, request_id="relay", text=FIRST)
            if case != "legacy":
                assert not sent.get("submission_confirmed") and h.inputs_at(sid) == 0, sent
                if case != "staged":
                    assert sent.get("error_code") == "thread_chat_unauthorized", sent
                    assert not await h.store.get_send_receipt(sid, "relay")
                else:
                    assert desk_stamp.load_strict() == {sender_id: "review-desk"}
                return
            assert sent.get("submission_confirmed") and h.inputs_at(sid) == 1
            await native_event(h, sid, REPLY, "assistant", "response")
            for _ in range(2):
                await filing.tick()

            def check(conn):
                rows = tags.receipt_rows(conn, "relay", sid).fetchall()
                assert rows[0]["actor_stream_id"] == "operator:" + sender_id
                assert "_registered_chat" not in json.loads(rows[0]["meta_json"])
                assert not thread_native.admission(conn, sid, rows)
                assert not conn.execute("""SELECT 1 FROM v2_thread_filing_state
                    WHERE source='reply' AND subject_stream=? AND subject_id='relay'""", (sid,)).fetchone()
                assert not conn.execute("""SELECT 1 FROM v2_thread_native_members
                    WHERE stream=? AND request_id='relay'""", (sid,)).fetchone()
                assert tid not in thread_native.unfiled(conn)

            await ledger.write(check)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("step_ms", [10, 50])
def test_two_question_clock_step(tmp_path, monkeypatch, step_ms):
    """The clock goes back between sends. The final follows the second in this same transcript."""
    from datetime import timedelta
    from test_shared_answering import plus_chat

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as chat:
            timestamp = tags.timestamp
            start = tags.instant(timestamp()) + timedelta(milliseconds=100)
            with monkeypatch.context() as clock:
                now = start
                clock.setattr(tags, "timestamp", lambda value=None: timestamp(value or now))
                assert (await chat.send("first"))["submission_confirmed"]
                now -= timedelta(milliseconds=step_ms)
                assert (await chat.send("second"))["submission_confirmed"]
                now += timedelta(milliseconds=1)
                answer = await chat.final()
            await chat.filing.tick()
            await h.store.mark_closed(*chat.sid.split(":"), closed_at=timestamp(start + timedelta(seconds=1)),
                                      pane_status="pane_dead", expected_generation=chat.chat["generation"],
                                      close_kind="session_close", death_evidence="terminated")
            await h.sessions.refresh()
            page = await chat.client.rpc("thread_ledger.timeline", thread=chat.tid, full=True)
            row, = [entry for entry in page["entries"] if entry["subject_kind"] == "direct_reply"
                    and entry["subject_id"] == str(answer)]
            assert row["reply_to_message_ids"] == ["first", "second"]
            assert await chat.links() == {"first": answer, "second": answer}

    _run(tmp_path, journey, front_desk=True)
