"""A thread keeps its replies through changes of lead and of desk."""
import json
import uuid

import pytest

import test_send_semantics
from sessions import VerbError
from store import Store
from store_assistant_binding import RESTORE_ACTOR
from test_assistant_composite_addressing import HOST, SEAT_A, SEAT_B, SENDER, _run
from test_assistant_recovery_command import SPEC
from test_thread_direct import close_lead
from test_thread_labels import app_reply, replies
from test_thread_plus_manual import Pane, assert_closed, seat, show
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_reply_ambiguity import forget_opening
from test_thread_reply_successors import FINAL, assignments, closed_origin, first_transfer
from test_thread_spawn import SpawnCtl, _native_machine, clients, operator, prepare
from test_thread_work_notice import drain, notices
from thread_filing import ThreadLedgerFiling
from thread_record import lookup
from thread_reply_duty import return_due
from thread_work_notice import SECURITY, WORK

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
NEXT = f"{HOST}:next-desk"
QUESTION = "Please check the legend."
ANSWER = "The legend matches."


async def swap(h, *, foreign=False):
    """Use a real named rebind. The foreign one is audited for another assistant only."""
    await h.store.open_session(
        *NEXT.split(":"), provider="codex", role="lead", visibility="default",
        pane_status="pane_alive", bootstrap_state="ready", effective_model="gpt-6.1-sol",
        effective_effort="medium", spec_id=SPEC, qualified_spec_ids=[SPEC],
        spec_binding_provenance=[dict(spec_id=SPEC, provenance="spawn_explicit",
                                      granting_principal="operator", granted_at="2026-01-01T00:00:00Z")])
    await h.sessions.refresh()
    generation = h.gen[NEXT] = (await h.store.fetch_session(*NEXT.split(":")))["session_generation"]
    proof = await h.store.rebind_assistant(
        env_binding=h.composite._env_binding(), actor_stream_id=NEXT, actor_generation=generation,
        target_stream_id=NEXT, target_generation=generation, request_id="swap", expected_revision=0,
        authorized_spec_ids=frozenset({SPEC}), name="second" if foreign else h.composite.config.name)
    assert proof["old_binding"]["generation"] == h.gen[SEAT_A]
    assert proof["new_binding"]["revision"] == 1
    if foreign:
        await h.store.recover_assistant_binding(name=h.composite.config.name, target_stream_id=NEXT,
                                                target_generation=generation)
    live = await h.composite.load_binding()
    assert (live["stream_id"], live["generation"], live["revision"]) == (NEXT, generation, 1)
    return seat(h, NEXT)


async def restore(h):
    """The daemon writes this successful same-stream transition without binding_name."""
    old = h.gen[SEAT_A]
    native = str(uuid.uuid4())
    await close_lead(h, dict(stream_id=SEAT_A, generation=old))
    episode = await h.store.restore_create_episode(
        name=h.composite.config.name, stream_id=SEAT_A, generation=old, expected_revision=0,
        claude_session_id=native, provider="claude", model="fixture", effort="high", trigger="pane_dead")
    eid = episode["episode_id"]
    opened = await h.sessions.open(*SEAT_A.split(":"), provider="claude", pane_status="pane_alive",
                                    claude_session_id=native)
    new = h.gen[SEAT_A] = opened["session_generation"]
    assert new != old
    assert await h.store.restore_transition(episode_id=eid, expect_state="pending", expect_attempt_seq=0,
                                           fields=dict(state="spawned", last_generation=new), audits=[])
    result = await h.store.restore_assistant_binding(episode_id=eid, env_binding=h.composite._env_binding())
    assert result["outcome"] == "ok"
    audit = await h.store.read_feature(lambda c: c.execute("""
        SELECT binding_name,actor_stream_id,actor_generation,old_binding_json,new_binding_json
        FROM v2_assistant_rebind_audit WHERE request_id=? AND outcome='ok'""",
        (f"assistant-restore:{eid}",)).fetchone())
    assert tuple(audit[:3]) == (None, RESTORE_ACTOR, old)
    for raw, gen, rev in ((audit[3], old, 0), (audit[4], new, 1)):
        binding = json.loads(raw)
        assert (binding["stream_id"], binding["generation"], binding["revision"]) == (SEAT_A, gen, rev)
    assert (await h.composite.load_binding())["generation"] == new
    return seat(h, SEAT_A)


async def save(client, tid):
    args = dict(thread_id=tid, request_id="followup", input=QUESTION)
    saved = await client.rpc("thread_ledger.thread.append.v2", **args)
    assert saved.get("state") == "saved", saved
    assert (await client.rpc("thread_ledger.thread.append.v2", **args))["dispatch_id"] == saved["dispatch_id"]
    return saved


async def former_refused(h, tid, sequence, dispatch):
    ref = dict(thread_id=tid, original_request_id="followup", assignment_sequence=sequence)
    old = seat(h, SEAT_B)
    with pytest.raises(VerbError, match="thread_lead_unverified"):
        await rpc(h, "thread.read.v2", old, request_id="old-read", **ref)
    with pytest.raises(VerbError, match="thread_lead_unverified"):
        await rpc(h, "thread.answer.v2", old, request_id="old-answer", **ref,
                  dispatch_id=dispatch, state="final", message="Obsolete answer")


async def roundtrip(h, client, tid, last, prior):
    current = await show(client, tid)
    assert current["lead"] == dict(stream_id=FINAL, generation=h.gen[FINAL])
    assert "chat" not in current and "chat_resume" not in current
    assert (await show(client, tid, legacy=True))["append_target"] == current["lead"]
    assert await replies(h, [tid]) == [True], "missing reply after desk swap"
    assert app_reply(current) and current["append_protocol"] == "composite_v2"
    assert current["append_target"] is None
    saved = await save(client, tid)
    await former_refused(h, tid, prior, saved["dispatch_id"])
    before = h.inputs_at(FINAL)
    for _ in range(2):
        await return_due(h.composite)
        await drain(h)
    notice, = [n for n in await notices(h) if n["notice_id"].startswith(WORK)]
    assert notice["delivered_at"] and notice["recipient_stream_id"] == FINAL
    assert json.loads(notice["metadata"])["root_generation"] == h.gen[FINAL]
    assert h.inputs_at(FINAL) == before + 1
    thread, key, flag, sequence, output = notice["body"].split("thread read ")[1].split()[:5]
    assert (thread, key, flag, int(sequence), output) == (tid, "followup", "--assignment-sequence", last, "--json")
    ref = dict(thread_id=tid, original_request_id=key, assignment_sequence=last)
    lead = seat(h, FINAL)
    read = await rpc(h, "thread.read.v2", lead, request_id="read", **ref)
    assert read["input"] == QUESTION and read["dispatch_id"] == saved["dispatch_id"]
    result = await rpc(h, "thread.answer.v2", lead, request_id="answer", **ref,
                       dispatch_id=read["dispatch_id"], state="final", message=ANSWER)
    assert result["state"] == "answered"
    await ThreadLedgerFiling(h.ledger).tick()
    history = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
    texts = [r.get("text") for r in history["entries"]]
    assert texts.count(QUESTION) == texts.count(ANSWER) == 1 and "Obsolete answer" not in texts


async def stopped(h, client, tid, prior, saved):
    assert await replies(h, [tid]) == [False]
    await assert_closed(client, tid)
    await former_refused(h, tid, prior, saved["dispatch_id"])
    before = h.inputs_at(FINAL)
    for _ in range(2):
        await return_due(h.composite)
        row = await h.store.read_feature(lambda c: dict(lookup(c, "followup")))
        assert row["dispatch_id"] == saved["dispatch_id"]
        assert row["error_code"] == SECURITY and row["answered_by_event_id"] is None
    assert not any(n["notice_id"].startswith(WORK) for n in await notices(h))
    assert h.inputs_at(FINAL) == before == 0


@pytest.mark.parametrize("case", ["visible", "hidden", "restore", "foreign-actor", "foreign-binding", "former"])
def test_reply_roundtrip(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "trip.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        machine = _native_machine(tmp_path)
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(), machine=machine))
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            desk = seat(h, SEAT_A)
            initial_desk = (SEAT_A, h.gen[SEAT_A])
            tid, _, _ = await closed_origin(h, client, filing, monkeypatch, desk)
            await first_transfer(h, client, machine, tid, desk)
            if case == "former":
                await command(h, "lead.clear", tid, caller=desk)
            if case == "foreign-actor":
                await command(h, "lead.set", tid, stream=SENDER)
            else:
                await command(h, "lead.set", tid, caller=desk, stream=SENDER)
            if case == "restore":
                desk = await restore(h)
            else:
                desk = await swap(h, foreign=case == "foreign-binding")
            opened = await h.sessions.open(*FINAL.split(":"), provider="codex", pane_status="pane_alive")
            h.gen[FINAL] = opened["session_generation"]
            if case != "visible":
                await h.store.update_session(*FINAL.split(":"), visibility="hidden")
                await h.sessions.refresh()
            row = await h.store.fetch_session(*FINAL.split(":"))
            assert (row["visibility"] == "hidden") == (case != "visible")
            await command(h, "lead.set", tid, caller=desk, stream=FINAL)
            _, original, resume, middle, last = await h.store.read_feature(lambda c: assignments(c, tid))
            assert original[1:3] == initial_desk
            assert resume[1:4] == ("thread-resume", None, SEAT_B)
            assert resume[4] == original[6] and resume[5:] == (SEAT_B, h.gen[SEAT_B])
            assert middle[3:5] == ((None, None) if case == "former" else resume[5:])
            if case == "foreign-actor":
                assert middle[2] is None
            else:
                assert middle[1:3] == original[1:3]
            assert last[1:3] == (desk["stream_id"], desk["session_generation"])
            assert last[1:3] != initial_desk
            assert last[3:5] == middle[5:] == (SENDER, h.gen[SENDER])
            if case != "foreign-binding":
                await roundtrip(h, client, tid, last[0], resume[0])
                return
            # The opening keeps the thread whatever the desk's record says. Without it the same change opens nothing.
            saved = await save(client, tid)
            await h.store.submit(lambda c: forget_opening(c, tid))
            await stopped(h, client, tid, resume[0], saved)

    _run(tmp_path, journey, front_desk=True)
