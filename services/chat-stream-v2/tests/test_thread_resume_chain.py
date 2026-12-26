"""Keep a launch receipt across multiple service restarts without an intervening show."""
import pytest

from _shared.operator_auth import OperatorCredentialRegistry
from test_thread_install_journey import exchange, named_chat, service
from test_thread_lead_resume import resume
from test_thread_plus_manual import Pane, die, show
from test_thread_spawn import _native_machine


def break_first(conn, case, tid, sid, generation):
    # Keep the final hop intact. No suffix of a broken chain may be advertised.
    with conn:
        if case == "transfer":
            changed = conn.execute("""UPDATE v2_thread_events SET actor='operator:fixture'
                WHERE sequence=(SELECT min(sequence) FROM v2_thread_events
                    WHERE thread_id=? AND actor='thread-resume')""", (tid,))
        elif case == "identity":
            changed = conn.execute("""UPDATE v2_session_generation_history SET native_session_id='other'
                WHERE host=? AND session_name=? AND generation=?""", (*sid.split(":", 1), generation))
        else:
            action = {"missing": "DELETE FROM v2_thread_former_chats",
                      "gap": "UPDATE v2_thread_former_chats SET ceiling=ceiling+1",
                      "foreign": "UPDATE v2_thread_former_chats SET spawn_key='other'"}[case]
            changed = conn.execute(action + " WHERE thread_id=? AND stream_id=? AND generation=?",
                                   (tid, sid, generation))
        assert changed.rowcount == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("case", ["two", "three", "missing", "gap", "foreign", "identity", "transfer"])
async def test_saved_launch_across_resumes(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("PENTACLE_MEMORY_ROOT", raising=False)
    monkeypatch.delenv("PENTACLE_DESK_STAMP_CONFIG", raising=False)
    _, envelope = OperatorCredentialRegistry(tmp_path / "operators.json").issue("pentacle")
    pane, machine = Pane(), _native_machine(tmp_path)
    async with service(tmp_path, pane, machine, envelope) as (h, client, _):
        tid, original = await named_chat(client, "plus", "Trip notes")
        sid = original["stream_id"]
        generations = [original["generation"]]
        await die(h, pane, original)
        native = (await h.store.fetch_session(*sid.split(":")))["claude_session_id"]
        assert native

    count = 3 if case == "three" else 2
    for hop in range(1, count + 1):
        async with service(tmp_path, pane, machine, envelope) as (h, client, filing):
            await resume(client, machine, sid, native, key=f"resume-{hop}")
            current = await h.store.fetch_session(*sid.split(":"))
            assert current["claude_session_id"] == native and current["status"] == "open"
            generation = current["session_generation"]
            assert generation not in generations
            generations.append(generation)
            live = dict(stream_id=sid, generation=generation)
            await filing.tick()
            if hop < count:
                await die(h, pane, live)
                continue
            if case not in ("two", "three"):
                await h.store.submit(lambda conn: break_first(conn, case, tid, sid, generations[0]))
            shown = await show(client, tid)
            assert shown["lead_qualifies"] and shown["chat"] == shown["lead"] == live
            if case not in ("two", "three"):
                assert "chat_resume" not in shown, "broken chain advertised"
                return
            assert shown.get("chat_resume") == dict(
                live, thread_id=tid, previous_generation=generations[-2],
                earlier_generations=generations[:-2]), "missing full resume chain"
            for index, stale in enumerate(generations[:-1]):
                key = f"queued-{index}"
                result = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key,
                                          text="Old draft", expected_chat=dict(thread_id=tid, generation=stale))
                assert result.get("error_code") == "thread_chat_stale" and not h.tmux.inputs
            await exchange(h, client, filing, tid, live, native, monkeypatch)
