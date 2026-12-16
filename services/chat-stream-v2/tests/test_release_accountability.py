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


def _grant(spec, kind, principal="operator"):
    return {"spec_id": spec, "provenance": kind, "granting_principal": principal, "granted_at": GRANTED}


def test_handoff_keeps_independently_granted_release_attendance(tmp_path, monkeypatch):
    """The 2026-12-16 incident: five bindings handed over, one attended."""
    async def run():
        store = Store(":memory:"); store.start()
        try:
            ctl = SpawnCtl(store, assemble_sessions(store, local_host="alpha"), specs=_catalog(tmp_path, monkeypatch))
            granted = [_grant(IDS[0], "spawn_explicit"), _grant(IDS[1], "spawn_explicit"),
                       _grant(IDS[2], "operator_v2"), _grant(IDS[3], "spawn_explicit"),
                       _grant(IDS[4], "parent_inherited", "alpha:parent")]
            await store.open_session("alpha", "old", role="lead", assigned_spec_id=IDS[0],
                                     spec_ids=IDS, spec_binding_provenance=granted)
            binding = await ctl._resolve_spec_binding(
                {"handoff": True, "handoff_from_stream_id": "alpha:old",
                 "_auth_context": {"token_verified": True, "stream_id": "alpha:old"}}, "alpha", "new")
            await store.open_session("alpha", "new", role="lead", **binding)
            row = await store.fetch_session("alpha", "new")
            # four held grants carry; the context-only tag does not
            assert attendance_ids(row) == set(IDS[:4])
            assert row["assigned_spec_id"] == IDS[0]
        finally:
            store.stop()
    asyncio.run(run())


def _incident(principal_self):
    """Four operator spawn commissions and one self-attachment, as on 2026-12-16."""
    return [_grant(IDS[i], "spawn_explicit") for i in range(4)] + [
        _grant(IDS[4], "operator_v2", principal_self)]


async def _handoff(ctl, store, source, target):
    binding = await ctl._resolve_spec_binding(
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
            context = await ctl._resolve_spec_binding(
                {"parent_stream_id": "alpha:lead",
                 "_auth_context": {"token_verified": True, "stream_id": "alpha:lead"}}, "alpha", "child")
            assert {g["provenance"] for g in context["spec_binding_provenance"]} == {"parent_inherited"}
            assert release_ids({**context, "role": "lead", "host": "alpha", "session_name": "child"}) == set()
            # An explicit split commission names the authenticated parent; a forged caller field is ignored.
            split = await ctl._resolve_spec_binding(
                {"spec_ids": [IDS[1]], "parent_stream_id": "alpha:lead", "caller_stream_id": "alpha:forged",
                 "from_stream_id": "alpha:forged",
                 "_auth_context": {"token_verified": True, "stream_id": "alpha:lead"}}, "alpha", "split")
            grant = split["spec_binding_provenance"][0]
            assert (grant["granting_principal"], grant["grantor_class"]) == ("alpha:lead", "parent")
            assert release_ids({**split, "role": "lead", "host": "alpha", "session_name": "split"}) == {IDS[1]}
            # Unauthenticated requests cannot commission release.
            bare = await ctl._resolve_spec_binding(
                {"spec_ids": [IDS[2]], "caller_stream_id": "operator"}, "alpha", "bare")
            assert bare["spec_binding_provenance"][0]["grantor_class"] == "unauthenticated"
            assert release_ids({**bare, "role": "lead", "host": "alpha", "session_name": "bare"}) == set()
        finally:
            store.stop()
    asyncio.run(run())
