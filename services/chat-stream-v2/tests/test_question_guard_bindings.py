"""A guarded start's binding covers the whole action it permits.

spec_pentacle__question_guard_digest_fields_2026_12. After the operator permits
one guarded spawn, a same-key retry that changes anything the spawn acts on,
its guard terms, or the seat that asks, is a different request and is refused.
"""
from __future__ import annotations

import json
import uuid

import pytest

import question_guard_support as qg
from test_work_lane_assignment import HOST, agent, env, refused, seat  # noqa: F401  (env is a fixture)

from notify import Notify
from sessions import VerbError

RESUME_A = "11111111-1111-4111-8111-111111111111"
RESUME_B = "22222222-2222-4222-8222-222222222222"

#: Each field the spawn handler acts on, with two distinct values.
NAMED_FIELDS = {
    "account": ("spare-a", "spare-b"),
    "routing": ({"version": 1, "complexity": "medium"}, {"version": 1, "complexity": "high"}),
    "coordination_only": (False, True),
    "visibility": ("hidden", "visible"),
    "resume_session_id": (RESUME_A, RESUME_B),
    "lane_id": ("wl-a", "wl-b"),
    "cwd": ("/tmp/qg-a", "/tmp/qg-b"),
}


def _msg(question_id: str, *, key: str = "guarded-key", stream_id: str = qg.OWNER,
         generation: str = qg.GENERATION, **extra) -> dict:
    return {"type": "spawn", "idempotency_key": key, "question_id": question_id,
            "question_permit_value": "approve", "objective": "Build the guarded start",
            "host": qg.LOCAL_HOST, "provider": "claude", "model": "opus", "effort": "high",
            "role": "worker", "parent_stream_id": qg.OWNER, "spec_ids": [qg.SPEC],
            "initial_prompt": "Build it.",
            "_auth_context": qg.relay_auth(stream_id, generation), **extra}


async def _permitted(s, **extra) -> tuple[dict, dict]:
    """Bind one guarded start, then let the operator permit it on the card."""
    question = await qg.seed_question(s.notify)
    msg = _msg(question["question_id"], **extra)
    with pytest.raises(VerbError) as pending:
        await s.guard.admit_spawn(dict(msg))
    assert pending.value.code == "question_pending"
    assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
    assert await s.guard.admit_spawn(dict(msg)) is None  # the bound action itself is admitted
    return question, msg


async def _refusal(s, msg: dict) -> str | None:
    """The guard's refusal code, or None when the request is admitted."""
    try:
        await s.guard.admit_spawn(msg)
    except VerbError as exc:
        return exc.code
    return None


# ---- the defect: each named spawn field changed on a permitted retry ----

@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(NAMED_FIELDS))
@pytest.mark.parametrize("mode", ["changed", "added", "dropped"])
async def test_permitted_spawn_retry_with_one_field_changed_is_refused(tmp_path, field, mode):
    first, second = NAMED_FIELDS[field]
    async with qg.stack(tmp_path) as s:
        bound = {} if mode == "added" else {field: first}
        _question, msg = await _permitted(s, **bound)
        retry = dict(msg)
        if mode == "dropped":
            retry.pop(field)
        else:
            retry[field] = second
        assert await _refusal(s, retry) == "question_guard_conflict"
        # The original action stays admissible: only the changed request is refused.
        assert await _refusal(s, dict(msg)) is None


@pytest.mark.asyncio
async def test_permit_binds_nested_routing_intent_independent_of_key_order(tmp_path):
    intent = {"version": 1, "complexity": "medium", "expected_revision": 4,
              "producers": [{"stream_id": qg.OWNER, "generation": qg.GENERATION}]}
    async with qg.stack(tmp_path) as s:
        _, msg = await _permitted(s, routing=intent)
        reordered = dict(reversed(list(intent.items())))
        assert await _refusal(s, dict(msg, routing=reordered)) is None
        changed = {**intent, "producers": [{"stream_id": qg.OWNER, "generation": "another"}]}
        assert await _refusal(s, dict(msg, routing=changed)) == "question_guard_conflict"
        assert await _refusal(s, dict(msg, routing=dict(intent, expected_revision=5))) == "question_guard_conflict"
        assert await _refusal(s, msg) is None


# ---- the same defect end to end: a changed retry would open a second pane ----

@pytest.fixture
def guarded_env(env, tmp_path):  # noqa: F811
    env.notify = Notify(str(tmp_path / "notifications.db"), notice_store=env.store)
    return env


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["visibility", "lane_id", "cwd"])
async def test_permitted_direct_spawn_retry_cannot_change_what_starts(guarded_env, tmp_path, field):
    from test_spawn_wip_cap import setup
    env = guarded_env
    await env.notify.start()
    ctl, _sessions, tmux = await setup(env.root, env.store, env.monkeypatch)
    qg.wire_guard(env.store, env.notify, ctl)

    async def cwd_exists(_path):
        return True
    tmux.cwd_exists = cwd_exists
    caller = await seat(env.store, "operator-chat", role=None, visibility="visible")
    question = await qg.seed_question(env.notify, producer=caller[0], generation=caller[1])
    values = {"visibility": ("hidden", "default"), "lane_id": ("wl-a", "wl-b"),
              "cwd": (str(tmp_path / "a"), str(tmp_path / "b"))}[field]
    msg = agent(caller, name="guarded", key="guarded-key", role="worker",
                question_id=question["question_id"], question_permit_value="approve", **{field: values[0]})
    assert (await refused(ctl, dict(msg))).code == "question_pending"
    assert (await qg.card_answer(env.notify, question, "approve"))["type"] == "notification.resolve.ok"
    changed = await refused(ctl, {**msg, field: values[1]})
    assert changed.code == "question_guard_conflict" and tmux.created == 0
    assert (await ctl.spawn(dict(msg), HOST))["type"] == "spawn.ok" and tmux.created == 1


# ---- side claim (a): a replay with changed guard terms or another seat ----

@pytest.mark.asyncio
@pytest.mark.parametrize("terms", [{"question_permit_value": "decline"},
                                   {"question_confirm_token": "ship-it-7"}])
async def test_permitted_retry_with_changed_guard_terms_is_refused(tmp_path, terms):
    async with qg.stack(tmp_path) as s:
        _question, msg = await _permitted(s)
        assert await _refusal(s, {**msg, **terms}) == "question_guard_conflict"


@pytest.mark.asyncio
async def test_permitted_retry_from_another_seat_is_refused(tmp_path):
    async with qg.stack(tmp_path) as s:
        _question, msg = await _permitted(s)
        other = {**msg, "_auth_context": qg.relay_auth(f"{qg.LOCAL_HOST}:intruder", "gen-intruder")}
        assert await _refusal(s, other) == "question_guard_conflict"
        stale = {**msg, "_auth_context": qg.relay_auth(qg.OWNER, "gen-requester-2")}
        assert await _refusal(s, stale) == "question_guard_conflict"


# ---- an empty or blank question never leaves a start silently unguarded ----

@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"question_id": "   "},
                                    {"question_id": "", "question_permit_value": "approve"},
                                    {"question_permit_value": "approve"},
                                    {"question_confirm_token": "ship-it-7"}])
async def test_blank_question_terms_are_refused_not_unguarded(tmp_path, fields):
    async with qg.stack(tmp_path) as s:
        msg = {k: v for k, v in _msg("unused").items()
               if k not in ("question_id", "question_permit_value")}
        assert await _refusal(s, {**msg, **fields}) == "question_guard_invalid"


# ---- the full field table (spec_pentacle__question_guard_digest_fields_2026_12) ----

#: Request fields the spawn path reads that do not change the start, and why.
#: Every other field it reads must be bound (the drift check below).
EXCLUDED = {
    "request_id": "transport identity; a retry may carry a new one",
    "idempotency_key": "names the binding itself",
    "spawn_request_id": "scheduler dispatch identity",
    "objective_source": "provenance of the bound objective",
    "objective_supported": "client capability flag",
    "title": "display only; it feeds a derived objective, which is bound",
    "ready_marker": "pane readiness probe text",
    "top_level": "acts only by leaving parent_stream_id empty, which is bound",
    "assignment_exempt": "daemon-derived from a frozen lane ruling, honored only on ruled release",
    "ruling_id": "lane ruling evidence, checked by the ruling path",
    "from_stream_id": "caller identity; the asking seat is checked from the verified token",
    "caller_stream_id": "caller identity",
    "stream_token": "credential",
    "stream_id": "other verbs in the same module",
    "target": "other verbs in the same module",
    "to_stream_id": "other verbs in the same module",
    "type": "verb name",
    "question_id": "guard term, compared separately",
    "question_permit_value": "guard term, compared separately",
    "question_confirm_token": "guard term, compared separately",
}


def test_every_field_the_spawn_path_reads_is_bound_or_excluded():
    """Drift check: a new spawn field must join ACTION_FIELDS or EXCLUDED with a reason."""
    import re
    from pathlib import Path
    import question_guard
    root = Path(__file__).resolve().parents[1]
    read = set()
    for name in ("spawnctl.py", "tmux_transport.py", "qa_dispatch.py", "launch.py"):
        source = (root / name).read_text()
        read |= set(re.findall(r'msg(?:\.get\(|\[)"([a-z][a-z_]*)"', source))
    server = (root / "server.py").read_text()
    start = server.index("    async def _on_spawn(")
    read |= set(re.findall(r'msg(?:\.get\(|\[)"([a-z][a-z_]*)"', server[start:server.index("    async def _on_await_spawn(")]))
    bound = set(_bound_fields())
    assert not bound & set(EXCLUDED)
    assert sorted(read - bound - set(EXCLUDED)) == []


def _bound_fields() -> list[str]:
    import question_guard as g  # a build without the table has nothing to list (and fails the drift check)
    return sorted(getattr(g, "ACTION_FIELDS", ()) + getattr(g, "PROMPT_FIELDS", ()))


@pytest.mark.parametrize("field", _bound_fields())
def test_each_bound_field_changes_the_digest(field):
    import question_guard as g
    base = _msg("q-1")
    before = g.action_digest(g.logical_action(base))
    for value in ("value-x", True, False):
        if base.get(field) != value:
            assert g.action_digest(g.logical_action({**base, field: value})) != before, (field, value)


@pytest.mark.parametrize("field", sorted(EXCLUDED))
def test_excluded_fields_leave_the_digest_alone(field):
    import question_guard as g
    base = _msg("q-1")
    assert g.logical_action({**base, field: "value-x"}) == g.logical_action(base)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"requested_model": "opus", "model": "haiku"},      # the launched model, not only the requested one
    {"prompt": "Do something else."},                   # an inline brief read before initial_prompt
    {"initial_prompt_blob_sha": "a" * 64},
    {"session_name": "elsewhere"},
    {"handoff": True},
    {"self_close_on_completion": True},
])
async def test_audit_fields_changed_on_a_permitted_retry_are_refused(tmp_path, change):
    async with qg.stack(tmp_path) as s:
        bound = {"requested_model": "opus"} if "requested_model" in change else {}
        _question, msg = await _permitted(s, **bound)
        assert await _refusal(s, {**msg, **change}) == "question_guard_conflict"


# ---- bindings created before the fix fail closed ----

async def _as_legacy(s, key: str) -> None:
    import question_guard as g

    def op(conn):
        binding = g._load(conn, key)
        binding["schema"] = "question_guard_v1"
        binding.pop("terms")
        g._save(conn, key, binding)
        conn.commit()
    await s.store.submit(op)


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_a_pre_fix_spawn_binding_is_never_admitted_again(tmp_path, answered):
    import question_guard as g
    async with qg.stack(tmp_path) as s:
        question = await qg.seed_question(s.notify)
        msg = _msg(question["question_id"])
        assert await _refusal(s, dict(msg)) == "question_pending"
        await _as_legacy(s, g.SPAWN_PREFIX + msg["idempotency_key"])
        if answered:
            assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
        # Neither the same request nor a changed one is admitted under the old digest.
        assert await _refusal(s, dict(msg)) == "question_guard_conflict"
        assert await _refusal(s, {**msg, "account": "spare-b"}) == "question_guard_conflict"


def test_a_pre_fix_binding_cannot_be_succeeded():
    import sqlite3
    import question_guard as g
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT)")
    prior = {"schema": "question_guard_v1", "question_id": "q-1", "action_sha256": "0" * 64,
             "predecessor_action_sha256": None, "decision": {"decision": "deny", "basis": "disposition"}}
    g._save(conn, g.SPAWN_PREFIX + "old", prior)
    g._save(conn, g.QUESTION_PREFIX + "q-1", {"bindings": [g.SPAWN_PREFIX + "old"]})
    answer = {"text": "do the narrower one", "source": {"verified": True, "message_id": "send-1"}}
    template = {"schema": g.SCHEMA, "question_id": "q-1", "question_state": "answered", "action": {},
                "action_sha256": "1" * 64, "owner_stream_id": qg.OWNER, "owner_generation": qg.GENERATION,
                "owner_epoch": 1, "permit_value": None, "confirm_token": None,
                "terms": {"permit_value": None, "confirm_token": None}, "options": [], "answer": answer}
    with pytest.raises(VerbError) as exc:
        g.QuestionGuard(store=None, notify=None).bind_tx(conn, g.SPAWN_PREFIX + "new", template)
    assert exc.value.code == "question_guard_conflict"
    # The same successor under a current-schema predecessor is still allowed.
    g._save(conn, g.SPAWN_PREFIX + "old", {**prior, "schema": g.SCHEMA})
    assert g.QuestionGuard(store=None, notify=None).bind_tx(
        conn, g.SPAWN_PREFIX + "new", template)["predecessor_action_sha256"] == "0" * 64


# ---- a handoff moves the obligation, and only the successor may start it ----

@pytest.mark.asyncio
async def test_transferred_binding_admits_the_successor_seat_only(tmp_path):
    async with qg.stack(tmp_path) as s:
        question = await qg.seed_question(s.notify)
        msg = _msg(question["question_id"])
        assert await _refusal(s, dict(msg)) == "question_pending"
        successor = {"stream_id": f"{qg.LOCAL_HOST}:successor", "session_generation": "gen-successor-1"}
        assert await s.guard.transfer_bindings({"stream_id": qg.OWNER, "session_generation": qg.GENERATION},
                                               successor) == 1
        assert (await qg.card_answer(s.notify, question, "approve"))["type"] == "notification.resolve.ok"
        assert await _refusal(s, dict(msg)) == "question_guard_conflict"
        moved = {**msg, "_auth_context": qg.relay_auth(successor["stream_id"], successor["session_generation"])}
        assert await _refusal(s, moved) is None


# ---- a blank question on a scheduled start is refused, not scheduled unguarded ----

@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"question_id": ""}, {"question_id": "   "},
                                    {"question_permit_value": "approve"}])
async def test_blank_question_on_a_schedule_is_refused(tmp_path, fields):
    async with qg.stack(tmp_path) as s:
        msg = qg.schedule_message(**fields)
        with pytest.raises(VerbError) as exc:
            await s.surface.schedule_insert(msg)
        assert exc.value.code == "question_guard_invalid"
        assert await s.store.submit(lambda c: c.execute("SELECT COUNT(*) FROM v2_schedules").fetchone()[0]) == 0
