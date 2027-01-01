"""The thread shows every turn of whichever agent led it, in full and in order, after any change of agent."""
import asyncio
import json
import time

import pytest

import test_send_semantics
from claude_jsonl_norm import normalize_claude_jsonl_record
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_send_semantics import HOST
from test_thread_direct import OPERATOR, install_transcript
from test_thread_plus_manual import Pane, seat, show
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare
import thread_chat
import thread_native
import thread_tags as tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
LONG = " and one more reason" * 20


async def says(h, stream, text, key, *, role="assistant", final=True, model=None, at=None, **raw):
    host, name = stream.split(":", 1)
    event, = normalize_claude_jsonl_record({
        "type": role, "sessionId": "native-" + name, "uuid": key, "timestamp": at or tags.timestamp(), **raw,
        "message": {"role": role, "content": [{"type": "text", "text": text}],
                    **({"model": model} if model else {}),
                    **({"stop_reason": "end_turn" if final else "tool_use"} if role == "assistant" else {})},
    }, host=host, session_name=name)
    return await h.store.append_session_event(stream, event, identity=key, limit=1000)


def spoken(page):
    return [(row["subject_stream"], row["text"]) for row in reversed(page["entries"])
            if row["subject_kind"] in ("direct_message", "direct_reply", "operator_message")]


def journey(tmp_path, monkeypatch, body, *, timed=False):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "turns.db")))

    async def run(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        ctl = SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=_native_machine(tmp_path))
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        monkeypatch.setattr(h.sessions, "tmux", ctl.tmux)
        async with clients(h, tmp_path) as devices, operator(h, devices[1][1]) as client:
            await enable(h)
            first = await client.rpc(SPAWN, request_id="open", **choice())
            old = first["chat"]["stream_id"]
            install_transcript(h, monkeypatch)
            said = []

            async def ask(key, text):
                if timed:
                    time.sleep(1.05)
                sent = await client.rpc("send", to_stream_id=old, request_id=key, optimistic_id=key, text=text)
                assert sent["submission_confirmed"], sent
                if timed:
                    time.sleep(1.05)  # A sent message is filed under its full second.
                said.append((old, text))

            async def answer(stream, text, key, **options):
                await says(h, stream, text, key, **options)
                said.append((stream, text))

            # An answer can come before the final one, and other agents write in between.
            await ask("first", "Is the map ready?" + LONG)
            await answer(old, "Yes, apart from the legend." + LONG, "interim", final=False)
            await says(h, old, "Report from another agent.", "peer", role="user")
            await answer(old, "The legend is ready now." + LONG, "final")
            await ask("second", "Send it to print.")
            await says(h, old, "Private reasoning", "side", isSidechain=True)
            for _ in range(2):
                await filing.tick()

            async def hand_over():
                target = await h.sessions.open(HOST, "successor", provider="claude", pane_status="pane_alive",
                                               bootstrap_state="ready", handoff_from_stream_id=old)
                result = await ctl._finish_handoff({"handoff_from_stream_id": old}, HOST + ":successor")
                assert result["state"] == "complete", result
                return dict(stream_id=HOST + ":successor", generation=target["session_generation"])

            async def read(file=True, **options):
                if file:
                    await filing.tick()
                page = await client.rpc("thread_ledger.timeline", thread=first["thread_id"], full=True, **options)
                assert page["type"] == "thread_ledger.timeline.ok", page
                if page["entries"]:
                    last = page["entries"][-1]
                    assert page["next_key"] == [last[k] for k in ("happened_at", "subject_id", "subject_kind", "subject_stream")]
                return page

            h.first, h.said, h.answer, h.filing = first, said, answer, filing
            await body(h, client, read, hand_over)

    _run(tmp_path, run, front_desk=True)


def test_every_turn_stays_after_an_account_handoff(tmp_path, monkeypatch):
    async def body(h, client, read, hand_over):
        tid, old = h.first["thread_id"], h.first["chat"]["stream_id"]
        # The live Chat shows its own transcript. The thread adds no second copy.
        assert not any(row["subject_id"] and row.get("full_text") for row in (await read())["entries"]
                       if row["subject_kind"] == "direct_reply")
        lead = await hand_over()
        await says(h, old, "A stray line after the change", "stray")
        await h.answer(lead["stream_id"], "I sent it to print." + LONG, "new-final")
        detail = await show(client, tid)
        assert detail["lead"] == lead and "chat" not in detail
        assert spoken(await read()) == h.said

        # The same answers, no matter how small the pages are. Nothing repeats and nothing is missing.
        found, key = [], None
        while True:
            page = await read(limit=2, **({"after_key": key} if key else {}))
            found = spoken(page) + found
            if not page["has_more"]:
                break
            key = page["next_key"]
        assert found == h.said
        assert [text for _, text in spoken(await read(kind="direct_reply"))] == [
            text for stream, text in h.said if text.startswith(("Yes", "The legend", "I sent"))]
        compact = await client.rpc("thread_ledger.timeline", thread=tid)
        assert not any("text" in row or row.get("full_text") for row in compact["entries"])

        # A second change of agent adds the next period and keeps the earlier ones.
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        await says(h, lead["stream_id"], "No longer in charge", "late")
        await h.answer(SEAT_B, "The print arrived.", "third")
        assert spoken(await read()) == h.said
        await command(h, "lead.clear", tid, caller=seat(h, SEAT_A))
        assert spoken(await read()) == h.said

    journey(tmp_path, monkeypatch, body, timed=True)


@pytest.mark.parametrize("case", ["standing", "desk", "seat", "hidden", "no-opening"])
def test_turns_keep_the_audience_and_visibility_rules(tmp_path, monkeypatch, case):
    async def body(h, client, read, hand_over):
        tid, old = h.first["thread_id"], h.first["chat"]["stream_id"]
        lead = await hand_over()
        await h.answer(lead["stream_id"], "I sent it to print.", "new-final")
        if case == "desk":
            page = await rpc(h, "timeline", seat(h, SEAT_A), thread=tid, full=True)
        elif case == "seat":
            h.gen[lead["stream_id"]] = lead["generation"]
            page = await rpc(h, "timeline", seat(h, lead["stream_id"]), thread=tid, full=True)
        else:
            if case == "standing":
                h.ledger.public_append_standing_checker = lambda conn, source: source == tid
            elif case == "hidden":
                await h.store.update_session(*lead["stream_id"].split(":"), visibility="hidden")
            elif case == "no-opening":
                def forget(conn):
                    with conn:
                        conn.execute("DELETE FROM v2_thread_chats WHERE thread_id=?", (tid,))
                await h.store.submit(forget)
            page = await read()
        shown = {(row["subject_stream"], row["text"]) for row in page["entries"] if row.get("full_text")
                 and row["subject_kind"].startswith("direct_")}
        said = {turn for turn in h.said if turn[0] == old}
        assert shown == (said if case in ("hidden", "seat") else set())
        # The thread's lead also reads the answers of earlier leads that belong to no single message, marked as such.
        loose = {row["text"] for row in page["entries"] if row.get("unmatched")}
        assert loose == ({text for _, text in said if text.startswith(("Yes,", "The legend"))} if case == "seat" else set())
        if case == "seat":
            assert page["text"].count("answer without a certain question") == 2
            rows, after = [], {}
            while True:
                part = await rpc(h, "timeline", seat(h, lead["stream_id"]), thread=tid, full=True, limit=1, **after)
                rows += part["entries"]
                if not part["has_more"]:
                    break
                after = dict(after_key=part["next_key"])
            assert rows == page["entries"]
            only = await rpc(h, "timeline", seat(h, lead["stream_id"]), thread=tid, full=True, kind="publication")
            assert not any(row.get("unmatched") for row in only["entries"])
            # Another agent gets nothing, and a run that was hidden once stays out.
            with pytest.raises((ValueError, VerbError)):
                await rpc(h, "timeline", seat(h, SEAT_B), thread=tid, full=True)
            await h.store.update_session(*old.split(":"), visibility="hidden")
            await h.store.update_session(*old.split(":"), visibility="default")
            page = await rpc(h, "timeline", seat(h, lead["stream_id"]), thread=tid, full=True)
            assert not any(row.get("unmatched") or row["subject_kind"].startswith("direct_") and row.get("full_text")
                           for row in page["entries"])
        assert (await names_nothing(h, tid, old, lead["stream_id"], lead["generation"]))["filed"]

    journey(tmp_path, monkeypatch, body)


def keys(page):
    return [(row["subject_kind"], row["subject_stream"], row["subject_id"]) for row in page["entries"]]


def texts(page):
    return [row["text"] for row in reversed(page["entries"]) if row["subject_kind"] == "direct_reply"]


async def names_nothing(h, *identities):
    """The audit counts turns. It names no run, thread or lead, whoever asks."""
    for caller in (seat(h, SEAT_A), OPERATOR):
        result = await h.ledger.request("audit", {}, caller)
        line, = [line for line in result["text"].splitlines() if line.startswith("agent turns")]
        assert set(result["agent_turns"]) == {"filed", "withheld", "unproven"}
        assert all(type(count) is int for count in result["agent_turns"].values())
        assert not any(identity in line + json.dumps(result["agent_turns"]) for identity in identities)
    return result["agent_turns"]


async def reuse_name(h, stream, **fields):
    """Another run takes the name of a closed agent."""
    host, name = stream.split(":")
    row = await h.store.fetch_session(host, name)
    if row["status"] == "open":
        await h.store.mark_closed(host, name, closed_at=tags.timestamp(), pane_status="pane_dead",
                                  expected_generation=row["session_generation"])
    time.sleep(1.05)
    await h.sessions.open(host, name, provider="claude", pane_status="pane_alive", **fields)
    await h.sessions.refresh()


@pytest.mark.parametrize("veto", [dict(visibility="hidden"), dict(role="reserved")], ids=["hidden", "protected"])
@pytest.mark.parametrize("when", ["before-filing", "after-filing", "undone-unseen", "undone-later", "reused-unseen", "reused-later",
                                  "earlier-run", "later-run"])
def test_visibility_belongs_to_the_exact_run(tmp_path, monkeypatch, veto, when):
    """Once a run was hidden or protected the operator reads nothing of it, however short that was."""
    monkeypatch.setenv("PENTACLE_ASSISTANT_DAFF_ROLE", "reserved")
    text = "From the first run."

    async def body(h, client, read, hand_over):
        stream = (await hand_over())["stream_id"]
        await h.answer(stream, text, "one")

        async def change(**fields):
            await h.store.update_session(*stream.split(":"), **fields)

        async def undo():
            await change(visibility="default", role=None)

        if when not in ("before-filing", "earlier-run"):
            assert texts(await read())[-1:] == [text]
        if when == "later-run":
            await reuse_name(h, stream, **veto)
        else:
            await change(**veto)
        if when in ("undone-later", "reused-later"):
            assert text not in texts(await read())
        if when.startswith("undone"):
            await undo()
        elif when.startswith("reused") or when == "earlier-run":
            await undo()
            await reuse_name(h, stream)

        shown = when == "later-run"
        tid = h.first["thread_id"]
        for _ in range(2):
            page = await read()
            assert (text in texts(page)) is shown
            compact = await client.rpc("thread_ledger.timeline", thread=tid)
            assert any(text[:14] in row["opening_words"] for row in compact["entries"]) is shown
            assert any(row["subject_stream"] == stream for row in compact["entries"]) is shown
            await asyncio.sleep(0)
        await names_nothing(h, stream, tid)

    journey(tmp_path, monkeypatch, body)


def test_a_turn_less_than_a_millisecond_from_a_change_keeps_its_agent(tmp_path, monkeypatch):
    async def body(h, client, read, hand_over):
        tid, lead = h.first["thread_id"], await hand_over()

        def move(conn):
            with conn:
                conn.execute("""UPDATE v2_thread_events SET created_at='2099-01-01T00:00:00.200100Z' WHERE sequence=(
                    SELECT max(sequence) FROM v2_thread_events WHERE thread_id=? AND operation='lead_set')""", (tid,))
        await h.store.submit(drop_immutable)
        await h.store.submit(move)
        await says(h, lead["stream_id"], "Just before", "before", at="2099-01-01T00:00:00.200000Z")
        await says(h, lead["stream_id"], "At the change", "at", at="2099-01-01T00:00:00.200100Z")
        assert [text for text in texts(await read()) if "change" in text or "before" in text] == ["At the change"]

    journey(tmp_path, monkeypatch, body)


def drop_immutable(conn):
    with conn:
        for (name,) in conn.execute("""SELECT name FROM sqlite_schema WHERE type='trigger'
                AND tbl_name='v2_thread_events'""").fetchall():
            conn.execute(f'DROP TRIGGER "{name}"')


def test_many_turns_at_one_moment_page_exactly_and_an_archive_copy_adds_none(tmp_path, monkeypatch):
    async def body(h, client, read, hand_over):
        lead = await hand_over()
        moment = tags.timestamp()
        for n in range(80):
            await says(h, lead["stream_id"], f"Line {n}", f"line-{n}", at=moment)
        whole = keys(await read(limit=200))
        assert len(whole) == len(set(whole)) and len([1 for t in texts(await read(limit=200)) if t.startswith("Line")]) == 80

        async def walk():
            seen, key = [], None
            while True:
                page = await read(file=False, limit=2, **({"after_key": key} if key else {}))
                seen += keys(page)
                if not page["has_more"]:
                    return seen
                key = page["next_key"]
        assert await walk() == whole

        # Retention copies an event before it deletes it. Filing from either place, or from both again, changes nothing.
        from retention import Schema, ensure_archive

        def copy(conn):
            import sqlite3
            ensure_archive(conn.history_archive_path, Schema(conn))
            archive = sqlite3.connect(conn.history_archive_path)
            names = [row[1] for row in conn.execute("PRAGMA table_info(session_event_tail)")]
            rows = conn.execute(f"SELECT {','.join(names)} FROM session_event_tail").fetchall()
            with archive:
                archive.executemany(f"INSERT OR IGNORE INTO session_event_tail({','.join(names)}) "
                                    f"VALUES ({','.join('?' * len(names))})", map(tuple, rows))
            archive.close()
            with conn:
                conn.execute("UPDATE v2_thread_turn_periods SET cursor=0,state='open',filed=0")
        await h.ledger.write(copy)
        assert keys(await read(limit=200)) == whole
        assert await h.store.submit(lambda c: c.execute("SELECT count(*) FROM v2_thread_turns").fetchone()[0]) >= 80

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["pruned", "filed-later", "moved", "removed"])
def test_filed_turns_outlive_their_run_and_follow_an_ordinary_filing(tmp_path, monkeypatch, case):
    async def body(h, client, read, hand_over):
        tid, old = h.first["thread_id"], h.first["chat"]["stream_id"]
        await hand_over()
        before = await read()
        final = next(row for row in before["entries"] if (row.get("text") or "").startswith("The legend"))
        subject = dict(subject="direct_reply:" + final["subject_id"], stream=old)
        if case == "pruned":
            def prune(conn):
                with conn:
                    for table in ("v2_session_generation_history", "v2_session_generations", "sessions"):
                        conn.execute(f"DELETE FROM {table} WHERE host=? AND session_name=?", old.split(":"))
            await h.store.submit(prune)
            assert spoken(await read()) == h.said
            return
        other = (await command(h, "open", title="Another thread"))["thread_id"]
        await rpc(h, "tag.add", tag="thread:" + (other if case == "moved" else tid), **subject)
        if case == "removed":
            await rpc(h, "tag.remove", tag="thread:" + tid, **subject)
        page = await read()
        assert keys(page).count(("direct_reply", old, final["subject_id"])) == (1 if case == "filed-later" else 0)
        if case == "filed-later":
            assert spoken(page) == h.said

    journey(tmp_path, monkeypatch, body, timed=True)


@pytest.mark.parametrize("known", [True, False])
def test_a_reopened_thread_gives_its_lead_the_chat(tmp_path, monkeypatch, known):
    """The operator opened it with Plus. The woken agent or a new one answers in its own Chat, and only once."""
    async def run(h):
        from test_assistant_composite_addressing import COMPOSITE_CHAT
        h.ledger, filing = await prepare(h)
        h.composite.thread_ledger = h.ledger
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=_native_machine(tmp_path)))
        async with clients(h, tmp_path) as devices, operator(h, devices[1][1]) as client:
            await enable(h)
            first = await client.rpc(SPAWN, request_id="open", **choice())
            tid, old, desk = first["thread_id"], first["chat"], seat(h, SEAT_A)
            install_transcript(h, monkeypatch)

            async def talk(lead, key, text, reply):
                time.sleep(1.05)
                sent = await client.rpc("send", to_stream_id=lead["stream_id"], request_id=key, optimistic_id=key, text=text)
                assert sent["submission_confirmed"], sent
                await says(h, lead["stream_id"], reply, "reply-" + key)
                for _ in range(2):
                    await filing.tick()
                return (await client.rpc("thread_ledger.timeline", thread=tid, full=True))["entries"]

            async def change(action, message, **fields):
                await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id=message, message=message)
                return await rpc(h, "thread." + action, desk, thread_id=tid, request_id=message, reason=message,
                                 ruling_message_id=message, expected_revision=(await show(client, tid))["revision"], **fields)
            await talk(old, "before", "Which colour?", "Sage")

            def admitted(conn):
                """What a late answer of the first run needs to be filed."""
                rows = tags.receipt_rows(conn, "before", old["stream_id"]).fetchall()
                return thread_native.admission(conn, old["stream_id"], rows, for_filing=True)
            earlier = await h.ledger.write(admitted)
            await change("finish", "Close it")
            host, name = old["stream_id"].split(":", 1)
            await h.store.mark_closed(host, name, closed_at=tags.timestamp(), pane_status="pane_dead",
                                      expected_generation=old["generation"])
            name = name if known else "next"
            row = await h.sessions.open(host, name, provider="claude", pane_status="pane_alive", bootstrap_state="ready")
            lead = dict(stream_id=f"{host}:{name}", generation=row["session_generation"])
            h.gen[lead["stream_id"]] = lead["generation"]
            await change("reopen", "Open it again", lead=lead["stream_id"])
            shown = await show(client, tid)
            assert (shown["state"], shown["lead"], shown.get("chat")) == ("open", lead, lead)
            assert earlier and await h.ledger.write(admitted) == earlier
            # The thread stays the operator's.
            assert await h.store.read_feature(lambda conn: thread_chat.operator_opened(conn, tid))
            entries = await talk(lead, "after", "And the door?", "White")
            said = [(r["subject_kind"], r.get("text") or r["opening_words"]) for r in reversed(entries)
                    if r["subject_kind"] in ("direct_message", "direct_reply", "operator_message")]
            assert said == [("direct_message", "Which colour?"), ("direct_reply", "Sage"),
                            ("direct_message", "And the door?"), ("direct_reply", "White")]
            # The live Chat shows its own transcript. The thread adds no second copy.
            assert not any(r.get("full_text") for r in entries if r["subject_id"] and r.get("opening_words") == "White")
            source = dict(subject_kind="direct_message", subject_stream=lead["stream_id"], subject_id="after")
            if known:
                # The previous question still supports the objective, but cannot finish the newer exchange.
                old_source = dict(source, subject_id="before")
                writer = seat(h, lead["stream_id"])
                initial = await rpc(h, "thread.update", writer, thread_id=tid, key="goal", changes=[
                    dict(kind="objective", text="Choose the colours", source=old_source)])
                assert initial["changed"] == 1
                with pytest.raises(VerbError) as stale:
                    await rpc(h, "thread.update", writer, thread_id=tid, key="saved", changes=[
                        dict(kind="progress", outcome="Suggested sage", done=True, source=old_source)])
                assert stale.value.code == "thread_revision_conflict"
                assert stale.value.extra == {"latest_source": source}
            saved = await rpc(h, "thread.update", seat(h, lead["stream_id"]), thread_id=tid, key="saved", changes=[
                dict(kind="objective", text="Choose the colours", source=source),
                dict(kind="progress", outcome="White door", done=True, source=source)])
            assert saved["changed"] == 2
    monkeypatch.chdir(tmp_path)
    _run(tmp_path, run, front_desk=True)


@pytest.mark.parametrize("parent", [True, False])
@pytest.mark.parametrize("words", ["Look at the map.", "Look at the map. " * 40])
@pytest.mark.parametrize("native", [True, False])
def test_each_start_of_a_thread_is_marked_and_no_words_of_a_person(tmp_path, monkeypatch, native, words, parent):
    """By any way in and at any length, with the sender line of a parent or without one."""
    from unittest.mock import AsyncMock
    from start_threads import StartThreads
    from thread_turns import mark_private_line

    async def body(h, client, read, hand_over):
        h.store.mark_last_line, h.store.on_spawn_delivered = mark_private_line, StartThreads.launched
        brief = SpawnCtl._compose_spawn_brief(words, parent_stream_id="fixture:desk" if parent else "", spawn_id="any-key")
        wire, receipt = await h.server.spawnctl._prepare_brief(brief, AsyncMock(), stage_host="fixture", delivery_receipt={},
                                                               native_initial_prompt=native)
        assert receipt["transport"] == ("native_argv" if native else "staged" if len(words) > 256 else "direct")

        async def first_seen(name, text, *, desk=True, thread=h.first["thread_id"], started=True):
            """The marks of a chat in which these texts came in, one after the other."""
            stream = "fixture:" + name
            await h.store.open_session("fixture", name, provider="claude", pane_status="pane_alive")
            if started:
                await h.store.set_spawn_outcome("fixture", name, "delivered", request_id="any-key", delivery_receipt=receipt,
                    start_thread={"front_desk": desk, **({"thread_id": thread} if thread else {"no_thread_reason": "Check"})})
            for number, item in enumerate(text):
                await says(h, stream, item, f"{name}-{number}", role="user")
            rows = await h.store.project_session_events(await h.store.fetch_session_event_tail(stream, limit=30))
            return [row["raw"].get("private_thread_start", False) for row in rows]

        # The start itself, and the same words again from a person who types them in the terminal.
        assert await first_seen("start", [wire, wire, wire + " And the legend?"]) == [True, False, False]
        # A person who writes first, with words that begin like the start, equal a part of it or hold it.
        assert await first_seen("longer", [wire + " And the legend?"]) == [False]
        assert await first_seen("shorter", [wire[:-1]]) == [False]
        assert await first_seen("quoted", ["> " + wire]) == [False]
        # The very words of a start, in a chat that the service did not start with them.
        assert await first_seen("person", [wire], started=False) == [False]
        assert await first_seen("no-thread", [wire], thread=None) == [False]
        assert await first_seen("not-the-desk", [wire], desk=False) == [False]
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("binding", ["client_origin", "optimistic_id", "request_id", "receipt_id"])
def test_what_an_app_sent_is_never_taken_for_a_start(monkeypatch, binding):
    import thread_turns

    monkeypatch.setattr(thread_turns.tags, "bound_event", lambda *args: pytest.fail("nothing to look up"))
    event = {"kind": "USER", "text": "Look at the map.", "daemon_seq": 1, "raw": {}, binding: "app"}
    assert thread_turns.mark_private_line(None, event) is event


@pytest.mark.parametrize("delivered", [True, False])
def test_reopening_start_is_private_in_chat_and_after_another_lead(tmp_path, monkeypatch, delivered):
    from unittest.mock import AsyncMock
    from test_thread_registry import desk_reopen
    from start_threads import StartThreads
    from thread_turns import mark_private_line

    async def body(h, client, read, hand_over):
        tid, agent = h.first["thread_id"], "fixture:reopened"
        await command(h, "finish", tid)
        await h.store.open_session("fixture", "reopened", provider="claude", pane_status="pane_alive")
        h.store.mark_last_line = mark_private_line
        h.store.on_spawn_delivered = StartThreads.launched
        brief = SpawnCtl._compose_spawn_brief("a" * 512, parent_stream_id="fixture:assistant-backend-123", spawn_id="spawn-abc")
        wire, receipt = await h.server.spawnctl._prepare_brief(brief, AsyncMock(), stage_host="fixture", delivery_receipt={})
        if delivered:
            await h.store.set_spawn_outcome("fixture", "reopened", "delivered", request_id="spawn-abc",
                start_thread=dict(front_desk=True, thread_id=tid), delivery_evidence="staged_pointer", delivery_receipt=receipt)
        await says(h, agent, wire, "start", role="user")
        await desk_reopen(h, tid, "again", lead=agent)
        await says(h, agent, "Nothing new.", "quiet")
        await says(h, agent, "What can you report?", "question", role="user")
        await says(h, agent, "A real result.", "result")
        await says(h, agent, wire, "copy", role="user")
        await says(h, agent, "Nothing new.", "literal")
        await read()
        await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
        expected = ([] if delivered else ["Nothing new."]) + ["A real result.", "Nothing new."]
        assert [text for who, text in spoken(await read()) if who == agent] == expected
        rows = await h.store.fetch_session_event_tail(agent, limit=30)
        prompt, reply, *rest = await h.store.project_session_events(rows)
        assert prompt["raw"].get("private_thread_start", False) is delivered
        assert reply["raw"].get("private_last_line", False) is delivered
        assert all(not ({"private_thread_start", "private_last_line"} & row["raw"].keys()) for row in rest)
    journey(tmp_path, monkeypatch, body)
