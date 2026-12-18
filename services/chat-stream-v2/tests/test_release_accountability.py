"""Release accountability survives handoff only for independently granted items."""
import asyncio
import json
from pathlib import Path

import pytest

from main import assemble_sessions
from spawnctl import SpawnCtl
from store import Store
from _shared.specs_service import SpecsSubsystem
from work_attendance import attendance_ids, attendance_conn

IDS = [f"spec_demo__item_{i:02}" for i in range(5)]
GRANTED = "2026-12-16T09:00:00Z"


def _catalog(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    for identity in IDS:
        folder = root / "work" / "in_progress" / identity.removeprefix("spec_")
        folder.mkdir(parents=True)
        (folder / "spec.md").write_text(
            f"---\nid: {identity}\ntitle: Item\nstatus: in_progress\n---\n\n## Goal\n\nx\n", encoding="utf-8")
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(root))
    return SpecsSubsystem(session_summaries=lambda: [], changed_callback=lambda _ids: None)


async def _bind(ctl, *args):
    """Resolve a binding and settle its grant reads on the writer, as SpawnCtl._spawn_impl does."""
    from work_attendance import settle_spawn_grants_conn
    binding = await ctl._resolve_spec_binding(*args)
    if getattr(binding, "grant_reads", None):
        binding["spec_binding_provenance"] = await ctl.store.submit(lambda conn: settle_spawn_grants_conn(
            conn, binding["spec_binding_provenance"], binding.grant_reads))
    return binding


def _grant(spec, kind, principal="operator"):
    return {"spec_id": spec, "provenance": kind, "granting_principal": principal, "granted_at": GRANTED}


def test_handoff_keeps_independently_granted_release_attendance(tmp_path, monkeypatch):
    """The 2026-12-16 incident: five bindings handed over, one attended."""
    from work_attendance import release_ids

    async def run():
        store = Store(":memory:"); store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, local_host="alpha"), specs=_catalog(tmp_path, monkeypatch))
            granted = [_grant(IDS[0], "spawn_explicit"), _grant(IDS[1], "spawn_explicit"),
                       _grant(IDS[2], "operator_v2"), _grant(IDS[3], "spawn_explicit"),
                       _grant(IDS[4], "parent_inherited", "alpha:parent")]
            await store.open_session("alpha", "old", role="lead", assigned_spec_id=IDS[0],
                                     spec_ids=IDS, spec_binding_provenance=granted)
            binding = await _bind(ctl,
                {"handoff": True, "handoff_from_stream_id": "alpha:old",
                 "_auth_context": {"token_verified": True, "stream_id": "alpha:old"}}, "alpha", "new")
            await store.open_session("alpha", "new", role="lead", **binding)
            row = await store.fetch_session("alpha", "new")
            # four held grants carry; the context-only tag does not
            assert attendance_ids(row) == set(IDS[:4])
            context = next(g for g in row["spec_binding_provenance"] if g["spec_id"] == IDS[4])
            assert context["provenance"] == "handoff_inherited"
            assert context["granting_principal"] == "alpha:old"
            assert IDS[4] not in release_ids(row)
            assert row["assigned_spec_id"] == IDS[0]
        finally:
            store.stop()
    asyncio.run(run())


def _incident(principal_self):
    """Four operator spawn commissions and one self-attachment, as on 2026-12-16."""
    return [_grant(IDS[i], "spawn_explicit") for i in range(4)] + [
        _grant(IDS[4], "operator_v2", principal_self)]


async def _handoff(ctl, store, source, target):
    binding = await _bind(ctl,
        {"handoff": True, "handoff_from_stream_id": f"alpha:{source}",
         "_auth_context": {"token_verified": True, "stream_id": f"alpha:{source}"}}, "alpha", target)
    await store.open_session("alpha", target, role="lead", **binding)
    await store.update_session("alpha", source, status="closed")
    return await store.fetch_session("alpha", target)


def test_five_follow_ups_survive_two_handoffs_with_four_release_grants(tmp_path, monkeypatch):
    from work_attendance import grant_class, release_ids
    from work_owed import _owners

    async def run():
        store = Store(":memory:"); store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, local_host="alpha"), specs=_catalog(tmp_path, monkeypatch))
            await store.open_session("alpha", "old", role="lead", assigned_spec_id=IDS[0],
                                     spec_ids=IDS, spec_binding_provenance=_incident("alpha:old"))
            for source, target in (("old", "mid"), ("mid", "new")):
                row = await _handoff(ctl, store, source, target)
                assert attendance_ids(row) == set(IDS)
                assert release_ids(row) == set(IDS[:4])
                assert row["assigned_spec_id"] == IDS[0]
            mobile = next(g for g in row["spec_binding_provenance"] if g["spec_id"] == IDS[4])
            assert grant_class(row, mobile) == "self" and mobile["carried_from"] == "alpha:mid"
            owned = await store.submit(lambda conn: sorted(
                spec for spec, stream, _ in _owners(conn).values() if stream == "alpha:new"))
            assert owned == IDS
        finally:
            store.stop()
    asyncio.run(run())


def test_context_child_and_forged_caller_gain_no_release(tmp_path, monkeypatch):
    from work_attendance import release_ids

    async def run():
        store = Store(":memory:"); store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, local_host="alpha"), specs=_catalog(tmp_path, monkeypatch))
            await store.open_session("alpha", "lead", role="lead", assigned_spec_id=IDS[0],
                                     spec_ids=IDS[:2], spec_binding_provenance=_incident("alpha:lead")[:2])
            # A child spawned without its own ids inherits context only.
            context = await _bind(ctl,
                {"parent_stream_id": "alpha:lead",
                 "_auth_context": {"token_verified": True, "stream_id": "alpha:lead"}}, "alpha", "child")
            assert {g["provenance"] for g in context["spec_binding_provenance"]} == {"parent_inherited"}
            assert release_ids({**context, "role": "lead", "host": "alpha", "session_name": "child"}) == set()
            # An explicit split commission names the authenticated parent; a forged caller field is ignored.
            split = await _bind(ctl,
                {"spec_ids": [IDS[1]], "role": "lead", "parent_stream_id": "alpha:lead", "caller_stream_id": "alpha:forged",
                 "from_stream_id": "alpha:forged",
                 "_auth_context": {"token_verified": True, "stream_id": "alpha:lead"}}, "alpha", "split")
            grant = split["spec_binding_provenance"][0]
            assert (grant["granting_principal"], grant["grantor_class"]) == ("alpha:lead", "parent")
            assert release_ids({**split, "role": "lead", "host": "alpha", "session_name": "split"}) == {IDS[1]}
            # Unauthenticated requests cannot commission release.
            bare = await _bind(ctl,
                {"spec_ids": [IDS[2]], "caller_stream_id": "operator"}, "alpha", "bare")
            assert bare["spec_binding_provenance"][0]["grantor_class"] == "unauthenticated"
            assert release_ids({**bare, "role": "lead", "host": "alpha", "session_name": "bare"}) == set()
        finally:
            store.stop()
    asyncio.run(run())


# Release results through the real report writer, close requests and pending closure.
from test_report_status_freshness import Fixture, SPEC, OTHER  # noqa: E402
from sessions import VerbError  # noqa: E402


def _commission(*specs, principal="fixture:boss", kind="spawn_explicit", grantor="parent", **extra):
    return [{"spec_id": spec, "provenance": kind, "granting_principal": principal, "granted_at": GRANTED,
             "grantor_class": grantor, **extra} for spec in specs]


async def _lead(f, name, specs, provenance, role="lead"):
    from unittest.mock import patch
    # A grant records the grantee's role when issued, as the daemon does.
    provenance = [{"grantee_role": role, **grant} for grant in provenance]
    with patch("time.time", return_value=f.clock):
        row = await f.sessions.open("fixture", name, provider="shell", no_watch=True, pane_status="pane_alive",
                                    role=role, spec_ids=list(specs), assigned_spec_id=specs[0],
                                    spec_binding_provenance=provenance)
    return row["session_generation"]


def _release(*entries):
    return {"details": {"release": list(entries)}}


SHIP = {"spec_id": SPEC, "outcome": "deployed", "candidate": "abc1234", "evidence": ["report:builder", "report:qa"],
        "installed": ["readback:host-a"]}


async def _refused(f, name, identity, details):
    with pytest.raises(VerbError) as caught:
        await f.report(name, identity, **details)
    return caught.value.code


@pytest.mark.asyncio
async def test_release_results_certify_only_the_accountable_lead_and_survive_restart(tmp_path, monkeypatch):
    from release_accountability import certification_conn, release_state_conn
    from work_owed import owed_dispositions_conn

    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        generation = await _lead(f, "lead", [SPEC, OTHER], _commission(SPEC, OTHER))
        await f.seat("qa", role="qa")
        await f.seat("worker", role="worker")
        await _lead(f, "selfie", [SPEC], _commission(SPEC, principal="fixture:selfie", kind="operator_v2",
                                                     grantor="self"))
        # A reviewer, a self-attached lead, a duplicate and an unproved deployment are all refused.
        assert await _refused(f, "worker", "worker-release", _release(SHIP)) == "report_release_unauthorized"
        assert await _refused(f, "selfie", "self-release", _release(SHIP)) == "report_release_unauthorized"
        assert await _refused(f, "lead", "twice", _release(SHIP, SHIP)) == "report_release_duplicate"
        bare = {**SHIP, "installed": []}
        assert await _refused(f, "lead", "bare", _release(bare)) == "report_release_invalid"
        # One release names exactly what shipped; the reviewed sibling is not shipped.
        reviewed = {"spec_id": OTHER, "outcome": "reviewed", "candidate": "abc1234"}
        await f.report("lead", "release", **_release(SHIP, reviewed))
        # A generic done report or QA verdict records nothing.
        await f.report("qa", "verdict", qa_verdict="accept", target_sha="a" * 40)
        states = await f.store.submit(lambda conn: [release_state_conn(conn, s)["shipped"] for s in (SPEC, OTHER)])
        assert states == [True, False]

        call = lambda spec: {"type": "work.release.certify", "spec_id": spec, "report_id": "release",
                             "operation": "completed", "expected": {"spec.md": "1" * 64, "summary.md": "2" * 64},
                             "_auth_context": {"token_verified": True, "stream_id": "fixture:lead",
                                               "session_generation": generation}}
        from release_accountability import certify_conn
        ticket = await f.store._external_work_txn(lambda conn: certify_conn(conn, call(SPEC), call(SPEC)["_auth_context"]))
        with pytest.raises(VerbError) as caught:
            await f.store._external_work_txn(lambda conn: certify_conn(conn, call(OTHER), call(OTHER)["_auth_context"]))
        assert caught.value.code == "work_release_uncertified"
        forged = {**call(SPEC)["_auth_context"], "stream_id": "fixture:worker"}
        with pytest.raises(VerbError):
            await f.store._external_work_txn(lambda conn: certify_conn(conn, call(SPEC), forged))
        check = lambda: f.store.submit(lambda conn: certification_conn(conn, ticket["certification_id"]))
        assert (await check())["certified"] is True
        # A lost reply retries to the same request; a dead lead loses authority until it is live again.
        again = await f.store._external_work_txn(lambda conn: certify_conn(conn, call(SPEC), call(SPEC)["_auth_context"]))
        assert again["certification_id"] == ticket["certification_id"]
        await f.store.update_session("fixture", "lead", pane_status="pane_dead")
        assert (await check())["cause"] == "not_live_lead"
        await f.store.update_session("fixture", "lead", pane_status="pane_alive")

        # Shipped and still open: the exception survives a daemon restart.
        f.store.stop(); f.open_store()
        pending = await f.store.submit(lambda conn: owed_dispositions_conn(conn)["shipped_pending_closure"])
        assert [(p["spec_id"], p["recipient_stream_id"]) for p in pending] == [(SPEC, "fixture:lead")]

        # A true handoff moves authority: the old close request goes stale and the reminder follows.
        successor = await _lead(f, "next", [SPEC], _commission(SPEC, carried_from="fixture:lead",
                                                                carried_generation=generation))
        assert (await check())["cause"] == "handed_off"
        pending = await f.store.submit(lambda conn: owed_dispositions_conn(conn)["shipped_pending_closure"])
        assert pending[0]["recipient_stream_id"] == "fixture:next"
        # Only the current holder can withdraw the result, and withdrawal clears the exception.
        withdrawal = {"spec_id": SPEC, "outcome": "withdrawn", "candidate": "abc1234", "withdraws": "release"}
        assert await _refused(f, "lead", "old-withdraw", _release(withdrawal)) == "report_release_unauthorized"
        await f.report("next", "withdraw", **_release(withdrawal))
        assert await f.store.submit(lambda conn: owed_dispositions_conn(conn)["shipped_pending_closure"]) == []
        assert successor
    finally:
        f.store.stop()


# ---- QA 69760839 blocking subjects: each fails on 48f76ebe ----

def test_explicit_subset_handoff_carries_held_grants_and_leaves_omitted_custody(tmp_path, monkeypatch):
    from work_attendance import grant_class, release_ids
    from work_owed import owed_dispositions_conn

    async def run():
        store = Store(":memory:"); store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, local_host="alpha"), specs=_catalog(tmp_path, monkeypatch))
            await store.open_session("alpha", "old", role="lead", assigned_spec_id=IDS[0],
                                     spec_ids=IDS, spec_binding_provenance=_incident("alpha:old"))
            row = await store.fetch_session("alpha", "old")
            auth = {"token_verified": True, "stream_id": "alpha:old", "session_generation": row["session_generation"]}
            binding = await _bind(ctl, {"spec_ids": IDS[:2], "handoff": True,
                                                       "handoff_from_stream_id": "alpha:old", "_auth_context": auth},
                                                      "alpha", "next")
            await store.open_session("alpha", "next", role="lead", **binding)
            successor = await store.fetch_session("alpha", "next")
            assert release_ids(successor) == set(IDS[:2])
            assert {grant_class(successor, g) for g in successor["spec_binding_provenance"]} == {"legacy_spawn"}
            assert {g["carried_from"] for g in successor["spec_binding_provenance"]} == {"alpha:old"}
            # The omitted items stay with the predecessor and become its visible debt when it ends.
            await store.update_session("alpha", "old", status="closed")
            owed = await store.submit(lambda conn: {(d["spec_id"], d["closing_stream_id"])
                                                     for d in owed_dispositions_conn(conn)["items"]})
            assert {(spec, "alpha:old") for spec in IDS[2:]} <= owed
            assert not {spec for spec, _ in owed} & set(IDS[:2])
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_transferred_generation_never_regains_authority(tmp_path, monkeypatch):
    from release_accountability import certification_conn, certify_conn

    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        old = await _lead(f, "old", [SPEC], _commission(SPEC))
        await f.report("old", "r1", **_release(SHIP))
        auth = {"token_verified": True, "stream_id": "fixture:old", "session_generation": old}
        msg = {"spec_id": SPEC, "report_id": "r1", "operation": "completed",
               "expected": {"spec.md": "1" * 64, "summary.md": "2" * 64}}
        ticket = await f.store._external_work_txn(lambda conn: certify_conn(conn, msg, auth))
        valid = lambda: f.store.submit(lambda conn: certification_conn(conn, ticket["certification_id"])["certified"])
        mid = await _lead(f, "mid", [SPEC], _commission(SPEC, carried_from="fixture:old", carried_generation=old))
        assert await valid() is False
        await _lead(f, "last", [SPEC], _commission(SPEC, carried_from="fixture:mid", carried_generation=mid))
        await f.store.update_session("fixture", "mid", status="closed")
        assert await valid() is False
        await f.store.update_session("fixture", "last", status="closed")
        assert await valid() is False
        f.store.stop(); f.open_store()
        assert await valid() is False
    finally:
        f.store.stop()


@pytest.mark.asyncio
async def test_role_change_confers_no_release_authority(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        await _lead(f, "worker", [SPEC], _commission(SPEC), role="worker")
        assert await _refused(f, "worker", "r0", _release(SHIP)) == "report_release_unauthorized"
        await f.store.update_session("fixture", "worker", role="lead")
        assert await _refused(f, "worker", "r1", _release(SHIP)) == "report_release_unauthorized"
        # A grant naming its class but not the grantee's role is ambiguous, so it confers nothing either.
        await f.sessions.open("fixture", "vague", provider="shell", no_watch=True, pane_status="pane_alive",
                              role="lead", spec_ids=[SPEC], assigned_spec_id=SPEC,
                              spec_binding_provenance=_commission(SPEC))
        assert await _refused(f, "vague", "r2", _release(SHIP)) == "report_release_unauthorized"
    finally:
        f.store.stop()


@pytest.mark.asyncio
async def test_later_acceptance_cannot_hide_an_unwithdrawn_deployment(tmp_path, monkeypatch):
    from release_accountability import release_state_conn
    from work_owed import owed_dispositions_conn

    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        await _lead(f, "lead", [SPEC], _commission(SPEC))
        await f.report("lead", "r1", **_release(SHIP))
        f.clock += 2
        bare = {"spec_id": SPEC, "outcome": "accepted", "candidate": "other"}
        assert await _refused(f, "lead", "r2", _release(bare)) == "report_release_invalid"
        await f.report("lead", "r3", **_release({**bare, "evidence": ["review:operator"]}))
        state = await f.store.submit(lambda conn: release_state_conn(conn, SPEC))
        assert state["shipped"] is True and state["report_id"] == "r1"
        pending = await f.store.submit(lambda conn: owed_dispositions_conn(conn)["shipped_pending_closure"])
        assert [p["report_id"] for p in pending] == ["r1"]
    finally:
        f.store.stop()


@pytest.mark.asyncio
async def test_pending_shipment_reaches_active_item_tracking(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from work_item_tracking import activate, collect

    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    monkeypatch.setenv("PENTACLE_ITEM_TRACKING_RELEASE", "1")
    f = Fixture(tmp_path)
    try:
        await f.scan()
        lead = await _lead(f, "lead", [SPEC], _commission(SPEC))
        await f.report("lead", "r1", **_release(SHIP))

        def conditions(conn):
            stamp = datetime.fromtimestamp(f.clock, timezone.utc).isoformat()
            activate(conn, stamp)
            found = collect(conn, [], stamp)[0].get(SPEC, {}).get("shipped_pending_closure")
            return (found["event_id"], found["actor"]) if found else None
        assert await f.store.submit(conditions) == ("r1", "fixture:lead")
        f.store.stop(); f.open_store()
        assert await f.store.submit(conditions) == ("r1", "fixture:lead")
        await _lead(f, "next", [SPEC], _commission(SPEC, carried_from="fixture:lead", carried_generation=lead))
        assert await f.store.submit(conditions) == ("r1", "fixture:next")
    finally:
        f.store.stop()


# ---- QA 69760839 cycle 2: eligibility follows the seat's role history at transfer, certification and regrant ----

async def _promoted_or_kept(store, name, promote):
    """A legacy spawn-grant seat: a worker later promoted by `role set`, or an unchanged legacy lead."""
    legacy = [_grant(IDS[0], "spawn_explicit"), _grant(IDS[1], "spawn_explicit")]
    await store.open_session("alpha", name, role="worker" if promote else "lead", assigned_spec_id=IDS[0],
                             spec_ids=IDS[:2], spec_binding_provenance=legacy)
    if promote:
        # role.set writes the role and its post-hoc provenance in one transaction.
        await store.update_session("alpha", name, role="lead", role_provenance=("role_set", "operator", GRANTED))
    return await store.fetch_session("alpha", name)


@pytest.mark.parametrize("explicit", [False, True], ids=["implicit", "explicit"])
@pytest.mark.parametrize("promote", [True, False], ids=["role_changed", "legacy_lead_control"])
def test_handoff_withholds_release_from_a_role_changed_legacy_source(tmp_path, monkeypatch, explicit, promote):
    from work_attendance import release_ids
    from work_owed import _owners

    async def run():
        store = Store(":memory:"); store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, local_host="alpha"), specs=_catalog(tmp_path, monkeypatch))
            source = await _promoted_or_kept(store, "old", promote)
            auth = {"token_verified": True, "stream_id": "alpha:old", "session_generation": source["session_generation"]}
            msg = {"handoff": True, "handoff_from_stream_id": "alpha:old", "_auth_context": auth,
                   **({"spec_ids": IDS[:2]} if explicit else {})}
            await store.open_session("alpha", "new", role="lead", **await _bind(ctl, msg, "alpha", "new"))
            await store.update_session("alpha", "old", status="closed")
            successor = await store.fetch_session("alpha", "new")
            # The follow-up always moves; release authority moves only from an eligible source.
            assert attendance_ids(successor) == set(IDS[:2])
            owned = await store.submit(lambda conn: {spec for spec, stream, _ in _owners(conn).values()
                                                     if stream == "alpha:new"})
            assert owned == set(IDS[:2])
            assert release_ids(successor) == (set() if promote else set(IDS[:2]))
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("case", ["role_changed_legacy", "handed_off", "fresh_commission", "legacy_lead",
                                  "carried_recipient", "lapsed_in_window"])
def test_resume_never_restores_a_denied_or_transferred_release_right(tmp_path, monkeypatch, case):
    """A native resume opens a new generation from the closed row; it must not launder authority."""
    import time
    from release_accountability import holder_cause, record_transfers_conn
    from test_account_runtime import AUTH, setup as runtime_setup
    from test_codex_seat_resume import HOST, NAME, fixture_paths, retained
    from test_spawn_resume import RESUME_ID, ResumeTmux, _install_successful_spawn
    from uiverbs import UIVerbs
    import launch

    async def run():
        store, runtime = await runtime_setup()
        try:
            account, path = fixture_paths(tmp_path)
            await runtime.run(lambda registry: registry.register(account))
            prior = await retained(store, account, path, closed=False)
            stream, generation, spec = prior["stream_id"], prior["session_generation"], IDS[0]
            grant = _grant(spec, "spawn_explicit")
            if case in {"handed_off", "fresh_commission", "carried_recipient", "lapsed_in_window"}:
                grant = {**grant, "grantor_class": "operator", "grantee_role": "lead"}
            if case == "carried_recipient":
                # The rightful holder of a grant handed to it; its predecessor is revoked for good.
                grant = {**grant, "carried_from": f"{HOST}:pred", "carried_generation": "g-pred"}
            await store.update_session(HOST, NAME, role="worker" if case == "role_changed_legacy" else "lead",
                                       spec_ids=[spec], assigned_spec_id=spec, spec_binding_provenance=[grant])
            if case == "role_changed_legacy":
                await store.update_session(HOST, NAME, role="lead", role_provenance=("role_set", "operator", GRANTED))
            if case == "handed_off":
                await store.open_session(HOST, "successor", role="lead", spec_ids=[spec], assigned_spec_id=spec,
                                         spec_binding_provenance=[{**grant, "carried_from": stream,
                                                                   "carried_generation": generation}])
                successor = await store.fetch_session(HOST, "successor")

                def transfer(conn):
                    record_transfers_conn(conn, [successor], time.time())
                    conn.commit()
                await store.submit(transfer)
                await store.update_session(HOST, "successor", status="closed")
            if case == "carried_recipient":
                recipient = await store.fetch_session(HOST, NAME)

                def transfer(conn):
                    record_transfers_conn(conn, [recipient], time.time())
                    conn.commit()
                await store.submit(transfer)
                await store.update_session(HOST, NAME, pane_status="pane_alive")
                assert await store.submit(lambda conn: holder_cause(conn, stream, generation, spec)) is None
            await store.mark_closed(HOST, NAME, closed_at="2026-01-12T00:00:00Z", pane_status="pane_dead",
                                    expected_generation=generation)
            tmux = ResumeTmux()
            ctl = SpawnCtl(store, runtime.sessions, tmux=tmux, specs=_catalog(tmp_path, monkeypatch),
                           machine=launch.local_machine(HOST, cwd=str(tmp_path), codex_bin=account.executable))
            ctl.account_runtime = runtime
            _install_successful_spawn(ctl, runtime.sessions, tmux)
            resume = {"provider": "codex", "resume_session_id": RESUME_ID, "model": "gpt-6-luna",
                      "effort": "low", "_auth_context": AUTH, "request_id": "resume-release"}
            if case == "lapsed_in_window":
                # The prior generation's right is read, then transferred before the intent is recorded.
                original = store.record_spawn_intent

                async def lapsed(*args, **kwargs):
                    def transfer(conn):
                        conn.execute("INSERT INTO v2_release_transfers VALUES (?,?,?,?,?)",
                                     (spec, stream, generation, f"{HOST}:elsewhere", time.time()))
                        conn.commit()
                    await store.submit(transfer)
                    return await original(*args, **kwargs)
                monkeypatch.setattr(store, "record_spawn_intent", lapsed)
                with pytest.raises(VerbError) as caught:
                    await ctl.spawn(resume, HOST)
                assert caught.value.code == "spec_source_changed"
                assert (await store.fetch_session(HOST, NAME))["session_generation"] == generation
                return
            await ctl.spawn(resume, HOST)
            resumed = await store.fetch_session(HOST, NAME)
            assert resumed["session_generation"] != generation
            assert attendance_ids(resumed) == {spec}  # the follow-up survives the resume
            await store.update_session(HOST, NAME, pane_status="pane_alive")
            holder = lambda: store.submit(lambda conn: holder_cause(conn, stream, resumed["session_generation"], spec))
            if case in {"fresh_commission", "legacy_lead", "carried_recipient"}:
                assert await holder() is None  # an eligible commission resumes intact
                return
            assert await holder() == "not_granted"
            # An independent operator regrant then restores it for the new generation.
            reply = await UIVerbs(store, runtime.sessions, ctl, specs=ctl.specs).session_spec_update({
                "type": "session.spec_update", "request_id": "r", "host": HOST, "session_name": NAME,
                "action": "attach", "spec_id": spec,
                "_auth_context": {"operator_authenticated": True, "operator_principal": "operator:fixture"}})
            assert reply["type"] == "session.spec_update.ok"
            assert await holder() is None
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_withdrawn_deployment_never_certifies_a_terminal_move(tmp_path, monkeypatch):
    """A completed or deprecated close request citing a withdrawn deployment is refused when issued and when the
    publisher rechecks an earlier ticket; a withdrawal report and an unshipped reasoned drop still certify."""
    from release_accountability import certification_conn, certify_conn, release_state_conn

    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        generation = await _lead(f, "lead", [SPEC, OTHER], _commission(SPEC, OTHER))
        auth = {"token_verified": True, "stream_id": "fixture:lead", "session_generation": generation}
        await f.report("lead", "release", **_release(SHIP, {"spec_id": OTHER, "outcome": "reviewed", "candidate": "abc1234"}))

        def msg(spec, report, operation, sha="1"):
            return {"spec_id": spec, "report_id": report, "operation": operation,
                    "expected": {"spec.md": sha * 64, "summary.md": "2" * 64}}

        async def ticket(*args):
            return (await f.store._external_work_txn(lambda conn: certify_conn(conn, msg(*args), auth)))["certification_id"]

        async def current(certification):
            result = await f.store.submit(lambda conn: certification_conn(conn, certification))
            return result["certified"], result["cause"]

        before = [await ticket(SPEC, "release", op) for op in ("completed", "deprecated")]
        assert [await current(t) for t in before] == [(True, None), (True, None)]
        f.clock += 2
        withdrawal = {"spec_id": SPEC, "outcome": "withdrawn", "candidate": "abc1234", "withdraws": "release"}
        await f.report("lead", "withdraw", **_release(withdrawal))
        assert await f.store.submit(lambda conn: release_state_conn(conn, SPEC)["shipped"]) is False
        # Earlier tickets: the commit-time recheck refuses both terminal moves.
        assert [await current(t) for t in before] == [(False, "withdrawn"), (False, "withdrawn")]
        # Fresh tickets citing the withdrawn deployment are refused at issuance.
        for operation in ("completed", "deprecated"):
            with pytest.raises(VerbError) as caught:
                await ticket(SPEC, "release", operation, "3")
            assert caught.value.code == "work_release_withdrawn"
        # Still allowed: the withdrawal report itself as a drop's evidence, and an unshipped reasoned drop.
        assert await current(await ticket(SPEC, "withdraw", "deprecated", "4")) == (True, None)
        assert await current(await ticket(OTHER, "release", "deprecated", "5")) == (True, None)
    finally:
        f.store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment", [OTHER, ""])
async def test_multi_item_done_is_not_a_completion_for_an_incidental_item(tmp_path, monkeypatch, assignment):
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        await _lead(f, "lead", [SPEC, OTHER], _commission(SPEC, OTHER))
        await f.store.update_session("fixture", "lead", assigned_spec_id=assignment)
        await f.seat("qa", role="qa")
        await f.report("qa", "prior", qa_verdict="accept", target_sha="a" * 40)
        f.clock += 1
        subject = SPEC if assignment else OTHER
        fields = dict(summary=f"Owner closeout for {subject}. The change is installed.")
        await f.report("lead", "ordinary", **fields)
        saved = await f.store.get_report("ordinary")
        assert set(saved["provenance_qualified_spec_ids"]) == {SPEC, OTHER}
        assert saved["usage_snapshot"]["attribution"]["spec_id"] == SPEC
        assert (saved.get("status_freshness") or {}).get("spec_id") == (assignment or None)
        await f.report("lead", "ordinary", **fields)
        rows = await f.store.submit(lambda c: list(c.execute(
            "SELECT spec_id,report_id FROM v2_work_item_latest_report")))
        assert [tuple(row) for row in rows] == [(SPEC, "prior")]
    finally:
        f.store.stop()


@pytest.mark.asyncio
async def test_release_coverage_controls_latest_item_even_when_assigned_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        await _lead(f, "lead", [OTHER, SPEC], _commission(OTHER, SPEC))
        await f.report("lead", "single", **_release(SHIP))
        f.clock += 1
        await f.report("lead", "both", **_release(SHIP, dict(SHIP, spec_id=OTHER)))
        await f.report("lead", "review", **_release(
            {"spec_id": OTHER, "outcome": "reviewed", "candidate": "abc1234"}))
        rows = await f.store.submit(lambda c: list(c.execute(
            "SELECT spec_id,report_id FROM v2_work_item_latest_report")))
        assert [tuple(row) for row in rows] == [(SPEC, "single")]
    finally:
        f.store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,assignment,verdict,expected", [
    ("parent_inherited", OTHER, "reject", None),
    ("parent_inherited", "", "accept", None),
    ("spawn_explicit", "", "accept", None),
    ("spawn_explicit", OTHER, "accept", "review_passed"),
    ("operator_v2", OTHER, "reject", "review_failed"),
])
async def test_multi_item_qa_needs_explicit_scope(tmp_path, monkeypatch, kind, assignment, verdict, expected):
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        await f.seat("prior", role="qa")
        await f.report("prior", "prior", qa_verdict="accept", target_sha="a" * 40)
        f.clock += 1
        await _lead(f, "reviewer", [SPEC, OTHER], _commission(SPEC, OTHER, kind=kind), role="qa")
        await f.store.update_session("fixture", "reviewer", assigned_spec_id=assignment)
        fields = dict(qa_verdict=verdict, target_sha="b" * 40)
        report = await f.report("reviewer", "review", **fields)
        saved = await f.store.get_report("review")
        assert saved["usage_snapshot"]["attribution"]["spec_id"] == SPEC
        assert (saved.get("status_freshness") or {}).get("spec_id") == (assignment or None)
        replay = await f.report("reviewer", "review", **fields)
        assert replay["ledger_row_id"] == report["ledger_row_id"]
        rows = await f.store.submit(lambda c: list(c.execute(
            "SELECT spec_id,kind,report_id FROM v2_work_item_latest_report")))
        wanted = {(SPEC, "review_passed", "prior")}
        if expected:
            wanted.add((OTHER, expected, "review"))
        assert set(map(tuple, rows)) == wanted
    finally:
        f.store.stop()
