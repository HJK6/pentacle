"""A start to another machine that its question refuses never contacts that machine.

spec_pentacle__question_guard_before_reachability_probe_2026_12. The first valid
request still checks the machine once and then binds, so a correctable failure
keeps its question. A retry that local records already refuse (pending, denied,
an unusable question, a lane that refuses too) is answered without a probe, a
transport or a command on the target. Only contacts made to start the seat there
are counted; the local tmux and the asking seat's notices are not.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

import question_guard as g
import question_guard_support as qg
from hosts import Hosts, HostState
from machines import MachineConfig
from sessions import VerbError
from test_spawn_wip_cap import HOST, setup
from test_work_lane_assignment import agent, env, guarded_env, item, lane, refused, seat  # noqa: F401

PEER = "peer-host"


class PeerHosts(Hosts):
    """The other machine: every reachability check, transport and command is counted."""

    def __init__(self, tmux, *, online: bool = True) -> None:
        super().__init__(HOST, {PEER: MachineConfig(
            name=PEER, ssh_target="agent@peer.invalid", tmux_bin="/peer/bin/tmux", claude_bin="/peer/bin/claude",
            codex_bin="/peer/bin/codex", projects_root="/peer/projects", cwd="/peer/work",
            agent_orch_bin_dir="/peer/bin")})
        self.online, self.contacts, self._peer_tmux = online, [], tmux

    def offline(self) -> None:
        self.online = False
        self._state[PEER] = HostState()

    async def ensure_reachable(self, host, what):
        if host in self.peers:  # an unknown host is refused without a probe
            self.contacts.append(("probe", host, what))
        await super().ensure_reachable(host, what)

    async def probe_once(self, host):
        return self._record(host, self.online, 1)

    def tmux_for(self, host):
        if host != HOST:
            self.contacts.append(("tmux", host))
        return self._peer_tmux

    async def run_command(self, host, *args, **kwargs):
        self.contacts.append(("command", host))
        return 0, ""


async def remote(env):
    await env.notify.start()
    ctl, sessions, tmux = await setup(env.root, env.store, env.monkeypatch)
    guard = qg.wire_guard(env.store, env.notify, ctl)
    ctl.hosts = PeerHosts(tmux)
    return ctl, sessions, tmux, guard


async def asking(env, name="operator-chat"):
    caller = await seat(env.store, name, role=None, visibility="visible")
    question = await qg.seed_question(env.notify, producer=caller[0], generation=caller[1])
    return caller, question


def guarded(caller, question_id, **extra):
    return agent(caller, name="guarded", key="guarded-key", question_id=question_id,
                 question_permit_value="approve", **{"host": PEER, **extra})


async def code(ctl, msg):
    with pytest.raises(VerbError) as exc:
        await ctl.spawn(dict(msg), HOST)
    return exc.value


async def bound(guard, key="guarded-key"):
    return await guard._binding(g.SPAWN_PREFIX + key)


async def pending_bound(env, ctl, question, msg):
    """The first request checks the machine once, then binds while the question is open."""
    first = await code(ctl, msg)
    assert first.code == "question_pending"
    assert ctl.hosts.contacts and ctl.hosts.contacts[0] == ("probe", PEER, "spawn")
    ctl.hosts.contacts.clear()
    return first


# ---- 1. pending and denied retries ------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [False, True])
async def test_pending_and_denied_retries_never_contact_the_machine(guarded_env, offline):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    first = await pending_bound(env, ctl, question, msg)
    if offline:
        ctl.hosts.offline()
    retry = await code(ctl, msg)
    assert retry.code == "question_pending" and retry.extra["action_sha256"] == first.extra["action_sha256"]
    assert retry.extra.get("retryable") is True and retry.extra["reasons"] == ["question_pending"]
    assert (await qg.card_answer(env.notify, question, "decline"))["type"] == "notification.resolve.ok"
    denied = await code(ctl, msg)
    assert denied.code == "question_denied" and denied.extra["reasons"] == ["question_denied"]
    assert ctl.hosts.contacts == [] and tmux.created == 0


# ---- 3. the first request ----------------------------------------------------------

@pytest.mark.asyncio
async def test_first_request_checks_the_machine_then_binds(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    assert (await code(ctl, msg)).code == "question_pending"
    assert ctl.hosts.contacts[0] == ("probe", PEER, "spawn")
    assert (await bound(guard))["action_sha256"] == g.action_digest(g.logical_action(msg))  # no routing here


@pytest.mark.asyncio
async def test_first_request_to_a_missing_folder_keeps_its_question(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)

    async def cwd_exists(path):
        return path != "/missing"
    env.monkeypatch.setattr(tmux, "cwd_exists", cwd_exists, raising=False)
    wrong = await code(ctl, guarded(caller, question["question_id"], cwd="/missing"))
    assert wrong.code == "invalid_cwd" and await bound(guard) is None
    corrected = guarded(caller, question["question_id"], cwd="/present")
    assert (await code(ctl, corrected)).code == "question_pending"
    assert (await bound(guard))["action"]["cwd"] == "/present"


# ---- 4. a question that cannot guard this start -------------------------------------

async def _closed(env, question):
    assert (await qg.card_answer(env.notify, question, "decline"))["type"] == "notification.resolve.ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("case,expected", [
    ("unknown", "question_guard_invalid"), ("foreign", "question_guard_invalid"),
    ("closed", "question_guard_invalid"), ("used", "question_guard_conflict"),
    ("blank", "question_guard_invalid"), ("dropped", "question_guard_conflict"),
])
async def test_an_unusable_question_never_contacts_the_machine(guarded_env, case, expected):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    caller, question = await asking(env)
    qid = question["question_id"]
    msg = guarded(caller, qid)
    if case == "unknown":
        msg["question_id"] = "q-unknown"
    elif case == "foreign":
        other = await seat(env.store, "other-seat", role=None, visibility="visible")
        msg = guarded(other, qid)
    elif case == "closed":
        await _closed(env, question)
    elif case == "used":
        await pending_bound(env, ctl, question, guarded(caller, qid, session_name="first"))
        msg = agent(caller, name="second", key="second-key", host=PEER, question_id=qid,
                    question_permit_value="approve")
    elif case == "blank":
        msg["question_id"] = "  "
    elif case == "dropped":
        await pending_bound(env, ctl, question, msg)
        msg = {k: v for k, v in msg.items() if k not in g.GUARD_FIELDS}
    ctl.hosts.contacts.clear()
    assert (await code(ctl, msg)).code == expected
    assert ctl.hosts.contacts == [] and tmux.created == 0


@pytest.mark.asyncio
async def test_a_start_the_daemon_cannot_guard_never_contacts_the_machine(env):
    ctl, _sessions, tmux = await setup(env.root, env.store, env.monkeypatch)
    ctl.hosts = PeerHosts(tmux)
    caller = await seat(env.store, "operator-chat", role=None, visibility="visible")
    assert (await code(ctl, guarded(caller, "q-anything"))).code == "question_guard_unsupported"
    assert ctl.hosts.contacts == [] and tmux.created == 0


@pytest.mark.asyncio
async def test_an_unknown_machine_is_refused_before_the_question(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    caller, _question = await asking(env)
    unknown = await code(ctl, guarded(caller, "q-unknown", host="elsewhere"))
    assert unknown.code == "unsupported_host"
    assert str(unknown) == "elsewhere is not a configured peer for v2 spawn"


# ---- 5. lane and question both refuse -----------------------------------------------

@pytest.mark.asyncio
async def test_lane_and_question_refuse_a_retry_lane_first_without_contact(guarded_env):
    env = guarded_env
    target = item(env.root, "demo__target")
    ctl, _sessions, tmux, _guard = await remote(env)
    caller = await seat(env.store, "caller", target, assigned=target)
    question = await qg.seed_question(env.notify, producer=caller[0], generation=caller[1])
    msg = agent(caller, spec=target, key="guarded-key", host=PEER, question_id=question["question_id"],
                question_permit_value="approve")
    await pending_bound(env, ctl, question, msg)
    await lane(env.store, "wl-old", target, state="done")
    both = await code(ctl, msg)
    assert both.code == "work_lane_closed" and both.extra["reasons"] == ["work_lane_closed", "question_pending"]
    assert both.extra.get("lane_id") == "wl-old" and len(both.extra.get("action_sha256") or "") == 64
    assert ctl.hosts.contacts == [] and tmux.created == 0


# ---- 6. anything else keeps today's path (same) -------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["request", "terms", "seat", "legacy"])
async def test_a_changed_or_unmatched_retry_keeps_todays_answer(guarded_env, change):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    expected = "question_guard_conflict"
    if change == "request":
        msg["objective"] = "A different start"
    elif change == "terms":
        msg["question_confirm_token"] = "go ahead now"
    elif change == "seat":
        other = await seat(env.store, "other-seat", role=None, visibility="visible")
        msg = {**msg, "_auth_context": {**msg["_auth_context"], "stream_id": other[0],
                                        "session_generation": other[1]}}
    else:
        def strip(conn):
            binding = g._load(conn, g.SPAWN_PREFIX + "guarded-key")
            binding.pop("request_sha256", None)
            g._save(conn, g.SPAWN_PREFIX + "guarded-key", binding)
            conn.commit()
        await env.store.submit(strip)
        expected = "question_pending"
    assert (await code(ctl, msg)).code == expected
    assert ctl.hosts.contacts[:1] == [("probe", PEER, "spawn")] and tmux.created == 0


# ---- 7. a started start replays (same) ----------------------------------------------

@pytest.mark.asyncio
async def test_a_permitted_started_retry_replays_the_same_seat(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    assert (await qg.card_answer(env.notify, question, "approve"))["type"] == "notification.resolve.ok"
    started = await ctl.spawn(dict(msg), HOST)
    assert started["type"] == "spawn.ok" and tmux.created == 1
    replay = await ctl.spawn(dict(msg), HOST)
    assert replay["type"] == "spawn.ok" and replay["stream_id"] == started["stream_id"] and tmux.created == 1


# ---- 8. the asking seat changes between bind and retry -------------------------------

async def _move(env, guard, how, old, new):
    if how == "handoff":
        assert await guard.transfer_bindings({"stream_id": old[0], "session_generation": old[1]},
                                             {"stream_id": new[0], "session_generation": new[1]}) == 1
        return

    def op(conn):
        key = g.SPAWN_PREFIX + "guarded-key"
        g.transfer_binding_tx(conn, key, g._load(conn, key), old[0], old[1], new[0], new[1], g._now())
        conn.commit()
    await env.store.submit(op)


def _as(msg, caller):
    return {**msg, "_auth_context": {**msg["_auth_context"], "stream_id": caller[0],
                                     "session_generation": caller[1]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["handoff", "transfer"])
@pytest.mark.parametrize("lineage", ["top_level", "explicit_parent"])
async def test_the_new_owner_of_an_identical_request_waits_without_contact(guarded_env, how, lineage):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)
    parent = await seat(env.store, "parent-seat", role=None, visibility="visible")
    msg = guarded(caller, question["question_id"])
    if lineage == "top_level":
        msg.pop("parent_stream_id")
        msg.update(top_level=True, spec_id=item(env.root, "demo__top"))  # a top-level start names its work
    else:
        msg["parent_stream_id"] = parent[0]
    await pending_bound(env, ctl, question, msg)
    successor = await seat(env.store, "successor", role=None, visibility="visible")
    await _move(env, guard, how, caller, successor)
    assert (await code(ctl, _as(msg, successor))).code == "question_pending"
    assert ctl.hosts.contacts == [] and tmux.created == 0
    # The old generation no longer owns it (same).
    assert (await code(ctl, msg)).code == "question_guard_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["handoff", "transfer"])
async def test_a_default_parent_that_changes_with_the_caller_stays_a_conflict(guarded_env, how):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])  # parent defaults to the caller
    await pending_bound(env, ctl, question, msg)
    successor = await seat(env.store, "successor", role=None, visibility="visible")
    await _move(env, guard, how, caller, successor)
    rewritten = {**_as(msg, successor), "parent_stream_id": successor[0]}
    assert (await code(ctl, rewritten)).code == "question_guard_conflict" and tmux.created == 0
    assert (await bound(guard))["action"]["parent_stream_id"] == caller[0]


# ---- 2 and 6. enforced routing --------------------------------------------------------

def routed(caller, question_id, **extra):
    msg = guarded(caller, question_id, routing={"version": 1, "complexity": "medium"}, **extra)
    msg.pop("command")  # routing launches the managed provider
    return msg


async def enforce(ctl, effort="medium", rev=0):
    from test_model_routing_integration import draft, publish
    await publish(ctl, draft(effort), rev)

    async def launch(msg, host, name):  # the selected tuple, as the managed launcher reports it
        chosen = {k: msg.get(k) for k in ("provider", "model", "effort")}
        return "run", {"actual_launch_tuple": chosen}, {
            "provider": chosen["provider"], "effective_model": chosen["model"], "effective_effort": chosen["effort"]}
    ctl._resolve_launch = launch


@pytest.mark.asyncio
async def test_a_routed_retry_waits_without_contact_then_starts_once_with_the_bound_tuple(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    await enforce(ctl)
    caller, question = await asking(env)
    msg = routed(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    binding = await bound(guard)
    tuple_ = {k: binding["action"].get(k) for k in ("provider", "model", "effort")}
    assert all(tuple_.values()) and not any(msg.get(k) for k in tuple_)  # routing chose all three
    assert (await code(ctl, msg)).code == "question_pending"
    assert ctl.hosts.contacts == [] and tmux.created == 0
    # The binding keeps the request before routing beside the routed action it approves.
    assert binding["request_sha256"] == g.action_digest(g.logical_action(msg)) != binding["action_sha256"]
    assert (await qg.card_answer(env.notify, question, "approve"))["type"] == "notification.resolve.ok"
    started = await ctl.spawn(dict(msg), HOST)
    assert started["type"] == "spawn.ok" and tmux.created == 1
    actual = started["model_routing"]["actual"]
    assert {k: actual[k] for k in tuple_} == tuple_
    assert (await ctl.spawn(dict(msg), HOST))["type"] == "spawn.ok" and tmux.created == 1


@pytest.mark.asyncio
async def test_a_routing_change_while_pending_answers_pending_then_todays_error(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    await enforce(ctl)
    caller, question = await asking(env)
    msg = routed(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    await enforce(ctl, "high", 1)
    assert (await code(ctl, msg)).code == "question_pending"
    assert ctl.hosts.contacts == []
    assert (await qg.card_answer(env.notify, question, "approve"))["type"] == "notification.resolve.ok"
    # After the permit the full path runs and reports the changed route as today.
    assert (await code(ctl, msg)).code == "question_guard_conflict"
    assert ctl.hosts.contacts[:1] == [("probe", PEER, "spawn")] and tmux.created == 0


@pytest.mark.asyncio
async def test_a_successor_after_a_prose_denial_is_still_bound_under_routing(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    await enforce(ctl)
    caller, question = await asking(env)
    qid = question["question_id"]
    msg = routed(caller, qid)
    await pending_bound(env, ctl, question, msg)
    text = "only the smaller part, please"
    source = await qg.seed_operator_message(env.store, text, to_stream_id=caller[0])
    answered = await qg.relay_answer(env.notify, qid, text=text, source=source,
                                     stream_id=caller[0], generation=caller[1])
    assert answered["type"] == "prompt.answer.ok"
    prior = await bound(guard)
    denied = await qg.disposition(env.notify, qid, source=source, action_sha256=prior["action_sha256"],
                                  decision="deny", stream_id=caller[0], generation=caller[1])
    assert denied["type"] == "prompt.disposition.ok"
    # The same request under another key and a changed route: its routed action differs.
    await enforce(ctl, "high", 1)
    successor = {**msg, "idempotency_key": "successor-key"}
    assert (await code(ctl, successor)).code == "question_pending"
    bound_successor = await bound(guard, "successor-key")
    assert bound_successor["predecessor_action_sha256"] == prior["action_sha256"]
    assert bound_successor["action_sha256"] != prior["action_sha256"] and tmux.created == 0


# ---- 9. schedule insert ---------------------------------------------------------------

async def scheduling(env):
    import launch
    from test_window_schedule_contract import FakeComms
    from window_schedule import WindowSchedule
    ctl, sessions, tmux, guard = await remote(env)
    ctl.machine = launch.local_machine(HOST, cwd=str(env.root), claude_bin="/test/claude",
                                       projects_root=str(env.root), agent_orch_bin_dir="/test/bin")
    surface = WindowSchedule(env.store, sessions, FakeComms("delivered"), ctl, local_host=HOST)
    surface.mark_store_ready()
    surface.question_guard = guard
    spec = item(env.root, "demo__scheduled")
    caller = await seat(env.store, "requester", spec, assigned=spec)
    question = await qg.seed_question(env.notify, producer=caller[0], generation=caller[1])
    return ctl, surface, tmux, caller, spec, question


def insert(caller, spec, **extra):
    from test_window_schedule_contract import future_time
    return {"type": "schedule.insert", "request_id": str(uuid.uuid4()), "from_stream_id": caller[0],
            "_auth_context": {"token_verified": True, "stream_id": caller[0], "session_generation": caller[1]},
            "objective": "Scheduled guarded work", "fires_at_utc": future_time(), "target_host": PEER,
            "provider": "claude", "model": "claude-opus-4-8", "effort": "high", "role": "worker",
            "initial_prompt": "Do the work.", "spec_ids": [spec], **extra}


async def insert_code(surface, msg):
    with pytest.raises(VerbError) as exc:
        await surface.schedule_insert(msg)
    return exc.value


def probes(ctl):
    return [c for c in ctl.hosts.contacts if c[0] == "probe"]


@pytest.mark.asyncio
async def test_a_good_insert_checks_the_machine_once(guarded_env):
    ctl, surface, tmux, caller, spec, question = await scheduling(guarded_env)
    reply = await surface.schedule_insert(insert(caller, spec, question_id=question["question_id"],
                                                 question_permit_value="approve"))
    assert reply["schedule"]["question_guard"]["question_id"] == question["question_id"]
    assert probes(ctl) == [("probe", PEER, "schedule.insert")] and tmux.created == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case,expected", [
    ("collision", "question_guard_conflict"), ("used", "question_guard_conflict"),
])
async def test_a_refused_insert_never_contacts_the_machine(guarded_env, case, expected):
    env = guarded_env
    ctl, surface, tmux, caller, spec, question = await scheduling(env)
    qid = question["question_id"]
    key = str(uuid.uuid4())
    msg = insert(caller, spec, question_id=qid, question_permit_value="approve")
    if case in ("collision", "used"):
        direct = agent(caller, spec=spec, name="guarded", key=key, host=PEER, question_id=qid,
                       question_permit_value="approve")
        assert (await code(ctl, direct)).code == "question_pending"
    if case == "collision":
        # An unguarded schedule whose request id is the key of a guarded direct start.
        msg = {**insert(caller, spec), "request_id": key}
    ctl.hosts.contacts.clear()
    assert (await insert_code(surface, msg)).code == expected
    assert ctl.hosts.contacts == [] and tmux.created == 0


@pytest.mark.asyncio
async def test_a_work_link_refusal_never_contacts_the_machine(guarded_env):
    import launch
    from test_window_schedule_contract import FakeComms
    from test_work_lane_assignment import front_desk
    from window_schedule import WindowSchedule
    env = guarded_env
    await env.notify.start()
    ctl, sessions, tmux, caller, _home, target, _composite = await front_desk(env)
    guard = qg.wire_guard(env.store, env.notify, ctl)
    ctl.hosts = PeerHosts(tmux)
    ctl.machine = launch.local_machine(HOST, cwd=str(env.root), claude_bin="/test/claude",
                                       projects_root=str(env.root), agent_orch_bin_dir="/test/bin")
    surface = WindowSchedule(env.store, sessions, FakeComms("delivered"), ctl, local_host=HOST)
    surface.mark_store_ready()
    surface.question_guard = guard
    question = await qg.seed_question(env.notify, producer=caller[0], generation=caller[1])
    msg = insert(caller, target, question_id=question["question_id"], question_permit_value="approve")
    msg.pop("spec_ids")  # the front desk names its own item
    assert (await insert_code(surface, msg)).code == "work_assignment_required"
    assert ctl.hosts.contacts == [] and tmux.created == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("target,expected,detail", [
    ("elsewhere", "unsupported_host", "elsewhere is not a configured peer for v2 schedule.insert"),
    ("offline", "host_offline", None), ("local", None, None),
    ("no_pool", "unsupported_host", "v2 spawn is localhost-only"),
])
async def test_each_target_gives_its_own_answer(guarded_env, target, expected, detail):
    env = guarded_env
    ctl, surface, tmux, caller, spec, question = await scheduling(env)
    host = {"elsewhere": "elsewhere", "offline": PEER, "local": HOST, "no_pool": PEER}[target]
    if target == "offline":
        ctl.hosts.offline()
    hosts = ctl.hosts
    if target == "no_pool":
        ctl.hosts = None
    msg = insert(caller, spec, target_host=host, question_id=question["question_id"],
                 question_permit_value="approve")
    if expected is None:
        assert (await surface.schedule_insert(msg))["type"] == "schedule.insert.ok"
        assert hosts.contacts == []
        return
    refused_ = await insert_code(surface, msg)
    assert refused_.code == expected and (detail is None or str(refused_) == detail)
    if target != "offline":
        assert hosts.contacts == []


@pytest.mark.asyncio
async def test_an_unknown_target_is_refused_before_a_used_question(guarded_env):
    env = guarded_env
    ctl, surface, tmux, caller, spec, question = await scheduling(env)
    qid = question["question_id"]
    assert (await surface.schedule_insert(insert(caller, spec, question_id=qid,
                                                 question_permit_value="approve")))["schedule"]
    ctl.hosts.contacts.clear()
    again = insert(caller, spec, target_host="elsewhere", question_id=qid, question_permit_value="approve")
    assert (await insert_code(surface, again)).code == "unsupported_host"
    used = insert(caller, spec, question_id=qid, question_permit_value="approve")
    assert (await insert_code(surface, used)).code == "question_guard_conflict"
    assert ctl.hosts.contacts == []


@pytest.mark.asyncio
async def test_two_identical_inserts_at_once_make_one_schedule(guarded_env):
    env = guarded_env
    ctl, surface, tmux, caller, spec, question = await scheduling(env)
    msg = insert(caller, spec, question_id=question["question_id"], question_permit_value="approve")
    first, second = await asyncio.gather(surface.schedule_insert(dict(msg)), surface.schedule_insert(dict(msg)))
    assert first["schedule"]["schedule_id"] == second["schedule"]["schedule_id"]
    count = await env.store.submit(lambda conn: conn.execute("SELECT COUNT(*) FROM v2_schedules").fetchone()[0])
    assert count == 1


@pytest.mark.asyncio
async def test_an_insert_into_a_parked_lane_is_accepted_and_held_without_a_start(guarded_env):
    env = guarded_env
    ctl, surface, tmux, caller, spec, question = await scheduling(env)
    await lane(env.store, "wl-parked", spec, state="paused")
    await env.store.submit(lambda c: (c.execute(
        "UPDATE v2_assistant_composite_lanes SET parked_at='now' WHERE lane_id='wl-parked'"), c.commit()))
    reply = await surface.schedule_insert(insert(caller, spec, question_id=question["question_id"],
                                                 question_permit_value="approve"))
    schedule_id = reply["schedule"]["schedule_id"]
    ctl.hosts.contacts.clear()
    await qg.make_overdue(env.store, schedule_id, seconds_ago=5)
    await qg.one_due_pass(surface)
    row = await qg.schedule_row(env.store, schedule_id)
    assert row["state"] == "pending" and row["last_error_code"] == "work_lane_parked,question_pending"
    assert (await qg.card_answer(env.notify, question, "approve"))["type"] == "notification.resolve.ok"
    await qg.one_due_pass(surface)
    row = await qg.schedule_row(env.store, schedule_id)
    assert row["state"] == "pending" and row["last_error_code"] == "work_lane_parked"
    assert ctl.hosts.contacts == [] and tmux.created == 0


# ---- review repairs ----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["peer", "local"])
async def test_a_padded_target_host_is_read_as_admission_reads_it(guarded_env, target):
    env = guarded_env
    ctl, surface, tmux, caller, spec, question = await scheduling(env)
    host = f"  {PEER if target == 'peer' else HOST} "
    reply = await surface.schedule_insert(insert(caller, spec, target_host=host, question_id=question["question_id"],
                                                 question_permit_value="approve"))
    assert reply["type"] == "schedule.insert.ok"
    assert probes(ctl) == ([("probe", PEER, "schedule.insert")] if target == "peer" else [])


@pytest.mark.asyncio
async def test_a_host_removed_after_binding_is_refused_before_any_guard_work(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    ctl.hosts.peers.pop(PEER)
    # The answer is committed, and its copy onto the binding is still owed.
    env.notify.question_guard = None
    try:
        assert (await qg.card_answer(env.notify, question, "approve"))["type"] == "notification.resolve.ok"
    finally:
        env.notify.question_guard = guard
    unknown = await code(ctl, msg)
    assert unknown.code == "unsupported_host" and str(unknown) == f"{PEER} is not a configured peer for v2 spawn"
    assert (await bound(guard))["decision"] is None and ctl.hosts.contacts == [] and tmux.created == 0


def _late_reader(env):
    """The feature reader passes its deadline for every read, as when a long read holds it."""
    from store import FeatureReadTimeout

    async def late(*_args, **_kwargs):
        raise FeatureReadTimeout("feature read passed its 5.0 s deadline")
    env.monkeypatch.setattr(env.store, "read_feature", late)


@pytest.mark.asyncio
async def test_an_admitted_routed_start_replays_while_the_reader_is_late(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    await enforce(ctl)
    caller = await seat(env.store, "operator-chat", role=None, visibility="visible")
    msg = agent(caller, name="routed", key="routed-key", host=PEER, routing={"version": 1, "complexity": "medium"})
    msg.pop("command")
    first = await ctl.spawn(dict(msg), HOST)
    assert first["type"] == "spawn.ok" and tmux.created == 1
    _late_reader(env)
    replay = await ctl.spawn(dict(msg), HOST)
    assert replay["type"] == "spawn.ok" and replay["stream_id"] == first["stream_id"] and tmux.created == 1


@pytest.mark.asyncio
async def test_an_admitted_handoff_replays_while_the_reader_is_late(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    predecessor = await seat(env.store, "predecessor", role=None, visibility="visible")
    msg = agent(predecessor, parent=False, name="successor", key="handoff-key", host=PEER, handoff=True,
                handoff_from_stream_id=predecessor[0])
    first = await ctl.spawn(dict(msg), HOST)
    assert first["type"] == "spawn.ok" and tmux.created == 1
    _late_reader(env)
    replay = await ctl.spawn(dict(msg), HOST)
    assert replay["type"] == "spawn.ok" and replay["stream_id"] == first["stream_id"] and tmux.created == 1


@pytest.mark.asyncio
async def test_a_guarded_pending_retry_while_the_reader_is_late_answers_as_today(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, _guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    _late_reader(env)
    assert (await code(ctl, msg)).code == "question_pending" and tmux.created == 0


@pytest.mark.asyncio
async def test_a_binding_under_the_requests_own_key_is_left_to_the_full_path(guarded_env):
    env = guarded_env
    ctl, _sessions, tmux, guard = await remote(env)
    caller, question = await asking(env)
    msg = guarded(caller, question["question_id"])
    await pending_bound(env, ctl, question, msg)
    template = await guard.prepare_binding(msg, actor=caller[0], generation=caller[1])
    key = g.SPAWN_PREFIX + "guarded-key"
    assert (await guard.bind_refusal(template, routed=False)).code == "question_guard_conflict"
    assert await guard.bind_refusal(template, routed=False, key=key) is None
