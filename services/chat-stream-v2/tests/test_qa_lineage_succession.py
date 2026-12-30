"""QA lineage: a verified host-transfer successor of an authorizing ancestor.

Mirrors the real topology: two closed coordinator leads under a closed FD,
three counted rejects, and the FD's successors linked by completed transfers.
"""
import asyncio
import hashlib
import json

import pytest

import store_qa
from test_qa_dispatch_counter import SPEC, LEAD, TOKEN, state, send_msg, report_msg, issue

OLD_FD = "localhost:fdold"
LEAD2 = "localhost:lead2"
TOKEN2 = "qa-lineage-lead2-token"
MID = "localhost:fdmid"
FD = "localhost:fd"
FD_TOKEN = "qa-lineage-fd-token"


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


async def _generation(store, stream):
    host, name = stream.split(":", 1)
    return (await store.fetch_session(host, name))["session_generation"]


async def _transfer(store, command, edges, state_="complete", ready=1):
    rows = []
    for source, target in edges:
        rows.append((command, source, await _generation(store, source),
                     target, await _generation(store, target), ready))

    def write(conn):
        conn.execute(
            "INSERT INTO v2_host_transfers(command_id,composite,input_identity,dispatch_id,"
            "digest,state,expires_at,data) VALUES(?,?,?,?,?,?,?,?)",
            (command, "localhost:assistant", command, command, "d" * 64, state_, 0.0, "{}"))
        conn.executemany(
            "INSERT INTO v2_host_transfer_seats(command_id,source,source_generation,"
            "target,target_generation,ready) VALUES(?,?,?,?,?,?)", rows)
        conn.commit()
    await store.submit(write)


async def topology(**variant):
    """Build the counted rejects and the FD chain; `variant` breaks one link."""
    store, sessions, _, comms, ledger, server = await state()
    await sessions.open("localhost", "fdold", role="lead", spec_id=SPEC, spec_ids=[SPEC])
    await store.update_session("localhost", "lead", parent_stream_id=OLD_FD)
    await sessions.open("localhost", "lead2", role="lead", spec_id=SPEC, spec_ids=[SPEC],
                        parent_stream_id=OLD_FD, token_hash=_hash(TOKEN2),
                        token_hash_version="sha256:v1")
    await sessions.open("localhost", "qa4", role="qa", provider="claude", parent_stream_id=LEAD2,
                        spec_id=SPEC, spec_ids=[SPEC], bootstrap_state="ready")
    # Three commissions are admitted before any report lands, so all three count.
    commissions = (("qa1", LEAD, TOKEN), ("qa2", LEAD, TOKEN), ("qa4", LEAD2, TOKEN2))
    for name, sender, token in commissions:
        sent = await comms.send(send_msg(name, from_stream_id=sender, stream_token=token))
        assert sent["delivery"] == "landed", sent
    for name, _, _ in commissions:
        await ledger.ingest(report_msg(name))
    for name, sender, token in commissions:
        result = await issue(server, "adjudicate", report_id=f"reject-{name}", adjudicated_valid=True,
                             reason="valid", from_stream_id=sender, stream_token=token)
        assert result["type"].endswith(".ok"), result
    for name in ("lead", "lead2"):
        await store.update_session("localhost", name, status="closed")

    first = variant.get("mid_handoff_from", OLD_FD)
    await sessions.open("localhost", "fdmid", role="lead", spec_id=SPEC, spec_ids=[SPEC],
                        handoff_from_stream_id=first)
    await sessions.open("localhost", "fd", role="lead", spec_id=SPEC, spec_ids=[SPEC],
                        handoff_from_stream_id=variant.get("fd_handoff_from", MID),
                        token_hash=_hash(FD_TOKEN), token_hash_version="sha256:v1")
    await store.update_session("localhost", "fdold", status="closed")
    await store.update_session("localhost", "fdmid", status="closed")
    # The real chain also carries a failed attempt from the old FD.
    await sessions.open("localhost", "fdfailed", role="lead", spec_id=SPEC)
    await _transfer(store, "move-failed", [(OLD_FD, "localhost:fdfailed")], state_="failed")
    if not variant.get("no_first_transfer"):
        await _transfer(store, "move", [(OLD_FD, MID)], state_=variant.get("first_state", "complete"),
                        ready=variant.get("first_ready", 1))
    await _transfer(store, "return", [(MID, FD)])
    if variant.get("stale_source"):
        await store.submit(lambda c: (c.execute(
            "UPDATE v2_host_transfer_seats SET source_generation='stale' WHERE command_id='move'"), c.commit()))
    if variant.get("stale_target"):
        await store.submit(lambda c: (c.execute(
            "UPDATE v2_host_transfer_seats SET target_generation='stale' WHERE command_id='return'"), c.commit()))
    return store, sessions, server


async def _lineage(store, actor_generation=None, actor_stream=FD):
    def check(conn):
        actor = store_qa._session(conn, actor_stream)
        if actor_generation is not None:
            actor = dict(actor, session_generation=actor_generation)
        rejects = store_qa._rejects(conn, SPEC, "admission", 1)
        return [store_qa._authorized_lineage(conn, actor, r) for r in rejects]
    return await store.submit(check)


async def _diagnose(server, **fields):
    return await issue(server, "diagnose", diagnosis_id="lineage-pivot", diagnosis="wrong abstraction",
                       pivot="different acceptance scope", from_stream_id=FD, stream_token=FD_TOKEN, **fields)


def test_real_topology_fd_successor_diagnoses_all_three(monkeypatch):

    async def run():
        store, _, server = await topology()
        try:
            assert await _lineage(store) == [True, True, True]
            result = await _diagnose(server)
            assert result["type"] == "coordination.spec_issue.diagnose.ok", result
            assert sorted(json.loads(await store.submit(lambda c: c.execute(
                "SELECT report_ids FROM v2_qa_diagnoses WHERE diagnosis_id='lineage-pivot'"
            ).fetchone()[0]))) == ["reject-qa1", "reject-qa2", "reject-qa4"]
        finally:
            store.stop()

    asyncio.run(run())


def test_one_edge_verified_successor_of_ancestor_diagnoses(monkeypatch):

    async def run():
        store, sessions, server = await topology()
        try:
            await sessions.open("localhost", "fdone", role="lead", spec_id=SPEC, spec_ids=[SPEC],
                                handoff_from_stream_id=OLD_FD, token_hash=_hash("fdone-token"),
                                token_hash_version="sha256:v1")
            await _transfer(store, "move-one", [(OLD_FD, "localhost:fdone")])
            assert await _lineage(store, actor_stream="localhost:fdone") == [True, True, True]
            result = await issue(server, "diagnose", diagnosis_id="one-edge-pivot", diagnosis="wrong abstraction",
                                 pivot="different acceptance scope", from_stream_id="localhost:fdone",
                                 stream_token="fdone-token")
            assert result["type"] == "coordination.spec_issue.diagnose.ok", result
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("variant", [
    {"no_first_transfer": True},           # missing transfer evidence
    {"first_state": "failed"},             # only a failed transfer
    {"first_ready": 0},                    # complete transfer, seat not ready
    {"stale_source": True},                # recycled/stale source generation
    {"stale_target": True},                # stale target generation
    {"fd_handoff_from": "localhost:fdfailed"},  # pointer names a different predecessor
    {"mid_handoff_from": "localhost:fdfailed"},  # intermediate pointer mismatch
])
def test_unproven_custody_is_refused(monkeypatch, variant):

    async def run():
        store, _, server = await topology(**variant)
        try:
            assert await _lineage(store) == [False, False, False]
            result = await _diagnose(server)
            assert result.get("error_code") == "qa_unauthorized", result
        finally:
            store.stop()

    asyncio.run(run())


def test_stale_live_actor_generation_is_refused(monkeypatch):

    async def run():
        store, _, _ = await topology()
        try:
            assert await _lineage(store, actor_generation="previous-generation") == [False, False, False]
        finally:
            store.stop()

    asyncio.run(run())


def test_recycled_coordinator_generation_is_refused(monkeypatch):

    async def run():
        store, _, _ = await topology()
        try:
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_session_generations SET generation='recycled' WHERE host='localhost' AND session_name='lead'"),
                c.commit()))
            # lead's two commissions lose their anchor; lead2's commission still holds.
            assert await _lineage(store) == [False, False, True]
        finally:
            store.stop()

    asyncio.run(run())


def test_partial_ownership_refuses_diagnosis(monkeypatch):

    async def run():
        store, _, server = await topology()
        try:
            # lead2 is re-parented away from the old FD: the FD owns only two of three.
            await store.update_session("localhost", "lead2", parent_stream_id="localhost:elsewhere")
            assert await _lineage(store) == [True, True, False]
            assert (await _diagnose(server)).get("error_code") == "qa_unauthorized"
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("relation", ["sibling", "spec_only"])
def test_unrelated_actor_is_refused(monkeypatch, relation):

    async def run():
        store, sessions, server = await topology()
        try:
            fields = {"parent_stream_id": OLD_FD} if relation == "sibling" else {}
            await sessions.open("localhost", "other", role="lead", spec_id=SPEC, spec_ids=[SPEC],
                                token_hash=_hash("other-token"), token_hash_version="sha256:v1", **fields)
            result = await issue(server, "diagnose", diagnosis_id="other-pivot", diagnosis="wrong abstraction",
                                 pivot="different acceptance scope", from_stream_id="localhost:other",
                                 stream_token="other-token")
            assert result.get("error_code") == "qa_unauthorized", result
        finally:
            store.stop()

    asyncio.run(run())


def test_cyclic_chain_with_proven_edges_is_refused(monkeypatch):

    async def run():
        store, _, _ = await topology()
        try:
            # Both edges of fd <-> fdmid carry full custody, so only the cycle guard refuses.
            fd_generation = await _generation(store, FD)
            await store.update_session("localhost", "fdmid", handoff_from_stream_id=FD)
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_host_transfer_seats SET source=?, source_generation=? WHERE command_id='move'",
                (FD, fd_generation)), c.commit()))
            assert await asyncio.wait_for(_lineage(store), 10) == [False, False, False]
        finally:
            store.stop()

    asyncio.run(run())


def test_broken_chain_is_refused(monkeypatch):

    async def run():
        store, _, _ = await topology()
        try:
            await store.update_session("localhost", "fdmid", handoff_from_stream_id="localhost:gone")
            assert await _lineage(store) == [False, False, False]
        finally:
            store.stop()

    asyncio.run(run())


def test_closed_actor_is_refused_by_existing_gate(monkeypatch):

    async def run():
        store, _, server = await topology()
        try:
            await store.update_session("localhost", "fd", status="closed")
            result = await _diagnose(server)
            assert result["type"].endswith(".error"), result
        finally:
            store.stop()

    asyncio.run(run())


def test_duplicate_target_seat_is_schema_refused(monkeypatch):
    """One seat row per target, so an exact P->S edge cannot be ambiguous."""
    import sqlite3

    async def run():
        store, _, _ = await topology()
        try:
            def duplicate(conn):
                conn.execute(
                    "INSERT INTO v2_host_transfer_seats(command_id,source,source_generation,target,"
                    "target_generation,ready) VALUES('other','localhost:lead2','g',?,'g',1)", (FD,))
            with pytest.raises(sqlite3.IntegrityError):
                await store.submit(duplicate)
        finally:
            store.stop()

    asyncio.run(run())


def test_lane_lead_adjudicates_final_phase_outside_coordinator_lineage(monkeypatch):
    """The bound lead of the lane owning the spec adjudicates a final-phase
    commission it did not coordinate; an unbound lead with the same spec is not."""
    from test_planner_spec_qa import LANE_LEAD, LANE_TOKEN, _adjudicate, _bind_lane_lead, _commissioned_reject

    async def run():
        store, sessions, _, comms, ledger, server = await state()
        try:
            await _commissioned_reject(store, sessions, comms, ledger, phase='final')
            params = dict(adjudicated_valid=True, reason='lane lead ruling')
            refused = await _adjudicate(server, as_stream=LANE_LEAD, token=LANE_TOKEN, **params)
            assert refused['type'].endswith('.error') and refused['error_code'] == 'qa_unauthorized', refused
            await _bind_lane_lead(store)
            result = await _adjudicate(server, as_stream=LANE_LEAD, token=LANE_TOKEN, **params)
            assert result['type'].endswith('.ok'), result
            rows = await store.submit(lambda conn: [dict(r) for r in conn.execute(
                "SELECT actor FROM v2_qa_adjudications WHERE report_id='reject-qa1'")])
            assert rows == [{'actor': LANE_LEAD}]
        finally:
            store.stop()
    asyncio.run(run())


# -- Untagged commissioner diagnosis (spec_pentacle__qa_reject_limit_diagnose_deadlock_2026_12) --
# Live topology: the desk commissions both reviews without carrying the spec;
# its child lead carries the spec but owns neither commission.

from agent_orch import cli
from sessions import VerbError
from store import Store
from test_qa_dispatch_counter import send_msg as _send_msg

DESK = "localhost:desk"
DESK_TOKEN = "qa-untagged-desk-token"
OTHER_SPEC = "spec_pentacle__unrelated_desk_work"


async def _cli(server, monkeypatch, argv, *, stream, token):
    """Build the payload with the real CLI parser, dispatch it on the real server."""
    captured = {}
    monkeypatch.setattr(cli, "_coordination_request",
                        lambda args, payload, **_: captured.update(payload) or 0)
    args = cli.build_parser().parse_args(argv)
    assert args.func(args) == 0
    return (await server._dispatch(json.dumps(
        {**captured, "from_stream_id": stream, "stream_token": token})))[0]


def _diagnose_argv(ident, cycle=1):
    return ["spec-issue", "diagnose", "--spec-id", SPEC, "--surface", "admission",
            "--cycle", str(cycle), "--diagnosis-id", ident,
            "--diagnosis", "review exposed the wrong oracle", "--pivot", "repair the oracle first"]


async def _desk_rejects(store, comms, ledger, server, names, *, cycle=1, msg_id=0, prefix="reject"):
    """Desk-commissioned rejects adjudicated valid through the shipped --ruling path."""
    for name in names:
        sent = await comms.send(_send_msg(name, msg_id=msg_id, qa_cycle=cycle,
                                          from_stream_id=DESK, stream_token=DESK_TOKEN))
        assert sent["delivery"] == "landed", sent
        await ledger.ingest(report_msg(name, report_id=f"{prefix}-{name}", msg_id=msg_id))
        result = await issue(server, "adjudicate", report_id=f"{prefix}-{name}", cycle=cycle,
                             adjudicated_valid=True, reason="valid", ruling_id=f"ruling-{prefix}-{name}",
                             from_stream_id=DESK, stream_token=DESK_TOKEN)
        assert result["type"].endswith(".ok"), result


async def untagged_desk():
    store, sessions, tmux, comms, ledger, server = await state()
    await sessions.open("localhost", "desk", role="lead", spec_id=OTHER_SPEC, spec_ids=[OTHER_SPEC],
                        token_hash=_hash(DESK_TOKEN), token_hash_version="sha256:v1")
    await store.update_session("localhost", "lead", parent_stream_id=DESK)

    async def holder(candidate, generation):
        return candidate == DESK
    store.lifecycle_authority_holder = holder
    return store, sessions, tmux, comms, ledger, server


def test_untagged_commissioner_diagnoses_and_child_alone_cannot(monkeypatch):

    async def run():
        store, _, tmux, comms, ledger, server = await untagged_desk()
        try:
            await _desk_rejects(store, comms, ledger, server, ("qa1", "qa2"))
            before = len(tmux.pastes)
            with pytest.raises(VerbError) as exc:
                await comms.send(_send_msg("qa3", from_stream_id=DESK, stream_token=DESK_TOKEN))
            assert exc.value.code == "qa_dispatch_reject_limit"
            assert len(tmux.pastes) == before
            owner = {"status": "resolved", "stream_id": DESK, "generation": await _generation(store, DESK)}
            assert exc.value.extra["diagnosis_owner"] == owner
            assert (await issue(server, "show"))["diagnosis_owner"] == owner
            child = await _cli(server, monkeypatch, _diagnose_argv("child-pivot"), stream=LEAD, token=TOKEN)
            assert child.get("error_code") == "qa_unauthorized", child
            desk = await _cli(server, monkeypatch, _diagnose_argv("desk-pivot"), stream=DESK, token=DESK_TOKEN)
            assert desk["type"] == "coordination.spec_issue.diagnose.ok", desk
            assert desk["next_cycle"] == 2
            stored = await store.submit(lambda c: dict(c.execute(
                "SELECT * FROM v2_qa_diagnoses WHERE diagnosis_id='desk-pivot'").fetchone()))
            assert stored["actor"] == DESK and stored["actor_generation"] == await _generation(store, DESK)
            assert json.loads(stored["report_ids"]) == ["reject-qa1", "reject-qa2"]
            # The next eligible review enters cycle two; a second valid pair stops it again.
            await _desk_rejects(store, comms, ledger, server, ("qa3", "qa1"), cycle=2, msg_id=1, prefix="cycle2")
            with pytest.raises(VerbError) as exc:
                await comms.send(_send_msg("qa2", msg_id=1, qa_cycle=2,
                                           from_stream_id=DESK, stream_token=DESK_TOKEN))
            assert exc.value.code == "qa_dispatch_reject_limit"
            assert exc.value.extra["report_ids"] == ["cycle2-qa1", "cycle2-qa3"]
        finally:
            store.stop()

    asyncio.run(run())


async def _open_untagged(sessions, name, token, **fields):
    await sessions.open("localhost", name, role=fields.pop("role", "lead"), spec_id=OTHER_SPEC,
                        spec_ids=[OTHER_SPEC], token_hash=_hash(token), token_hash_version="sha256:v1", **fields)


async def _limit_refusal(comms, cycle=1, msg_id=0):
    with pytest.raises(VerbError) as exc:
        await comms.send(_send_msg("worker", msg_id=msg_id, qa_cycle=cycle))
    assert exc.value.code == "qa_dispatch_reject_limit"
    return exc.value.extra["diagnosis_owner"]


async def _verdicts(store):
    return await store.submit(lambda c: (
        [tuple(r) for r in c.execute(
            "SELECT report_id,adjudicated_valid,cycle FROM v2_qa_commissions ORDER BY report_id")],
        [tuple(r) for r in c.execute("SELECT report_id,adjudicated_valid,ruling_id FROM v2_qa_adjudications ORDER BY id")]))


def test_pr5_correctly_quoted_surface_adjudicates_and_ordinary_desk_handoff_stays_stopped(monkeypatch):
    """PR5 in isolation: a closed lead's reject plus a later desk reject on the derived surface.

    zsh `"$S:unknown"` applies the :u modifier (HARNESS_ERROR, caller input); the
    correctly quoted surface adjudicates through the normal path.
    """
    import shutil
    import subprocess
    surface = f"{SPEC}:unknown"

    async def run():
        store, sessions, _, comms, ledger, server = await untagged_desk()
        try:
            await store.update_session("localhost", "lead", status="open")
            sent = await comms.send(_send_msg("qa1", qa_surface=None))
            assert sent["delivery"] == "landed", sent
            await ledger.ingest(report_msg("qa1"))
            argv = ["spec-issue", "adjudicate", "reject-qa1", "--spec-id", SPEC, "--cycle", "1",
                    "--valid", "--reason", "in-scope defect", "--surface"]
            if shutil.which("zsh"):
                script = 'S=%s; print -r -- "$S:unknown"; print -r -- "${S}:unknown"' % SPEC
                mangled, quoted = subprocess.run(["zsh", "-fc", script], capture_output=True, text=True,
                                                 check=True).stdout.splitlines()
                assert quoted == surface and mangled == SPEC.upper() + "nknown"
                refused = await _cli(server, monkeypatch, argv + [mangled], stream=LEAD, token=TOKEN)
                assert refused.get("error_code") == "qa_report_binding_mismatch", refused
            result = await _cli(server, monkeypatch, argv + [surface], stream=LEAD, token=TOKEN)
            assert result["type"] == "coordination.spec_issue.adjudicate.ok", result
            # The commissioning lead closes; its desk reaches the current desk by ordinary handoff.
            await store.update_session("localhost", "lead", status="closed")
            await store.update_session("localhost", "desk", status="closed")
            await _open_untagged(sessions, "desk2", "desk2-token", handoff_from_stream_id=DESK)
            sent = await comms.send(_send_msg("qa2", qa_surface=None, from_stream_id="localhost:desk2",
                                              stream_token="desk2-token"))
            assert sent["delivery"] == "landed", sent
            await ledger.ingest(report_msg("qa2"))
            store.lifecycle_authority_holder = lambda candidate, generation: asyncio.sleep(
                0, candidate == "localhost:desk2")
            result = await issue(server, "adjudicate", surface=surface, report_id="reject-qa2",
                                 adjudicated_valid=True, reason="modeled second reject", ruling_id="pr5-r2",
                                 from_stream_id="localhost:desk2", stream_token="desk2-token")
            assert result["type"].endswith(".ok"), result
            shown = await issue(server, "show", surface=surface)
            assert shown["diagnosis_owner"] == {
                "status": "absent",
                "reason": "no open eligible commissioner or verified successor is common to every counted commission",
                "holders": {"reject-qa1": [], "reject-qa2": ["localhost:desk2"]},
            }
            before = await _verdicts(store)
            for stream, token in (("localhost:desk2", "desk2-token"), (LEAD, TOKEN)):
                refused = await issue(server, "diagnose", surface=surface, diagnosis_id="pr5-pivot",
                                      diagnosis="d", pivot="p", from_stream_id=stream, stream_token=token)
                assert refused["type"].endswith(".error"), refused
            assert (await issue(server, "show", surface=surface))["cycle"] == 1
            assert await _verdicts(store) == before
            # Only a verified host-transfer edge from the ancestor would supply the owner.
            await _transfer(store, "desk-move", [(DESK, "localhost:desk2")])
            owner = (await issue(server, "show", surface=surface))["diagnosis_owner"]
            assert owner["status"] == "resolved" and owner["stream_id"] == "localhost:desk2", owner
            result = await issue(server, "diagnose", surface=surface, diagnosis_id="pr5-pivot",
                                 diagnosis="d", pivot="p", from_stream_id="localhost:desk2",
                                 stream_token="desk2-token")
            assert result["next_cycle"] == 2, result
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "mixed_origins", "absent_successor", "competing_successors", "stale_generation",
    "unassigned_planner", "planner_wrong_phase", "parent_of_commissioner",
    "pending_transfer", "failed_transfer",
])
def test_diagnose_exception_withheld(monkeypatch, case):

    async def run():
        store, sessions, _, comms, ledger, server = await untagged_desk()
        try:
            caller, token = DESK, DESK_TOKEN
            if case == "parent_of_commissioner":
                # The child lead commissions both; its untagged parent desk gets no exception.
                for name in ("qa1", "qa2"):
                    await comms.send(_send_msg(name))
                    await ledger.ingest(report_msg(name))
                    assert (await issue(server, "adjudicate", report_id=f"reject-{name}",
                                        adjudicated_valid=True, reason="valid"))["type"].endswith(".ok")
            elif case == "mixed_origins":
                await _desk_rejects(store, comms, ledger, server, ("qa1",))
                await comms.send(_send_msg("qa2"))
                await ledger.ingest(report_msg("qa2"))
                assert (await issue(server, "adjudicate", report_id="reject-qa2",
                                    adjudicated_valid=True, reason="valid"))["type"].endswith(".ok")
            else:
                if case.startswith("planner"):
                    phase = "spec" if case == "unassigned_planner" else "implementation"
                    for name in ("qa1", "qa2"):
                        await store.update_session("localhost", name, phase=phase)
                await _desk_rejects(store, comms, ledger, server, ("qa1", "qa2"))
            if case == "absent_successor":
                # A new desk without a recorded handoff is not a successor.
                await store.update_session("localhost", "desk", status="closed")
                await _open_untagged(sessions, "desk3", "desk3-token")
                caller, token = "localhost:desk3", "desk3-token"
            elif case == "competing_successors":
                await store.update_session("localhost", "desk", status="closed")
                for name in ("succ1", "succ2"):
                    await _open_untagged(sessions, name, f"{name}-token", handoff_from_stream_id=DESK)
                caller, token = "localhost:succ1", "succ1-token"
            elif case == "stale_generation":
                await store.submit(lambda c: (c.execute(
                    "UPDATE v2_session_generations SET generation='reopened' "
                    "WHERE host='localhost' AND session_name='desk'"), c.commit()))
            elif case == "unassigned_planner":
                await store.update_session("localhost", "desk", role="planner", assigned_spec_id=OTHER_SPEC)
            elif case == "planner_wrong_phase":
                await store.update_session("localhost", "desk", role="planner", assigned_spec_id=SPEC)
            elif case.endswith("_transfer"):
                # A handoff pointer whose host transfer is unfinished does not move custody.
                await _open_untagged(sessions, "desk2", "desk2-token", handoff_from_stream_id=DESK)
                state_ = case.split("_")[0]
                await _transfer(store, f"desk-{state_}", [(DESK, "localhost:desk2")], state_=state_)
                if state_ == "failed":
                    await store.update_session("localhost", "desk", status="closed")
                caller, token = "localhost:desk2", "desk2-token"
            owner = (await issue(server, "show"))["diagnosis_owner"]
            expected = {
                "competing_successors": "ambiguous",
                "parent_of_commissioner": "resolved",
                "pending_transfer": "resolved",
            }.get(case, "absent")
            assert owner["status"] == expected, owner
            if case == "competing_successors":
                assert owner["candidates"] == ["localhost:succ1", "localhost:succ2"]
            if case == "parent_of_commissioner":
                assert owner["stream_id"] == LEAD
            if case == "pending_transfer":
                assert owner["stream_id"] == DESK
            assert await _limit_refusal(comms) == owner
            before = await _verdicts(store)
            result = await _cli(server, monkeypatch, _diagnose_argv("withheld"), stream=caller, token=token)
            assert result["type"].endswith(".error"), result
            assert result["error_code"] == "qa_spec_mismatch", result
            shown = await issue(server, "show")
            assert shown["cycle"] == 1 and shown["diagnoses"] == []
            assert await _verdicts(store) == before
        finally:
            store.stop()

    asyncio.run(run())


def test_spec_carrying_parent_keeps_existing_path_on_mixed_origins(monkeypatch):
    """Additive: the shipped ancestor path still diagnoses when no common owner exists."""

    async def run():
        store, _, _, comms, ledger, server = await untagged_desk()
        try:
            await _desk_rejects(store, comms, ledger, server, ("qa1",))
            await comms.send(_send_msg("qa2"))
            await ledger.ingest(report_msg("qa2"))
            assert (await issue(server, "adjudicate", report_id="reject-qa2",
                                adjudicated_valid=True, reason="valid"))["type"].endswith(".ok")
            assert (await issue(server, "show"))["diagnosis_owner"]["status"] == "absent"
            await store.update_session("localhost", "desk", spec_ids=[SPEC], qualified_spec_ids=[SPEC])
            result = await _cli(server, monkeypatch, _diagnose_argv("parent-pivot"), stream=DESK, token=DESK_TOKEN)
            assert result["next_cycle"] == 2, result
        finally:
            store.stop()

    asyncio.run(run())


def test_assigned_planner_commissioner_diagnoses_spec_phase(monkeypatch):

    async def run():
        store, _, _, comms, ledger, server = await untagged_desk()
        try:
            for name in ("qa1", "qa2"):
                await store.update_session("localhost", name, phase="spec")
            await _desk_rejects(store, comms, ledger, server, ("qa1", "qa2"))
            await store.update_session("localhost", "desk", role="planner", assigned_spec_id=SPEC)
            assert (await issue(server, "show"))["diagnosis_owner"]["stream_id"] == DESK
            result = await _cli(server, monkeypatch, _diagnose_argv("planner-pivot"), stream=DESK, token=DESK_TOKEN)
            assert result["next_cycle"] == 2, result
        finally:
            store.stop()

    asyncio.run(run())


def test_untagged_commissioner_retry_competing_ids_and_restart(monkeypatch, tmp_path):

    async def run():
        path = tmp_path / "deadlock.db"
        store, sessions, _, comms, ledger, server = await state(path)
        await _open_untagged(sessions, "desk", DESK_TOKEN)
        await store.update_session("localhost", "lead", parent_stream_id=DESK)
        store.lifecycle_authority_holder = lambda candidate, generation: asyncio.sleep(0, candidate == DESK)
        try:
            await _desk_rejects(store, comms, ledger, server, ("qa1", "qa2"))
            before = await _verdicts(store)
            results = await asyncio.gather(*(
                _cli(server, monkeypatch, _diagnose_argv(ident), stream=DESK, token=DESK_TOKEN)
                for ident in ("desk-pivot",) * 4 + ("other-pivot",) * 2))
            winners = {r["diagnosis_id"] for r in results if r["type"].endswith(".ok")}
            assert len(winners) == 1, results
            losers = [r for r in results if r["type"].endswith(".error")]
            assert all(r["error_code"] == "qa_cycle_conflict" for r in losers), losers
            shown = await issue(server, "show")
            assert len(shown["diagnoses"]) == 1 and shown["cycle"] == 2
            assert (await _verdicts(store))[0] == before[0]
            winner = winners.pop()
            generation = await _generation(store, DESK)
        finally:
            store.stop()
        reopened = Store(str(path))
        reopened.set_spec_identity_resolver(lambda value: value if value == SPEC else None)
        reopened.start()
        try:
            msg = {"spec_id": SPEC, "surface": "admission", "cycle": 1, "diagnosis_id": winner,
                   "diagnosis": "review exposed the wrong oracle", "pivot": "repair the oracle first"}
            replay = await reopened.qa_issue("diagnose", msg, actor=DESK, actor_generation=generation)
            assert replay["next_cycle"] == 2
            with pytest.raises(store_qa.QaError) as exc:
                await reopened.qa_issue("diagnose", dict(msg, pivot="changed"), actor=DESK,
                                        actor_generation=generation)
            assert exc.value.code == "qa_diagnosis_conflict"
            shown = await reopened.qa_issue("show", {"spec_id": SPEC, "surface": "admission"})
            assert len(shown["diagnoses"]) == 1 and shown["cycle"] == 2
        finally:
            reopened.stop()

    asyncio.run(run())


def test_handoff_during_diagnosis_and_former_owner(monkeypatch):

    async def run():
        store, sessions, _, comms, ledger, server = await untagged_desk()
        try:
            await _desk_rejects(store, comms, ledger, server, ("qa1", "qa2"))
            before = await _verdicts(store)

            async def handoff():
                await _open_untagged(sessions, "desk2", "desk2-token", handoff_from_stream_id=DESK)
            first, _ = await asyncio.gather(
                _cli(server, monkeypatch, _diagnose_argv("desk-pivot"), stream=DESK, token=DESK_TOKEN),
                handoff())
            # Either the desk committed first, or the handoff made it a former owner.
            assert first.get("next_cycle") == 2 or first.get("error_code") == "qa_spec_mismatch", first
            if first["type"].endswith(".error"):
                owner = (await issue(server, "show"))["diagnosis_owner"]
                assert owner["stream_id"] == "localhost:desk2", owner
                result = await _cli(server, monkeypatch, _diagnose_argv("desk2-pivot"),
                                    stream="localhost:desk2", token="desk2-token")
                assert result["next_cycle"] == 2, result
            shown = await issue(server, "show")
            assert len(shown["diagnoses"]) == 1 and shown["cycle"] == 2
            assert (await _verdicts(store))[0] == before[0]
            # Cycle two: the former desk (still open, handed off) cannot start a new diagnosis.
            store.lifecycle_authority_holder = lambda candidate, generation: asyncio.sleep(
                0, candidate in (DESK, "localhost:desk2"))
            await _desk_rejects(store, comms, ledger, server, ("qa3", "qa1"), cycle=2, msg_id=1, prefix="cycle2")
            owner = (await issue(server, "show"))["diagnosis_owner"]
            assert owner["stream_id"] == "localhost:desk2", owner
            former = await _cli(server, monkeypatch, _diagnose_argv("former-pivot", cycle=2),
                                stream=DESK, token=DESK_TOKEN)
            assert former.get("error_code") == "qa_spec_mismatch", former
            assert (await issue(server, "show"))["cycle"] == 2
        finally:
            store.stop()

    asyncio.run(run())


def test_untagged_owner_cannot_adjudicate_without_ruling(monkeypatch):
    """The carry exception is diagnose-only: adjudication by the untagged owner is unchanged."""

    async def run():
        store, _, _, comms, ledger, server = await untagged_desk()
        try:
            await _desk_rejects(store, comms, ledger, server, ("qa1", "qa2"))
            assert (await issue(server, "show"))["diagnosis_owner"]["stream_id"] == DESK
            before = await _verdicts(store)
            result = await issue(server, "adjudicate", report_id="reject-qa1", adjudicated_valid=False,
                                 reason="untagged owner without a ruling", from_stream_id=DESK,
                                 stream_token=DESK_TOKEN)
            assert result.get("error_code") == "qa_spec_mismatch", result
            assert await _verdicts(store) == before
        finally:
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["current", "rebind", "mixed", "unproven", "wrong_generation", "late", "legacy", "legacy_late"])
def test_bound_assistant_diagnoses_own_reports(monkeypatch, case):
    from test_assistant_hot_rebind import record_handoff_proof, _seat
    from v2_runtime import primary_assistant_name

    async def run():
        store, _, _, comms, ledger, server = await state()
        try:
            for stream, token in ((DESK, DESK_TOKEN), (FD, FD_TOKEN)):
                await _seat(store, stream, token_hash=_hash(token), token_hash_version="sha256:v1")
            env = {"stream_id": DESK, "generation": await _generation(store, DESK)}
            store.lifecycle_front_desk = {"name": primary_assistant_name(), "env_binding": env}
            if case == "late":
                store.lifecycle_front_desk = None
                for name in ("qa1", "qa2"):
                    await comms.send(_send_msg(name, from_stream_id=DESK, stream_token=DESK_TOKEN))
                    await ledger.ingest(report_msg(name))
                store.lifecycle_front_desk = {"name": primary_assistant_name(), "env_binding": env}
                for name in ("qa1", "qa2"):
                    ruled = await issue(server, "adjudicate", report_id=f"reject-{name}", adjudicated_valid=True,
                                        reason="valid", ruling_id=f"late-{name}", from_stream_id=DESK,
                                        stream_token=DESK_TOKEN)
                    assert ruled["type"].endswith(".ok"), ruled
                denied = await _cli(server, monkeypatch, _diagnose_argv("late"), stream=DESK, token=DESK_TOKEN)
                assert denied.get("error_code") == "qa_unauthorized", denied
                return
            await _desk_rejects(store, comms, ledger, server, ("qa1",))
            if case == "mixed":
                await comms.send(_send_msg("qa2"))
                await ledger.ingest(report_msg("qa2"))
                assert (await issue(server, "adjudicate", report_id="reject-qa2",
                                    adjudicated_valid=True, reason="valid"))["type"].endswith(".ok")
            else:
                await _desk_rejects(store, comms, ledger, server, ("qa2",))
            if case in {"legacy", "legacy_late"}:
                from datetime import datetime, timezone

                times = [datetime(2026, 12, 30, 1, m, s, tzinfo=timezone.utc).timestamp()
                         for m, s in ((7, 27), (15, 36))]
                assert 1798591441.2880268 < times[0] < times[1]

                def legacy(conn):
                    conn.executemany("UPDATE v2_qa_commissions SET desk_name=NULL,created_at=? WHERE report_id=?",
                                     zip(times, ("reject-qa1", "reject-qa2")))
                    conn.execute("INSERT INTO v2_lifecycle_authority_audit "
                                 "(action,actor_kind,result,target_stream_id,target_generation,created_at) "
                                 "VALUES ('fd_binding_change','seat','applied',?,?,?)",
                                 (DESK, env["generation"], 1798591441.2880268 if case == "legacy" else times[0]+1))
                    conn.commit()
                await store.submit(legacy)
            if case == "wrong_generation":
                await store.submit(lambda c: (c.execute(
                    "UPDATE v2_qa_commissions SET coordinator_generation='stale' WHERE report_id='reject-qa1'"),
                    c.commit()))
            active, other = (DESK, DESK_TOKEN), (FD, FD_TOKEN)
            if case == "unproven":
                store.lifecycle_front_desk["env_binding"] = {
                    "stream_id": FD, "generation": await _generation(store, FD)}
                active, other = other, active
            if case == "rebind":
                await record_handoff_proof(store, FD, DESK)
                generation = await _generation(store, FD)
                await store.rebind_assistant(env_binding=env, actor_stream_id=FD, actor_generation=generation,
                                             target_stream_id=FD, target_generation=generation,
                                             request_id="move-desk", expected_revision=0)
                active, other = other, active
            argv = _diagnose_argv("bound-pivot")
            for stream, token in (other, (LEAD, TOKEN), (active[0], other[1])):
                denied = await _cli(server, monkeypatch, argv, stream=stream, token=token)
                assert denied.get("error_code") == "qa_unauthorized", denied
            before = await issue(server, "show")
            result = await _cli(server, monkeypatch, argv, stream=active[0], token=active[1])
            if case in {"mixed", "unproven", "wrong_generation", "legacy_late"}:
                assert result.get("error_code") == "qa_unauthorized", result
                assert await issue(server, "show") == before
                return
            assert result["type"] == "coordination.spec_issue.diagnose.ok", result
            assert before["diagnosis_owner"] == {"status": "resolved", "stream_id": active[0],
                                                  "generation": await _generation(store, active[0])}
            assert json.loads(result["report_ids"]) == ["reject-qa1", "reject-qa2"]
            assert result["next_cycle"] == 2
            assert (await issue(server, "show"))["commissions"] == before["commissions"]
            sent = await comms.send(_send_msg("qa3", qa_cycle=2, from_stream_id=active[0], stream_token=active[1]))
            assert sent["delivery"] == "landed", sent
        finally:
            store.stop()

    asyncio.run(run())
