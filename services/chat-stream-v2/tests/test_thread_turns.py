"""The thread shows every turn of whichever agent led it, in full and in order, after any change of agent."""
import time

import pytest

import test_send_semantics
from claude_jsonl_norm import normalize_claude_jsonl_record
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_send_semantics import HOST
from test_thread_direct import OPERATOR, install_transcript
from test_thread_plus_manual import Pane, seat, show
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_spawn import SPAWN, SpawnCtl, _native_machine, choice, clients, enable, operator, prepare
import thread_tags as tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
LONG = " and one more reason" * 20


async def says(h, stream, text, key, *, role="assistant", final=True, **raw):
    host, name = stream.split(":", 1)
    event, = normalize_claude_jsonl_record({
        "type": role, "sessionId": "native-" + name, "uuid": key, "timestamp": tags.timestamp(), **raw,
        "message": {"role": role, "content": [{"type": "text", "text": text}],
                    **({"stop_reason": "end_turn" if final else "tool_use"} if role == "assistant" else {})},
    }, host=host, session_name=name)
    return await h.store.append_session_event(stream, event, identity=key, limit=1000)


def spoken(page):
    return [(row["subject_stream"], row["text"]) for row in reversed(page["entries"])
            if row["subject_kind"] in ("direct_message", "direct_reply", "operator_message")]


def journey(tmp_path, monkeypatch, body):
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
                sent = await client.rpc("send", to_stream_id=old, request_id=key, optimistic_id=key, text=text)
                assert sent["submission_confirmed"], sent
                time.sleep(1.05)  # A sent message is filed under its full second.
                said.append((old, text))

            async def answer(stream, text, key, **options):
                await says(h, stream, text, key, **options)
                time.sleep(1.05)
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

            async def read(**options):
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

    journey(tmp_path, monkeypatch, body)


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
        assert shown == ({turn for turn in h.said if turn[0] == old} if case == "hidden" else set())

    journey(tmp_path, monkeypatch, body)
